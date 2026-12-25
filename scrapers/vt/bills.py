import datetime
import json
import re

import lxml.etree
from openstates.scrape import Scraper, Bill, VoteEvent
from . import actions
from utils import LXMLMixin


class VTBillScraper(Scraper, LXMLMixin):
    def scrape(self, session=None):
        HTML_TAGS_RE = r"<.*?>"

        year_slug = self.jurisdiction.get_year_slug(session)

        # Load all bills and resolutions via the private API
        bills_url = "http://legislature.vermont.gov/bill/loadBillsReleased/{}/".format(
            year_slug
        )
        bills_json = self.get(bills_url, verify=False).text
        bills = json.loads(bills_json)["data"] or []

        bills_url = (
            "http://legislature.vermont.gov/bill/loadBillsIntroduced/{}/".format(
                year_slug
            )
        )
        bills_json = self.get(bills_url, verify=False).text
        bills.extend(json.loads(bills_json)["data"] or [])

        resolutions_url = "http://legislature.vermont.gov/bill/loadAllResolutionsByChamber/{}/both".format(
            year_slug
        )
        resolutions_json = self.get(resolutions_url, verify=False).text
        bills.extend(json.loads(resolutions_json)["data"] or [])

        # Roll calls only give "Surname of Town", so look up full names by PersonID;
        # drop quoted nicknames (James "Jim" Casey) to match sponsor names
        people_url = "http://legislature.vermont.gov/people/loadAll/{}".format(
            year_slug
        )
        people = json.loads(self.get(people_url, verify=False).text)["data"] or []
        full_names = {
            p["PersonID"]: " ".join(
                re.sub(r'"[^"]*"', "", p["FirstName"] + " " + p["LastName"]).split()
            )
            for p in people
        }

        # Parse the information from each bill
        for info in bills:
            # Strip whitespace from strings
            info = {k: v.strip() for k, v in info.items()}

            # Identify the bill type and chamber
            if info["BillNumber"].startswith("J.R.H."):
                bill_type = "joint resolution"
                bill_chamber = "lower"
            elif info["BillNumber"].startswith("J.R.S."):
                bill_type = "joint resolution"
                bill_chamber = "upper"

            elif info["BillNumber"].startswith("H.C.R."):
                bill_type = "concurrent resolution"
                bill_chamber = "lower"
            elif info["BillNumber"].startswith("S.C.R."):
                bill_type = "concurrent resolution"
                bill_chamber = "upper"

            elif info["BillNumber"].startswith("H.R."):
                bill_type = "resolution"
                bill_chamber = "lower"
            elif info["BillNumber"].startswith("S.R."):
                bill_type = "resolution"
                bill_chamber = "upper"

            elif info["BillNumber"].startswith("PR."):
                bill_type = "constitutional amendment"
                if info["Body"] == "H":
                    bill_chamber = "lower"
                elif info["Body"] == "S":
                    bill_chamber = "upper"
                else:
                    raise AssertionError("Amendment not tied to chamber")

            elif info["BillNumber"].startswith("H."):
                bill_type = "bill"
                bill_chamber = "lower"
            elif info["BillNumber"].startswith("S."):
                bill_type = "bill"
                bill_chamber = "upper"

            else:
                raise AssertionError(
                    "Unknown bill type found: '{}'".format(info["BillNumber"])
                )

            bill_id_original_format = (
                info["BillNumber"].replace(".", "").replace(" ", "")
            )

            bill_id = bill_id_original_format

            # put one space back in between type and number
            bill_id = re.sub(r"([a-zA-Z]+)(\d+)", r"\1 \2", bill_id)

            # Create the bill using its basic information
            bill = Bill(
                identifier=bill_id,
                legislative_session=session,
                chamber=bill_chamber,
                title=info["Title"],
                classification=bill_type,
            )
            if "resolution" in bill_type:
                bill.add_source(resolutions_url)
            else:
                bill.add_source(bills_url)

            # Load the bill's information page to access its metadata
            bill_url = "http://legislature.vermont.gov/bill/status/{0}/{1}".format(
                year_slug, info["BillNumber"]
            )
            doc = self.lxmlize(bill_url, verify=False)
            bill.add_source(bill_url)

            # Capture sponsors
            sponsors = doc.xpath(
                '//dl[@class="summary-table"]/dt[text()="Sponsor(s)"]/'
                "following-sibling::dd[1]/ul/li[a]"
            )
            sponsor_type = "primary"
            for sponsor in sponsors:
                if sponsor.xpath("span/text()") == ["Additional Sponsors"]:
                    sponsor_type = "cosponsor"
                    continue

                chamber = None
                sponsor_name = sponsor.xpath("a/text()")[0]

                if sponsor_name.startswith("Rep.") or sponsor_name.startswith("House"):
                    chamber = "lower"
                    sponsor_name = sponsor_name.replace("Rep.", "").strip()
                elif sponsor_name.startswith("Sen.") or sponsor_name.startswith(
                    "Senate"
                ):
                    chamber = "upper"
                    sponsor_name = sponsor_name.replace("Sen.", "").strip()
                entity_type = (
                    "organization" if "committee" in sponsor_name.lower() else "person"
                )
                if sponsor_name and sponsor_name != "Less…":
                    bill.add_sponsorship(
                        name=sponsor_name,
                        classification=sponsor_type,
                        entity_type=entity_type,
                        primary=(sponsor_type == "primary"),
                        chamber=chamber,
                    )

            version_links = doc.xpath("//ul[contains(@class,'bill-path')]/li/div/a")

            for link in version_links:
                version_name = link.text_content().strip()

                # links are either directly to the item ("As Introduced")
                # or a div with the version name "As Introduced" followed by
                # multiple links named "Official" and "Unofficial"
                if "official" in version_name.lower():
                    printing_name = link.xpath("parent::div/text()")[0].strip()
                    version_name = f"{printing_name} ({version_name})"

                version_url = link.xpath("@href")[0]
                bill.add_version_link(
                    note=version_name,
                    url=version_url,
                    media_type="application/pdf",
                )

            # Identify the internal bill ID, used for actions and votes
            # If there is no internal bill ID, then it has no extra information
            try:
                internal_bill_id = re.search(
                    r'"bill/loadBillDetailedStatus/.+?/(\d+)"',
                    lxml.etree.tostring(doc).decode("utf-8"),
                ).group(1)
            except AttributeError:
                self.warning(
                    "Bill {} appears to have no activity".format(info["BillNumber"])
                )
                yield bill
                continue

            # Capture actions
            actions_url = "http://legislature.vermont.gov/bill/loadBillDetailedStatus/{0}/{1}".format(
                year_slug, internal_bill_id
            )
            actions_json = self.get(actions_url, verify=False)

            # Checks if page actually has json posted
            these_actions = []
            if "json" in actions_json.headers.get("Content-Type"):
                these_actions = json.loads(actions_json.text)["data"] or []
                bill.add_source(actions_url)
            else:
                # likely an error page: skip rather than save the bill with no
                # actions, which would wipe its stored actions on import
                self.warning(
                    "Skipping {}: actions response is not JSON".format(
                        info["BillNumber"]
                    )
                )
                continue

            for action in these_actions:
                action = {k: v for k, v in action.items() if v is not None}

                if "Signed by Governor" in action["FullStatus"]:
                    actor = "executive"
                elif action["ChamberCode"] == "H":
                    actor = "lower"
                elif action["ChamberCode"] == "S":
                    actor = "upper"
                else:
                    raise AssertionError("Unknown actor for bill action")

                # Categorize action
                action_classification = actions.categorize_actions(
                    action["FullStatus"].lower()
                )

                passed = actor in ("lower", "upper") and any(
                    x.strip().lower().startswith("aspassed")
                    for x in action.get("keywords", "").split(";")
                )

                # If both an action type and actor were assigned
                if action_classification:
                    action_type = action_classification

                    # if len(action_classification) > 1:
                    # actor = action_classification[1]

                    # third readings are classified above, but also mark passage
                    if passed and "reading-3" in action_type:
                        action_type.append("passage")

                # More action categorization
                # These classifications are done separately because they require more rules
                # in order to correctly classify

                elif passed:
                    action_type = "passage"

                elif (
                    "favorable report" in action["FullStatus"].lower()
                    and "by committee" in action["FullStatus"].lower()
                ):
                    action_type = "committee-passage"

                elif (
                    "proposal of amendment" in action["FullStatus"].lower()
                    and "passed" not in action["FullStatus"].lower()
                ):
                    action_type = "amendment-introduction"

                elif (
                    "become law without signature of governor"
                    in action["FullStatus"].lower()
                ):
                    actor = "executive"

                else:
                    action_type = None

                # Resolutions are often read and put on the calendar, or adopted, when
                # offered.
                # Concurrent ones aren't read: they go on the calendar the day
                # they are introduced (Joint Rule 16b).
                if (
                    actor == bill_chamber
                    and "resolution" in bill_type
                    and re.match(
                        r"read (&|and) (placed on calendar|adopted)"
                        r"|on consent calendar|adopted per joint rule"
                        r"|resolutions for adoption",
                        action["FullStatus"],
                        re.IGNORECASE,
                    )
                    and not any(
                        "introduction" in a["classification"] for a in bill.actions
                    )
                ):
                    if isinstance(action_type, str):
                        action_type = [action_type]
                    action_type = [*(action_type or []), "introduction"]

                # Manual fix for data error in
                # https://legislature.vermont.gov/bill/status/2020/H.511
                action["StatusDate"] = action["StatusDate"].replace("/0209", "/2019")

                # Manual fix for data error in
                # https://legislature.vermont.gov/bill/status/2020/H.754
                if bill_id == "H 754" and session == "2019-2020":
                    action["StatusDate"] = action["StatusDate"].replace(
                        "/0202", "/2020"
                    )

                # https://legislature.vermont.gov/bill/status/2020/H.942
                if bill_id == "H 942" and session == "2019-2020":
                    action["StatusDate"] = action["StatusDate"].replace(
                        "/0200", "/2020"
                    )

                action_date = datetime.datetime.strftime(
                    datetime.datetime.strptime(action["StatusDate"], "%m/%d/%Y"),
                    "%Y-%m-%d",
                )
                # strftime doesn't always pad year value (%Y)  (https://bugs.python.org/issue32195)
                # and sometimes this state has typos in year part of the StatusDate value
                # which can cause validation errors, so fix leading zeroes if they are missing
                if action_date.find("-") < 4:
                    action_date = ("0" * (4 - action_date.find("-"))) + action_date

                bill.add_action(
                    description=re.sub(HTML_TAGS_RE, "", action["FullStatus"]),
                    date=action_date,
                    chamber=actor,
                    classification=action_type,
                )

            # Capture votes
            # roll calls are the actions that have a VoteHeaderID
            votes_url = (
                "http://legislature.vermont.gov/bill/loadBillRollCalls/{0}/{1}".format(
                    year_slug, internal_bill_id
                )
            )
            bill.add_source(votes_url)

            for vote in these_actions:
                if not vote.get("VoteHeaderID"):
                    continue
                roll_call_id = vote["VoteHeaderID"]
                roll_call_url = (
                    "http://legislature.vermont.gov/bill/"
                    "loadBillRollCallDetails/{0}/{1}".format(year_slug, roll_call_id)
                )
                roll_call_json = self.get(roll_call_url, verify=False).text
                roll_call = json.loads(roll_call_json)["data"]

                roll_call_yea = []
                roll_call_nay = []
                roll_call_not_voting = []
                for member in roll_call:
                    member_name = full_names.get(
                        member["PersonID"],
                        member["MemberName"].split(" of ")[0].strip(),
                    )

                    if member["MemberVote"] == "Yea":
                        roll_call_yea.append(member_name)
                    elif member["MemberVote"] == "Nay":
                        roll_call_nay.append(member_name)
                    else:
                        roll_call_not_voting.append(member_name)

                if (
                    "Passed -- " in vote["FullStatus"]
                    # seems like we've seen both
                    or "Governor overridden" in vote["FullStatus"]
                    or "Governor overriden" in vote["FullStatus"]
                ):
                    did_pass = True
                elif (
                    "Failed -- " in vote["FullStatus"]
                    or "Veto of the Governor sustained" in vote["FullStatus"]
                ):
                    did_pass = False
                else:
                    raise AssertionError(
                        "Roll call vote result is unclear: " + vote["FullStatus"]
                    )

                # Check vote counts
                yea_count = int(re.search(r"Yeas = (\d+)", vote["FullStatus"]).group(1))
                nay_count = int(re.search(r"Nays = (\d+)", vote["FullStatus"]).group(1))

                vote_start_date = datetime.datetime.strftime(
                    datetime.datetime.strptime(vote["StatusDate"], "%m/%d/%Y"),
                    "%Y-%m-%d",
                )
                motion_text = re.sub(HTML_TAGS_RE, "", vote["FullStatus"]).strip()
                vote_identifer = (
                    vote["StatusDate"] + "--" + motion_text + "--" + roll_call_url
                )
                vote_to_add = VoteEvent(
                    identifier=vote_identifer,
                    bill=bill,
                    chamber=("lower" if vote["ChamberCode"] == "H" else "upper"),
                    start_date=vote_start_date,
                    motion_text=motion_text,
                    result="pass" if did_pass else "fail",
                    classification="passage",
                    legislative_session=session,
                )
                vote_to_add.add_source(roll_call_url)

                vote_to_add.set_count("yes", yea_count)
                vote_to_add.set_count("no", nay_count)
                vote_to_add.set_count("not voting", len(roll_call_not_voting))

                for member in roll_call_yea:
                    vote_to_add.yes(member)
                for member in roll_call_nay:
                    vote_to_add.no(member)
                for member in roll_call_not_voting:
                    vote_to_add.vote("not voting", member)

                yield vote_to_add

            # Witnesses:
            #   http://legislature.vermont.gov/bill/loadBillWitnessList/{year_slug}/{internal_bill_id}
            witnesses_doc_link_url = (
                "https://legislature.vermont.gov/bill/print/{0}/{1}/witnesses".format(
                    year_slug, bill_id_original_format
                )
            )
            bill.add_document_link(
                note="Witness List", url=witnesses_doc_link_url, media_type="text/html"
            )

            # Conference committee members:
            #   http://legislature.vermont.gov/bill/loadBillConference/{year_slug}/{bill_number}
            conferees_doc_link_url = (
                "https://legislature.vermont.gov/bill/print/{0}/{1}/conference".format(
                    year_slug, bill_id_original_format
                )
            )
            if doc.xpath('//div[@id="conference-members"]//li'):
                bill.add_document_link(
                    note="Conference Committee Members",
                    url=conferees_doc_link_url,
                    media_type="text/html",
                )

            # Committee meetings:
            #   http://legislature.vermont.gov/committee/loadHistoryByBill/{year_slug}?LegislationId={internal_bill_id}
            meetings_doc_link_url = (
                "https://legislature.vermont.gov/bill/print/{0}/{1}/meetings".format(
                    year_slug, bill_id_original_format
                )
            )
            bill.add_document_link(
                note="Committee Meetings",
                url=meetings_doc_link_url,
                media_type="text/html",
            )

            yield bill
