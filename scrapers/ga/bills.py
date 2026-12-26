import functools
import re
import requests
from collections import defaultdict

from openstates.scrape import Scraper, Bill, VoteEvent

from .util import (
    get_client,
    get_url,
    backoff,
    get_token,
    SESSION_SITE_IDS,
    SPECIAL_SESSION_SITE_URL_PARTS,
)

#         Methods (7):
#            GetLegislationDetail(xs:int LegislationId, )
#
#            GetLegislationDetailByDescription(ns2:DocumentType DocumentType,
#                                              xs:int Number, xs:int SessionId)
#
#            GetLegislationForSession(xs:int SessionId, )
#
#            GetLegislationRange(ns2:LegislationIndexRangeSet Range, )
#
#            GetLegislationRanges(xs:int SessionId,
#                           ns2:DocumentType DocumentType, xs:int RangeSize, )
#
#            GetLegislationSearchResultsPaged(ns2:LegislationSearchConstraints
#                                               Constraints, xs:int PageSize,
#                                               xs:int StartIndex, )
#            GetTitles()


member_cache = {}
SOURCE_URL = "https://www.legis.ga.gov/legislation/{bid}"

vote_name_pattern = re.compile(r"(.*), (\d+(?:ST|ND|RD|TH))", re.IGNORECASE)

OUTCOME_STATUS = r"Reconsidered|Passed|Adopted|Agreed|Lost"


def vote_classification(caption):
    """Classify a vote from its Caption, the motion voted on."""
    caption = caption.upper()
    if re.search(
        r"RECON|TABLE|ENGROSS|PREVIOUS QUESTION|WITHDRAW|\bCOMMIT\b|RULING|SUSPEND"
        r"|DISAGREE|INSIST|RECEDE|POSTPONE|REMOVE",
        caption,
    ):
        return []
    # "AGREE TO HOUSE SUBSTITUTE", "Agree to Senate Amendment"
    if "AGREE" in caption:
        return ["passage"]
    if "VETO" in caption:
        return ["veto-override"]
    if re.search(r"AMEND|SUBSTITUTE", caption) and not re.search(
        r"PASSAGE|CONSTITUTIONAL|BY SUBSTITUTE", caption
    ):
        return ["amendment"]
    # "PASSAGE BY SUBSTITUTE", "ADOPTION BY SUBSTITUTE",
    # "ADOPTION OF CONSTITUTIONAL AMENDMENT",
    # "Local Calendar", "UNCONTESTED HOUSE RESOLUTIONS"
    if re.search(r"PASSAGE|ADOPT|LOCAL|CALENDAR|UNCONTESTED", caption):
        return ["passage"]
    return []


