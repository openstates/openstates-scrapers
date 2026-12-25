import datetime
import json
import re

from spatula import URL, JsonListPage, JsonPage, SkipItem
from openstates.models import ScrapeCommittee

API = "https://api.legmt.gov"
CHAMBERS = {"HOUSE": "lower", "SENATE": "upper"}


class LegislatorNames(JsonPage):
    source = URL(f"{API}/legislators/v1/legislators", timeout=60)

    def process_page(self):
        parts = ("namePrefix", "firstName", "middleName", "lastName", "nameSuffix")
        return {
            legislator["id"]: " ".join(
                legislator[part].strip() for part in parts if legislator[part]
            )
            for legislator in self.data
        }


class CommitteeList(JsonListPage):
    dependencies = {"legislators": LegislatorNames()}
    # set by subclasses to the path used by the committees website
    site_path = None

    def process_page(self):
        self.today = datetime.date.today().isoformat()
        yield from self._process_or_skip_loop(self.get_committees())

    def get_committees(self):
        return self.data

    def process_item(self, item):
        code = item["committeeDetails"]["committeeCode"]
        title = code["name"]
        if code["committeeType"]["description"] == "Committee of the Whole":
            raise SkipItem(f"{title} is the full chamber")

        # A joint subcommittee can be listed under the chamber it meets with,
        # e.g. "(H) Joint Appropriations Subcommittee on ... (D)"
        name = re.sub(r"^\([HS]\) ", "", title)
        if name.startswith("Joint "):
            chamber = "legislature"
        else:
            chamber = CHAMBERS.get(item.get("chamber"), "legislature")
        # drop the budget section letter
        name = re.sub(r" \([A-Z]\)$", "", name)
        name = re.sub(r" Committee$", "", name)
        if "Subcommittee" not in name:
            name = re.sub(r"^Joint ", "", name)

        com = ScrapeCommittee(name=name, chamber=chamber)

        # Memberships for a new session are listed before their startDate, so
        # only the endDate is checked.
        for member in item["memberships"]:
            if member["endDate"] and member["endDate"] < self.today:
                continue
            com.add_member(
                self.legislators[member["legislatorId"]],
                role=member["type"]["name"].lower(),
            )
        if not com.members:
            raise SkipItem(f"{title} has no current members")

        url = f"https://committees.legmt.gov/#/{self.site_path}/{item['id']}"
        com.add_source(url)
        com.add_link(url, note="homepage")
        return com


class StandingList(CommitteeList):
    site_path = "standingCommittees"


class Standing(JsonPage):
    source = URL(f"{API}/legislators/v1/sessions", timeout=60)

    def process_page(self):
        session = max(
            (session for session in self.data if session["type"] == "REGULAR"),
            key=lambda session: session["startDate"],
        )
        return StandingList(
            source=URL(
                f"{API}/committees/v1/standingCommittees/findBySessionId"
                f"?sessionId={session['id']}",
                timeout=60,
            )
        )


class NonStandingList(CommitteeList):
    site_path = "nonStandingCommittees"

    def get_committees(self):
        return self.data["content"]


class NonStanding(JsonPage):
    """Interim and administrative committees"""

    source = URL(f"{API}/legislators/v1/sessions", timeout=60)

    def process_page(self):
        # Search every legislature: a new one has no interim committees until
        # after its session, and expired memberships are dropped anyway.
        legislatures = sorted({s["legislature"]["id"] for s in self.data})
        return NonStandingList(
            source=URL(
                f"{API}/committees/v1/nonStandingCommittees/search?limit=500&offset=0",
                method="POST",
                data=json.dumps({"legislatureIds": legislatures}),
                headers={"Content-Type": "application/json"},
                timeout=60,
            )
        )
