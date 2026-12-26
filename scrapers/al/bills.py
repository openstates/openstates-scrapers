import datetime
import pytz
import json
import lxml
import re
import time
import dateutil
from openstates.scrape import Scraper, Bill, VoteEvent
from openstates.exceptions import EmptyScrape
from utils.media import get_media_type
from .actions import Categorizer

# ---------------------------------------------------------------------------
# NOTE (2026-12-02): Alabama migrated their legislature website from
#   https://alison.legislature.state.al.us
# to:
#   https://alaleg.gov
#
# The old domain now returns an HTTP 308 permanent redirect to the new one.


class ALBillScraper(Scraper):
    categorizer = Categorizer()
    chamber_map = {"Senate": "upper", "House": "lower"}
    bill_types = {"B": "bill", "R": "resolution"}
    vote_types = {"P": "not voting", "A": "abstain", "Y": "yes", "N": "no"}
    tz = pytz.timezone("US/Eastern")
    gql_url = "https://alaleg.gov/graphql"
    session_year = ""
    session_type = ""
    session_identifier = ""
    bill_ids = set()
    vote_keys = set()
    count = 0
    act_failures = 0
    last_act_request = 0

    gql_headers = {
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Content-Type": "application/json",
        "Origin": "https://alaleg.gov",
        "Referer": "https://alaleg.gov/",
        # Required: the new backend 403s any request missing this header.
        # See module docstring above for how this was discovered.
        "X-Requested-With": "XMLHttpRequest",
    }

    def scrape(self, session):
        scraper_ids = self.jurisdiction.get_scraper_ids(session)
        self.session_year = scraper_ids["session_year"]
        self.session_type = scraper_ids["session_type"]
        self.session_identifier = session

        for bill_type in ["B", "R"]:
            yield from self.scrape_bill_type(session, bill_type, 0, 50)

        if self.count == 0:
            raise EmptyScrape

    def scrape_bill_type(self, session: str, bill_type: str, offset: int, limit: int):
        self.info(f"Scraping {bill_type} offset {offset} limit {limit}")

        json_data = {
            "query": """query bills($instrumentType: InstrumentType, $sessionAbbreviation: String, $offset: Int, $limit: Int) {
            instruments(
                where: [{sessionAbbreviation: {eq: $sessionAbbreviation}, instrumentType: {eq: $instrumentType}}]
                limit: $limit
                offset: $offset
            ) {
                data {
                id
                session { year }
                instrumentNbr
                sponsor { fullName }
                body
                subject
                shortTitle
                assignedCommittee
                allCommittees
                prefiledDate
                firstReadDate
                currentStatus
                lastAction
                actSummary
                viewEnacted
                companionInstrumentNbr
                effectiveDateCertain
                effectiveDateOther
                instrumentType
                sessionAbbreviation
                introducedFileUrl
                engrossedFileUrl
                enrolledFileUrl
                __typename
                }
                count
                __typename
            }
            }""",
            "variables": {
                "sessionAbbreviation": self.session_identifier,
                "instrumentType": bill_type,
                "offset": offset,
                "limit": limit,
            },
        }

        page = self.post(
            self.gql_url, headers=self.gql_headers, json=json_data, verify=False
        )
        page = json.loads(page.content)

        if page["data"]["instruments"]["count"] < 1:
            return

        for row in page["data"]["instruments"]["data"]:
            chamber = self.chamber_map[row["body"]]
            # some bills have no title, but a good subject which is close
            title = (row["shortTitle"] or "").strip() or (row["subject"] or "").strip()
            if not title:
                self.warning(
                    f"No title or subject for {row['instrumentNbr']}, skipping"
                )
                continue

            # prevent duplicates
            bill_id = row["instrumentNbr"]
            if bill_id in self.bill_ids:
                continue
            else:
                self.bill_ids.add(bill_id)

            bill = Bill(
                identifier=bill_id,
                legislative_session=session,
                title=title,
                chamber=chamber,
                classification=self.bill_types[row["instrumentType"]],
            )

            sponsor_name = (row.get("sponsor") or {}).get("fullName")
            if sponsor_name and sponsor_name.strip() != "":
                bill.add_sponsorship(
                    name=sponsor_name,
                    entity_type="person",
                    classification="primary",
                    primary=True,
                )
            else:
                self.warning(f"No sponsors for {bill_id}")
                continue

            # AL removed instrumentUrl from API as of 1/20/25
            bill.add_source(
                f"https://alaleg.gov/legislation/{bill_id}-{row['sessionAbbreviation']}"
            )

            self.scrape_versions(bill, row)
            yield from self.scrape_rest(bill, row)

            # some subjects are super long & more like abstracts, but it looks like whatever is before a comma or
            # semicolon is a clear enough subject. Adds the full given Subject as an Abstract & splits to add that
            # first real subject as one
            if row["subject"]:
                full_subject = row["subject"].strip()
                bill.add_abstract(full_subject, note="full subject")
                first_sub = re.split(",|;", full_subject)
                bill.add_subject(first_sub[0])

            if row["companionInstrumentNbr"]:
                bill.add_related_bill(
                    row["companionInstrumentNbr"], session, "companion"
                )

            bill.extras["AL_BILL_ID"] = row["id"]

            self.count += 1
            yield bill

        # no need to paginate again if we max the last page
        if page["data"]["instruments"]["count"] > offset:
            yield from self.scrape_bill_type(session, bill_type, offset + 50, limit)

    # this is one api call to grab the actions (incl. nested vote summaries),
    # fiscal notes, and budget isolation resolutions. In the new schema these
    # are all fields directly on `instrument` rather than separate top-level
    # queries (`instrumentHistories`/`fiscalNotes`/`birs` no longer exist as
    # Query fields).
    def scrape_rest(self, bill: Bill, bill_row: dict):

        json_data = {
            "query": """query billModal(
            $sessionAbbreviation: String,
            $instrumentNbr: String,
            $instrumentType: InstrumentType
            ) {
            instrument: instrument(
                where: {
                sessionAbbreviation: { eq: $sessionAbbreviation }
                instrumentNbr: { eq: $instrumentNbr }
                instrumentType: { eq: $instrumentType }
                }
            ) {
                id
                instrumentNbr
                currentStatus
                shortTitle
                introducedFileUrl
                engrossedFileUrl
                enrolledFileUrl
                viewEnacted
                actNbr
                history {
                instrumentNbr
                calendarDate
                body
                matter
                amdSub
                amdSubFileUrl
                committee
                rollCallNbr
                voteSummary {
                    rollCallNbr
                    yeas
                    nays
                    abstains
                    passes
                    votes {
                    vote
                    member { fullName }
                    }
                }
                }
                fiscalNotes {
                description
                fileUrl
                sortOrder
                }
                birs {
                matter
                calendarDate
                }
                __typename
            }
            }
            """,
            "variables": {
                "instrumentNbr": bill_row["instrumentNbr"],
                "sessionAbbreviation": bill_row["sessionAbbreviation"],
                "instrumentType": bill_row["instrumentType"],
            },
        }

        page = self.post(
            self.gql_url, headers=self.gql_headers, json=json_data, verify=False
        )
        page = json.loads(page.content)

        instrument = page["data"]["instrument"]
        if instrument and instrument.get("history"):
            yield from self.scrape_actions(
                bill, instrument["history"], bill_row, instrument["actNbr"]
            )

        for row in (instrument or {}).get("fiscalNotes") or []:
            bill.add_document_link(
                f"Fiscal Note: {row['description']}",
                row["fileUrl"],
                media_type="application/pdf",
                on_duplicate="ignore",
            )

        for row in (instrument or {}).get("birs") or []:
            # So far it looks like "birs" do not have url
            if "fileUrl" in row:
                bill.add_document_link(
                    f"Budget Isolation Resolution: {row['matter']}",
                    row["url"],
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )

    def scrape_versions(self, bill: Bill, row: dict):
        if row["introducedFileUrl"]:
            bill.add_version_link(
                "Introduced",
                url=row["introducedFileUrl"],
                media_type="application/pdf",
            )
        if row["engrossedFileUrl"]:
            bill.add_version_link(
                "Engrossed",
                url=row["engrossedFileUrl"],
                media_type="application/pdf",
            )
        if row["enrolledFileUrl"]:
            bill.add_version_link(
                "Enrolled",
                url=row["enrolledFileUrl"],
                media_type="application/pdf",
            )

    # The history shows "Enacted" for signed and unsigned acts alike. Only the
    # Secretary of State's act page says which it was, and when.
    # Never raises, the bill is complete without it.
    def scrape_act(self, bill: Bill, act_number: str):
        if self.act_failures >= 3:
            return

        year, _, number = act_number.partition("-")
        url = (
            "https://arc-sos.state.al.us/cgi/actdetail.mbr/detail"
            f"?page=act&year={year}&act={number}"
        )
        # the site answers "You have exceeded the number accesses allowed"
        # after about 70 pages in 5 minutes; one every 6 seconds is fine
        time.sleep(max(0, self.last_act_request + 6 - time.time()))
        self.last_act_request = time.time()
        try:
            content = self.get(url, timeout=30).content
            if b"You have exceeded the number" in content:
                raise ValueError("rate limited")
        except Exception as e:
            self.act_failures += 1
            self.warning(f"No governor's decision for act {act_number}: {e!r}")
            if self.act_failures >= 3:
                self.warning("Skipping act pages for the rest of this scrape")
            return
        self.act_failures = 0

        # new acts can take a while to be posted
        try:
            act = {}
            for label in lxml.html.fromstring(content).xpath(
                "//td[@class='aiSosDetailDesc']"
            ):
                value = label.xpath("string(following-sibling::td[1])")
                act[label.text_content().strip()] = " ".join(value.split())

            # HB 1 is "H - 1" there, HJR 1 is "HJR - 1"
            act_bill = act["Bill Number"].replace(" - ", "")
            if act_bill != re.sub(r"^([HS])B", r"\1", bill.identifier):
                raise ValueError(f"page is for {act_bill}")

            signed = {"Yes": True, "No": False}[act["Signed by Governor"]]
            act_date = self.tz.localize(
                datetime.datetime.strptime(
                    act["Approved Date and Time"].split()[0], "%m-%d-%Y"
                )
            )
        except Exception as e:
            self.warning(f"No governor's decision for act {act_number}: {e!r}")
            return
        bill.add_source(url)

        # proposed constitutional amendments go to the voters, not the governor
        if act.get("Category") == "Amendment":
            return
        # some pages have a date from before the governor got the bill
        if any(
            act_date < a["date"]
            for a in bill.actions
            if "executive-receipt" in a["classification"]
        ):
            self.warning(f"Act {act_number} has a wrong approval date: {act_date}")
            return
        bill.add_action(
            chamber="executive",
            description=(
                "Approved by Governor"
                if signed
                else "Became law without Governor's signature"
            ),
            date=act_date,
            classification="executive-signature" if signed else "became-law",
        )
        # actions are stored in list order and "Enacted" comes after approval
        texts = [a["description"] for a in bill.actions]
        if "Enacted" in texts:
            bill.actions.insert(texts.index("Enacted"), bill.actions.pop())

    # `histories` here is now the list returned directly by
    # `instrument.history` (see scrape_rest), not a `{data: [...]}` wrapper.
    # Each history row may carry a nested `voteSummary` (see scrape_vote).
    def scrape_actions(
        self, bill: Bill, histories: list, bill_row: dict, act_number: str
    ):

        if bill_row["prefiledDate"]:
            action_date = dateutil.parser.parse(bill_row["prefiledDate"])
            action_date = self.tz.localize(action_date)
            bill.add_action(
                chamber=self.chamber_map[bill_row["body"]],
                description="Filed",
                date=action_date,
                classification="filing",
            )

        for row in histories:
            action_text = row["matter"]

            if not action_text or action_text == "":
                self.warning(f"Skipping blank action for {bill}")
                continue

            if row["committee"]:
                action_text = f"{row['matter']} ({row['committee']})"

            action_date = dateutil.parser.parse(row["calendarDate"])
            action_date = self.tz.localize(action_date)

            action_attr = self.categorizer.categorize(row["matter"])
            action_class = action_attr["classification"]
            if not row["body"] or row["body"] == "":
                self.warning(f"No chamber for {action_text}, skipping")
                continue

            bill.add_action(
                chamber=self.chamber_map[row["body"]],
                description=action_text,
                date=action_date,
                classification=action_class,
            )

            if row["amdSubFileUrl"]:
                bill.add_version_link(
                    row["matter"],
                    url=row["amdSubFileUrl"],
                    media_type=get_media_type(row["amdSubFileUrl"]),
                    on_duplicate="ignore",
                )

            if row["rollCallNbr"] and row.get("voteSummary"):
                yield from self.scrape_vote(bill, row, bill_row["sessionAbbreviation"])

        if act_number:
            self.scrape_act(bill, act_number)

    # NOTE: the old standalone `rollCallVotes(sessionAbbreviation, body,
    # rollCallNbr)` query no longer exists -- vote totals + individual votes
    # now come back inline as `voteSummary` on each `instrument.history` row
    # (fetched in scrape_rest), so no extra HTTP request is needed per vote.
    # This method's signature/behavior is kept the same as the original
    # bills.py for minimal diff, but it now reads from `action_row["voteSummary"]`
    # instead of making a new request.
    def scrape_vote(self, bill, action_row, session_abbr):
        # roll call numbers are only unique per chamber per session
        vote_chamber = self.chamber_map[action_row["body"]]
        vote_key = f"{bill.identifier}#{vote_chamber}#{action_row['rollCallNbr']}"
        if vote_key in self.vote_keys:
            return
        self.vote_keys.add(vote_key)

        roll = action_row["voteSummary"]
        if not roll or not roll["votes"]:
            self.warning(f"No roll call data for {vote_key}")
            return

        # most motions end in "- Adopted/Lost Roll Call N"; abstentions don't count against passage
        if re.search(r"\b(Lost|Failed)\b", action_row["matter"]):
            passed = False
        elif re.search(r"Adopted|Passed", action_row["matter"]):
            passed = True
        else:
            passed = roll["yeas"] > roll["nays"]

        vote = VoteEvent(
            start_date=self.transform_date(action_row["calendarDate"]),
            motion_text=action_row["matter"],
            bill_action=action_row["matter"],
            result="pass" if passed else "fail",
            chamber=vote_chamber,
            bill=bill,
            classification=[],
        )
        vote.dedupe_key = vote_key

        vote.set_count("yes", roll["yeas"])
        vote.set_count("no", roll["nays"])
        vote.set_count("abstain", roll["abstains"])
        # Pass in AL is "i am passing on voting" not "i want the bill to pass"
        vote.set_count("not voting", roll["passes"])

        vote.add_source(
            f"https://alaleg.gov/legislation/{bill.identifier}-{session_abbr}"
            f"/{action_row['body']}-R{action_row['rollCallNbr']}"
        )

        for row in roll["votes"]:
            member_name = (row.get("member") or {}).get("fullName")
            if not member_name:
                continue
            vote.vote(self.vote_types[row["vote"]], member_name)

        yield vote

    # The api gives us dates as m-d-Y but needs them in Y-m-d
    def transform_date(self, date: str) -> str:
        date = dateutil.parser.parse(date)
        return date.strftime("%Y-%m-%d")