class GABillScraper(Scraper):
    lservice = get_client("Legislation").service
    vservice = get_client("Votes").service
    mservice = get_client("Members").service
    lsource = get_url("Legislation")
    msource = get_url("Members")
    vsource = get_url("Votes")

    def get_member(self, member_id):
        if member_id in member_cache:
            return member_cache[member_id]

        mem = backoff(self.mservice.GetMember, member_id)
        member_cache[member_id] = mem
        return mem

    # a consent calendar is one roll call for dozens of bills
    @functools.lru_cache(maxsize=64)
    def get_vote(self, vote_id):
        return backoff(self.vservice.GetVote, vote_id)

    def scrape_subjects(self, session_id):
        """Build a mapping of legislation_id -> [subject names] via the REST API."""
        self._subjects = defaultdict(list)
        headers = {
            "Authorization": get_token(),
            "Content-Type": "application/json",
        }

        try:
            titles_resp = requests.get(
                "https://www.legis.ga.gov/api/georgia-code/titles",
                headers=headers,
                timeout=30,
            )
            titles = titles_resp.json()
        except Exception:
            self.warning("Could not load subject titles, skipping subjects.")
            return

        self.info(f"Found {len(titles)} subject categories")

        for title in titles:
            title_name = title["name"].strip()
            title_id = title["id"]

            try:
                page = 0
                while True:
                    resp = requests.post(
                        f"https://www.legis.ga.gov/api/Legislation/Search/250/{page}",
                        json={"sessionId": session_id, "titleIds": [title_id]},
                        headers=headers,
                        timeout=30,
                    )
                    if resp.status_code != 200:
                        break

                    data = resp.json()
                    results = data.get("results", [])
                    if not results:
                        break

                    for r in results:
                        lid = r["legislationId"]
                        self._subjects[lid].append(title_name)

                    if len(results) < 250:
                        break
                    page += 1
            except Exception:
                self.warning(
                    f"Could not load bills for subject '{title_name}', skipping."
                )
                continue

        self.info(f"Loaded subjects for {len(self._subjects)} bills")

    def scrape(self, session=None, chamber=None):
        bill_type_map = {
            "B": "bill",
            "R": "resolution",
            "JR": "joint resolution",
            "CR": "concurrent resolution",
        }

        chamber_map = {
            "H": "lower",
            "S": "upper",
            "J": "joint",
            "E": "legislature",  # Effective date
        }

        action_code_map = {
            "HI": None,
            "SI": None,
            "HH": ["filing"],
            "SH": ["filing"],
            "HPF": ["filing"],
            "HDSAS": None,
            "SPF": ["filing"],
            "HSR": ["reading-2"],
            "SSR": ["reading-2"],
            "HFR": ["reading-1"],
            "SFR": ["reading-1"],
            "HRECM": ["withdrawal", "referral-committee"],
            "SRECM": ["withdrawal", "referral-committee"],
            "SW&C": ["withdrawal", "referral-committee"],
            "HW&C": ["withdrawal", "referral-committee"],
            "HRA": ["passage"],
            "SRA": ["passage"],
            "HPA": ["passage"],
            "HRECO": None,
            "SPA": ["passage"],
            "HTABL": None,  # 'House Tabled' - what is this?
            "SDHAS": None,
            "HCFR": ["committee-passage-favorable"],
            "SCFR": ["committee-passage-favorable"],
            "HRAR": ["referral-committee"],
            "SRAR": ["referral-committee"],
            "STR": ["reading-3"],
            "SAHAS": ["concurrence"],
            "SE": ["passage"],
            "SR": ["referral-committee"],
            "HTRL": ["reading-3", "failure"],
            "HTR": ["reading-3"],
            "S3RLT": ["reading-3", "failure"],
            "HASAS": ["concurrence"],
            "S3RPP": None,
            "STAB": None,
            "SRECO": None,
            "SAPPT": None,
            "HCA": None,
            "HNOM": None,
            "HTT": None,
            "STT": None,
            "SRECP": None,
            "SCRA": None,
            "SNOM": None,
            "S2R": ["reading-2"],
            "H2R": ["reading-2"],
            # engrossment closes a bill to amendment before third reading
            "SENG": None,
            "HENG": None,
            "HPOST": None,
            "HCAP": None,
            "SDSG": ["executive-signature"],
            "SSG": ["executive-receipt"],
            "Signed Gov": ["executive-signature"],
            "HDSG": ["executive-signature"],
            "HSG": ["executive-receipt"],
            "EFF": None,
            "HRP": None,
            "STH": None,
            "HTS": None,
        }
        sid = SESSION_SITE_IDS[session]

        self.scrape_subjects(sid)

        legislation = backoff(self.lservice.GetLegislationForSession, sid)[
            "LegislationIndex"
        ]

        for leg in legislation:
            lid = leg["Id"]
            instrument = backoff(self.lservice.GetLegislationDetail, lid)
            history = [x for x in instrument["StatusHistory"][0]]

            actions = reversed(
                [
                    {
                        "code": x["Code"],
                        "action": x["Description"],
                        "_guid": x["Id"],
                        "date": x["Date"],
                    }
                    for x in history
                ]
            )

            guid = instrument["Id"]

            # A little bit hacky.
            bill_prefix = instrument["DocumentType"]
            bill_chamber = chamber_map[bill_prefix[0]]
            bill_type = bill_type_map[bill_prefix[1:]]

            bill_id = "%s %s" % (bill_prefix, instrument["Number"])
            if instrument["Suffix"]:
                bill_id += instrument["Suffix"]

            # special session bills get a suffix that doesn't show up in the site
            bill_id = bill_id.replace("EX", "")

            title = instrument["Caption"]
            description = instrument["Summary"]

            if title is None:
                continue

            bill = Bill(
                bill_id,
                legislative_session=session,
                chamber=bill_chamber,
                title=title,
                classification=bill_type,
            )
            bill.add_abstract(description, note="description")
            bill.extras = {"guid": guid}

            if instrument["Votes"]:
                listed_votes = [
                    self.get_vote(v["VoteId"])
                    for v in instrument["Votes"]["VoteListing"]
                ]

                # GetVote has no result, and yeas > nays isn't enough to pass
                # (HB 1324: 87-76, short of the 91 needed). The status history
                # logs each outcome ("House Third Reading Lost", "House
                # Reconsidered", "Senate Passed/Adopted") minutes to an hour
                # after the vote, so pair a chamber's outcomes for the day, in
                # order, with its passage votes for the day, in order, and fail
                # the votes paired with a "Lost" status.
                lost_votes = set()
                unpaired = sorted(
                    (
                        v
                        for v in listed_votes
                        if vote_classification(v["Caption"] or "") == ["passage"]
                    ),
                    key=lambda v: v["Date"],
                )
                for status in sorted(history, key=lambda s: s["Date"]):
                    branch = {"H": "House", "S": "Senate"}.get(status["Code"][0])
                    if not branch or not re.search(
                        OUTCOME_STATUS, status["Description"]
                    ):
                        continue
                    for v in unpaired:
                        if (
                            v["Branch"] == branch
                            and v["Date"].date() == status["Date"].date()
                            and v["Date"] <= status["Date"]
                        ):
                            unpaired.remove(v)
                            if "Lost" in status["Description"]:
                                lost_votes.add(v["VoteId"])
                            break

                for listed_vote in listed_votes:
                    date = listed_vote["Date"].strftime("%Y-%m-%d")
                    # Description is the roll call ("House Vote #665 - ..."),
                    # Caption the motion ("PASSAGE", "MOTION TO ENGROSS")
                    identifier = listed_vote["Description"] or str(
                        listed_vote["VoteId"]
                    )
                    caption = (listed_vote["Caption"] or "").strip()

                    if listed_vote["VoteId"] in lost_votes:
                        result = "fail"
                    elif listed_vote["Yeas"] > listed_vote["Nays"]:
                        result = "pass"
                    else:
                        result = "fail"

                    vote = VoteEvent(
                        start_date=date,
                        motion_text=caption or identifier,
                        identifier=identifier,
                        chamber={"House": "lower", "Senate": "upper"}[
                            listed_vote["Branch"]
                        ],
                        result=result,
                        classification=vote_classification(caption),
                        bill=bill,
                    )
                    vote.set_count("yes", listed_vote["Yeas"])
                    vote.set_count("no", listed_vote["Nays"])

                    vote.add_source(self.vsource, note="api")
                    # captions repeat on a bill and day, the roll call doesn't
                    vote.dedupe_key = f"{bill}#{date}#{identifier}"

                    methods = {
                        "Yea": "yes",
                        "Nay": "no",
                        "Excused": "excused",
                        "NotVoting": "not voting",
                    }

                    # the source counts vacant seats as NotVoting
                    vacant = 0
                    if listed_vote["Votes"] is not None:
                        for vdetail in listed_vote["Votes"][0]:
                            whom = vdetail["Member"]
                            how = vdetail["MemberVoted"]
                            if whom["Name"] == "VACANT":
                                vacant += 1
                                continue
                            district = vote_name_pattern.search(whom["Name"]).group(2)
                            member = self.get_member(whom["Id"])
                            name = "{First} {Last}".format(**dict(member["Name"]))
                            vote.vote(methods.get(how, "other"), name, note=district)
                    vote.set_count("excused", listed_vote["Excused"])
                    vote.set_count("not voting", listed_vote["NotVoting"] - vacant)

                    yield vote

            ccommittees = defaultdict(list)
            committees = instrument["Committees"]
            if committees:
                for committee in committees[0]:
                    ccommittees[
                        {"House": "lower", "Senate": "upper"}[committee["Type"]]
                    ].append(committee["Name"])

            introduced = False
            for action in actions:
                action_chamber = chamber_map[action["code"][0]]

                try:
                    action_types = action_code_map[action["code"]]
                except KeyError:
                    error_msg = (
                        "Code {code} for action {action} not recognized.".format(
                            code=action["code"], action=action["action"]
                        )
                    )

                    self.logger.warning(error_msg)

                    action_types = None

                # vetos carry the same status as executive signed, "Signed Gov".
                # see https://www.legis.ga.gov/legislation/64713
                if "veto" in action["action"].lower():
                    action_types = ["executive-veto"]

                # A bill is introduced at its first reading, the first action after
                # it is filed in the hopper. Some resolutions are adopted without one.
                if not introduced and action["code"] not in ("HH", "SH", "HPF", "SPF"):
                    introduced = True
                    # HWREC and SWREC: withdrawn before being read
                    if not action["code"].endswith("WREC"):
                        action_types = (action_types or []) + ["introduction"]

                committees = []
                if action_types and any(("committee" in x for x in action_types)):
                    committees = [str(x) for x in ccommittees.get(action_chamber, [])]

                act = bill.add_action(
                    action["action"],
                    action["date"].strftime("%Y-%m-%d"),
                    classification=action_types,
                    chamber=action_chamber,
                )
                for committee in committees:
                    act.add_related_entity(committee, "organization")
                act.extras = {"code": action["code"], "guid": action["_guid"]}

                if action["action"].startswith("Act "):
                    act_year = action["date"].strftime("%Y")
                    bill.add_citation(
                        f"Acts of Georgia, {act_year}",
                        action["action"],
                        citation_type="chapter",
                    )

            sponsors = []
            if instrument["Authors"]:
                sponsors = instrument["Authors"]["Sponsorship"]
                if "Sponsors" in instrument and instrument["Sponsors"]:
                    sponsors += instrument["Sponsors"]["Sponsorship"]

            # 4976 is Sheila McNeill
            # whose profile is currently causing 500 errors
            sponsors = [
                (x["Type"], self.get_member(x["MemberId"]))
                for x in sponsors
                if x["MemberId"] != 4976
            ]

            for typ, sponsor in sponsors:
                name = "{First} {Last}".format(**dict(sponsor["Name"]))
                bill.add_sponsorship(
                    name,
                    entity_type="person",
                    classification="primary" if "Author" in typ else "secondary",
                    primary="Author" in typ,
                )

            for version in instrument["Versions"]["DocumentDescription"]:
                name, url, doc_id, version_id = [
                    version[x] for x in ["Description", "Url", "Id", "Version"]
                ]
                if session == "2021_ss":
                    # gets http://www.legis.ga.gov/Legislation/2021EX/202712.pdf
                    # need https://www.legis.ga.gov/api/legislation/document/2021EX/202712
                    bill_bit = re.search(r"n/(.*)\.pdf", url).group(1)
                    url = (
                        f"https://www.legis.ga.gov/api/legislation/document/{bill_bit}"
                    )
                if session in ["2023_ss", "2026_ss"]:
                    # Last couple special sessions the url provided in instrument["Versions"]["DocumentDescription"]
                    # is wrong, so it'll look like http://www.legis.ga.gov/Legislation/2026EX/249298.pdf
                    # but that URL does not resolve (gets 404 on GA page)
                    # the web UI actually gets to you to a path that uses a varient session ID and the doc_id
                    # like https://www.legis.ga.gov/api/legislation/document/2026EX/249298
                    url = f"https://www.legis.ga.gov/api/legislation/document/{SPECIAL_SESSION_SITE_URL_PARTS[session]}/{doc_id}"
                link = bill.add_version_link(name, url, media_type="application/pdf")
                link["extras"] = {
                    "_internal_document_id": doc_id,
                    "_version_id": version_id,
                }

            for subject in self._subjects.get(lid, []):
                bill.add_subject(subject)

            bill.add_source(self.msource, note="api")
            bill.add_source(self.lsource, note="api")
            bill.add_source(SOURCE_URL.format(**{"session": session, "bid": guid}))

            yield bill
