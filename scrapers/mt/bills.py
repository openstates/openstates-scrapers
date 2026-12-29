from openstates.scrape import Scraper, Bill, VoteEvent

from .actions import categorize_actions
import re
import scrapelib
import dateutil
import pytz


class MTBillScraper(Scraper):
    tz = pytz.timezone("America/Denver")
    results_per_page = 100

    session_ord = None
    mt_session_id = None

    bill_chambers = {
        "H": "lower",
        "S": "upper",
        "L": "legislature",  # draft requests
    }

    bill_types = {"B": "bill", "J": "joint resolution", "R": "resolution", "C": "bill"}

    # A draft has no document until its text has gone through review, so one
    # that only has these statuses would be a 404.
    unwritten_draft_statuses = {
        "(LC) Drafter Assigned",
        "(LC) Draft On Hold",
        "(LC) Draft Taken Off Hold",
        "(LC) Draft Died in Process",
        "(LC) Draft Canceled",
    }

    # Most amendment PDFs are the whole bill with the amendment inserted. Only the
    # "condensed" ones and HB 2's per-section ones (HB0002.002.001.A.023_...) are
    # limited to the amended parts.
    amendment_only_re = re.compile(r"final-condensed|\.\d{3}\.[A-Z]\.\d{3}_")

    # legislator and action lookup tables for populating votes
    legislators_by_id = {}
    actions_by_id = {}

    def scrape(self, session=None):

        for i in self.jurisdiction.legislative_sessions:
            if i["identifier"] == session:
                self.session_ord = i.get("extras", {}).get("legislatureOrdinal", None)
                self.mt_session_id = i["_scraped_name"]
                self.session_year = i["start_date"][0:4]
                self.new_api_session_identifier = i.get("extras", {}).get(
                    "newAPIIdentifier", None
                )

        # MT appears to have two sets of endpoints to its API: archive and [non-archive]
        # if we are missing a new_api_identifier for the session, use the archive endpoint
        if self.new_api_session_identifier is None:
            yield from self.scrape_archive_list_page(session, 0)
        else:
            # Get prerequisite data
            self.scrape_standing_committees()
            self.scrape_non_standing_committees()
            self.scrape_requesting_agencies()
            self.scrape_legislators()

            # scrape bills (TODO: votes)
            yield from self.scrape_list_page(session, 0)

    def scrape_legislators(self):
        self.legislators = []
        url = "https://api.legmt.gov/legislators/v1/legislators"
        response = self.get(url).json()

        for legislator in response:
            # The API now nests term-specific fields (chamber, party, district,
            # start/end dates, position) inside a "legislativeTerms" array, with
            # one entry per legislative term. Select the term that matches the
            # session we are scraping, falling back to the most recent term.
            term = self._select_legislative_term(legislator)

            party = term.get("politicalParty") if term else None
            district = term.get("district") if term else None

            self.legislators.append(
                {
                    "id": legislator["id"],
                    "first_name": legislator["firstName"],
                    "last_name": legislator["lastName"],
                    "middle_name": legislator["middleName"],
                    "start_date": term.get("startDate") if term else None,
                    "end_date": term.get("endDate") if term else None,
                    "chamber": "upper"
                    if (term and term.get("chamber") == "SENATE")
                    else "lower",
                    "party": party["name"] if party else None,
                    "district": district["number"] if district else None,
                    "email": legislator["emailAddress"],
                    "legislative_position": term.get("position")
                    if term and term.get("position")
                    else None,
                }
            )

            display_name = " ".join(
                filter(
                    None,
                    [
                        legislator["namePrefix"],
                        legislator["firstName"],
                        legislator["middleName"],
                        legislator["lastName"],
                        legislator["nameSuffix"],
                    ],
                )
            )

            self.legislators_by_id[str(legislator["id"])] = display_name

    def _select_legislative_term(self, legislator: dict) -> dict:
        """
        Pick the legislative term that matches the session being scraped.

        The MT API returns a "legislativeTerms" array per legislator, each tied
        to a "legislature" (identified by id/ordinals). Prefer the term whose
        legislature matches the current session; otherwise fall back to the term
        with the latest start date, or an empty dict if none exist.
        """
        terms = legislator.get("legislativeTerms") or []
        if not terms:
            return {}

        # The API does not guarantee term ordering, so each preference is
        # evaluated in its own full pass. Matching on legislature id is the most
        # reliable, so it takes precedence over matching on the ordinal.
        if self.new_api_session_identifier is not None:
            for term in terms:
                legislature = term.get("legislature") or {}
                if legislature.get("id") == self.new_api_session_identifier:
                    return term

        if self.session_ord is not None:
            for term in terms:
                legislature = term.get("legislature") or {}
                if str(legislature.get("ordinals")) == str(self.session_ord):
                    return term

        # Fall back to the most recent term by start date.
        return max(terms, key=lambda t: t.get("startDate") or "")

    def scrape_requesting_agencies(self):
        self.requesting_agencies = []
        url = "https://api.legmt.gov/legislators/v1/organizations"
        response = self.get(url).json()

        for agency in response:
            self.requesting_agencies.append(
                {
                    "id": agency["id"],
                    "name": agency["name"],
                    "type": agency["type"],
                }
            )

    def scrape_non_standing_committees(self):
        self.non_standing_committees = []
        url = "https://api.legmt.gov/committees/v1/nonStandingCommittees/search"
        params = {"limit": 500, "offset": 0}
        json_data = {"legislatureIds": [self.new_api_session_identifier]}
        response = self.post(url, params=params, json=json_data).json()

        for committee in response["content"]:
            cmte_code = committee["committeeDetails"]["committeeCode"]
            self.non_standing_committees.append(
                {
                    "id": committee["id"],
                    "committee_code_id": cmte_code["id"],
                    "name": cmte_code["name"],
                    "code": cmte_code["code"],
                    "type": cmte_code["committeeType"]["description"],
                }
            )

    def scrape_standing_committees(self):
        self.standing_committees = []
        url = f"https://api.legmt.gov/committees/v1/standingCommittees/findBySessionId?sessionId={self.new_api_session_identifier}"
        response = self.get(url).json()

        for committee in response:
            cmte_code = committee["committeeDetails"]["committeeCode"]
            self.standing_committees.append(
                {
                    "id": committee["id"],
                    "committee_code_id": cmte_code["id"],
                    "name": cmte_code["name"],
                    "chamber": committee["chamber"],
                    "code": cmte_code["code"],
                }
            )

    def scrape_list_page(self, session, page_num: int):
        self.info(f"Scraping page {str(page_num)}")
        params = {
            "limit": "1000",
            "offset": str(page_num),
            "sort": ["billType.code,desc", "billNumber,asc", "draft.draftNumber,asc"],
        }

        json_data = {
            "sessionIds": [self.new_api_session_identifier],
        }

        response = self.post(
            "https://api.legmt.gov/bills/v1/bills/search", params=params, json=json_data
        ).json()

        for row in response["content"]:
            is_draft = False
            if row["billNumber"]:
                bill_id = f"{row['billType']['code']} {row['billNumber']}"
            else:
                bill_id = row["draft"]["draftNumber"]
                is_draft = True

            chamber = self.bill_chambers[bill_id[0]]
            title = row["draft"]["shortTitle"]
            bill = Bill(
                bill_id,
                legislative_session=session,
                chamber=chamber,
                title=title,
                classification=self.bill_types[bill_id[1]],
            )

            bills_base_url = "https://bills.legmt.gov/#"
            if is_draft:
                source_url = f"{bills_base_url}/lc/bill/{self.new_api_session_identifier}/{row['draft']['draftNumber']}"
            else:
                source_url = (
                    f"{bills_base_url}/laws/bill/{self.new_api_session_identifier}/{row['draft']['draftNumber']}"
                    f"?open_tab=sum"
                )
            bill.add_source(source_url)

            if not is_draft:
                # attempt to add a bill relation to the LC/draft version of this bill
                bill.add_related_bill(row["draft"]["draftNumber"], session, "replaces")

            self.scrape_actions(bill, row)
            self.scrape_extras(bill, row)
            self.scrape_subjects(bill, row)

            if not is_draft:
                self.scrape_versions(bill, row["billType"]["code"], row["billNumber"])
                if row["draft"]["fiscalNote"]:
                    self.scrape_fiscal_note(
                        bill, row["billType"]["code"], row["billNumber"]
                    )
            if not is_draft or any(
                status["billStatusCode"]["name"] not in self.unwritten_draft_statuses
                for status in row["draft"]["billStatuses"]
            ):
                self.scrape_lc_versions(bill, row["draft"]["draftNumber"])

            if row["sponsorId"]:
                for legislator in self.legislators:
                    if row["sponsorId"] == legislator["id"]:
                        sponsor_name = (
                            f"{legislator['first_name']} {legislator['last_name']}"
                        )
                        bill.add_sponsorship(
                            sponsor_name,
                            classification="primary",
                            entity_type="person",
                            primary=True,
                        )

            yield bill
            # LC drafts have no floor or committee votes
            if not is_draft:
                yield from self.scrape_votes(bill, str(row["id"]))
                yield from self.scrape_committee_votes(bill, str(row["id"]))

        if response["totalPages"] > page_num + 1:
            yield from self.scrape_list_page(session, page_num + 1)

    def classify_action(self, bill: Bill, name: str, chamber: str) -> list:
        classification = categorize_actions(name)
        # the API lists a few introductions twice, and HB 1 (2025) as introduced
        # in the Senate too; keep one, in the chamber of origin
        if "introduction" in classification and (
            chamber != self.bill_chambers[bill.identifier[0]]
            or any("introduction" in a["classification"] for a in bill.actions)
        ):
            classification.remove("introduction")
        return classification

    def scrape_actions(self, bill: Bill, row: dict):
        for action in row["draft"]["billStatuses"]:
            name = action["billStatusCode"]["name"]
            # Try to add committee Name to description where applicable
            standing_committee_id = action["standingCommitteeId"]
            committee = None

            if standing_committee_id:
                committee = next(
                    (
                        comm
                        for comm in self.standing_committees
                        if comm.get("id") == standing_committee_id
                    ),
                    None,
                )
            description = f"{name} - {committee['name']}" if committee else name

            when = dateutil.parser.parse(action["timeStamp"])
            when = self.tz.localize(when)
            if "(H)" in name:
                chamber = "lower"
            elif "(S)" in name:
                chamber = "upper"
            else:
                chamber = "legislature"

            bill.add_action(
                description,
                date=when,
                chamber=chamber,
                classification=self.classify_action(bill, name, chamber),
            )

            # we want to be able to look up the action name later for votes
            self.actions_by_id[str(action["id"])] = name

    def scrape_extras(self, bill: Bill, row: dict):
        bill.extras["bill_draft_number"] = row["draft"]["draftNumber"]

        # MT-specific data point of legislation requester (by_request_of)
        requester_type = row["draft"]["requesterType"]
        requester_id = row["draft"]["requesterId"]
        if requester_type == "LEGISLATOR":
            for legislator in self.legislators:
                if requester_id == legislator["id"]:
                    bill.extras["by_request_of"] = (
                        f"{legislator['first_name']} {legislator['last_name']}"
                    )
        elif requester_type == "AGENCY":
            for agency in self.requesting_agencies:
                if requester_id == agency["id"]:
                    bill.extras["by_request_of"] = agency["name"]
        elif requester_type == "NON_STANDING_COMMITTEE":
            for committee in self.non_standing_committees:
                if requester_id == committee["id"]:
                    bill.extras["by_request_of"] = committee["name"]

        # legal citation
        # TODO verify this still works with new API, currently no data populates this field
        if row["sessionLawChapterNumber"]:
            cite = f"{self.session_year} Chapter {row['sessionLawChapterNumber']}, {bill.identifier}"
            bill.add_citation("Montanta Chapter Laws", cite, "chapter")

    def scrape_subjects(self, bill: Bill, row: dict):
        for subject in row["draft"]["subjects"]:
            bill.add_subject(subject["subjectCode"]["description"])

    def scrape_archive_list_page(self, session, page_num: int):
        self.info(f"Scraping page {str(page_num)}")
        params = {
            "limit": str(self.results_per_page),
            "offset": str(page_num),
        }

        json_data = {
            "sessionId": self.mt_session_id,
            # "sortBy": "billNumber", # it appears that giving no sort defaults to revcron
        }

        page = self.post(
            "https://api.legmt.gov/archive/v1/bills/search",
            params=params,
            json=json_data,
        ).json()

        for row in page["bills"]["content"]:
            is_draft = False
            if row["billNumber"]:
                bill_id = f"{row['billType']} {row['billNumber']}"
            else:
                bill_id = row["id"]["billDraftNumber"]
                is_draft = True

            chamber = self.bill_chambers[bill_id[0]]
            title = row["shortTitle"]
            bill = Bill(
                bill_id,
                legislative_session=session,
                chamber=chamber,
                title=title,
                classification=self.bill_types[bill_id[1]],
            )
            bill.add_source(
                f"https://bills.legmt.gov/#/bill/{self.mt_session_id}/{row['id']['billDraftNumber']}"
            )

            yield from self.scrape_archive_actions(bill, row)
            self.scrape_archive_extras(bill, row)
            self.scrape_archive_subjects(bill, row)

            if not is_draft:
                self.scrape_versions(bill, row["billType"], row["billNumber"])

            if row["hasFiscalNote"]:
                self.scrape_fiscal_note(bill, row["billType"], row["billNumber"])

            if row["coSponsor"]:
                print(row["coSponsor"])
                raise Exception("COSPONSOR HERE WRITE THE CODE BASED ON JSON VALUE")

            for sponsor in row["primarySponsorBillRoles"]:
                sponsor_name = f"{sponsor['lawEntity']['firstName']} {sponsor['lawEntity']['lastName']}"
                bill.add_sponsorship(
                    sponsor_name,
                    classification="primary",
                    entity_type="person",
                    primary=True,
                )

            yield bill

        if page["bills"]["totalPages"] > page_num:
            yield from self.scrape_archive_list_page(session, page_num + 1)

    def scrape_archive_actions(self, bill: Bill, row: dict):
        for action in row["billActions"]:
            name = action["actionType"]["description"]
            when = dateutil.parser.parse(action["date"])
            when = self.tz.localize(when)
            if "(H)" in name:
                chamber = "lower"
            elif "(S)" in name:
                chamber = "upper"
            else:
                chamber = "legislature"

            bill.add_action(
                name,
                date=when,
                chamber=chamber,
                classification=self.classify_action(bill, name, chamber),
            )

            if action["yesVotes"] or action["noVotes"]:
                passed = int(action["yesVotes"]) > int(action["noVotes"])
                vote = VoteEvent(
                    start_date=when,
                    motion_text=name,
                    bill_action=name,
                    result="pass" if passed else "fail",
                    chamber=chamber,
                    bill=bill,
                    classification=[],
                )

                vote.set_count("yes", int(action["yesVotes"]))
                vote.set_count("no", int(action["noVotes"]))
                vote.add_source(bill.sources[0]["url"])
                yield vote

    def scrape_archive_extras(self, bill: Bill, row: dict):
        bill.extras["bill_draft_number"] = row["id"]["billDraftNumber"]

        # this is a for loop but there's only ever one entity
        for requester in row["requestOf"]:
            if requester["lawEntity"]:
                bill.extras["by_request_of"] = requester["lawEntity"]["lastName"]
            elif requester["legislator"]:
                bill.extras["by_request_of"] = (
                    f"{requester['legislator']['firstName']} {requester['legislator']['lastName']}"
                )

        if row["sessionLawChapterNumber"]:
            cite = f"{self.session_year} Chapter {row['sessionLawChapterNumber']}, {bill.identifier}"
            bill.add_citation("Montanta Chapter Laws", cite, "chapter")

    def scrape_fiscal_note(self, bill: Bill, bill_type: str, bill_number: str):
        url = f"https://api.legmt.gov/docs/v1/documents/getBillFiscalNotes?legislatureOrdinal={self.session_ord}&sessionOrdinal={self.mt_session_id}&billType={bill_type}&billNumber={bill_number}"
        try:
            page = self.get(url).json()
        except scrapelib.HTTPError:
            # no data = 404 instead of empty json
            return

        for doc_row in page:
            doc_url = f"https://api.legmt.gov/docs/v1/documents/getContent?documentId={str(doc_row['id'])}"
            bill.add_document_link(
                f"Fiscal Note: {doc_row['fileName']}",
                doc_url,
                media_type="application/pdf",
                on_duplicate="ignore",
            )

    def scrape_archive_subjects(self, bill: Bill, row: dict):
        for subject in row["subjects"]:
            bill.add_subject(subject["subject"]["description"])

    def scrape_versions(self, bill: Bill, bill_type: str, bill_number: str):
        for endpoint in ["Versions", "Amendments", "Other"]:
            url = f"https://api.legmt.gov/docs/v1/documents/getBill{endpoint}?legislatureOrdinal={self.session_ord}&sessionOrdinal={self.mt_session_id}&billType={bill_type}&billNumber={bill_number}"
            try:
                page = self.get(url).json()
            except scrapelib.HTTPError:
                # no data = 404 instead of empty json
                continue

            # TODO: this url returns binary data without the correct content type header,
            # we could POST to https://api.legmt.gov/docs/v1/documents/shortPdfUrl?documentId=2710 and get back a better
            # GET url, but is that worth 5x the requests?
            for doc_row in page:
                classification = ""
                if endpoint == "Amendments" and self.amendment_only_re.search(
                    doc_row["fileName"]
                ):
                    classification = "amendment"
                doc_url = f"https://api.legmt.gov/docs/v1/documents/getContent?documentId={str(doc_row['id'])}"
                bill.add_version_link(
                    doc_row["fileName"],
                    doc_url,
                    classification=classification,
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )

    def scrape_lc_versions(self, bill: Bill, lc_number: str):
        lc_docs_url = f"https://api.legmt.gov/docs/v1/documents/getBillLcs?legislatureOrdinal={self.session_ord}&sessionOrdinal={self.mt_session_id}&lcnumber={lc_number}"
        try:
            response = self.get(lc_docs_url).json()
        except scrapelib.HTTPError:
            # no data = 404 instead of empty json
            return

        # TODO: this url returns binary data without the correct content type header,
        # we could POST to https://api.legmt.gov/docs/v1/documents/shortPdfUrl?documentId=2710 and get back a better
        # GET url, but is that worth 5x the requests?
        for doc_row in response:
            doc_url = f"https://api.legmt.gov/docs/v1/documents/getContent?documentId={str(doc_row['id'])}"
            bill.add_version_link(
                doc_row["fileName"],
                doc_url,
                media_type="application/pdf",
                on_duplicate="ignore",
            )

    def scrape_votes(self, bill: Bill, bill_id: str):
        yield from self.scrape_votes_page(
            f"https://api.legmt.gov/bills/v1/votes/findByBillId?billId={bill_id}",
            bill,
            bill_id,
        )

    def scrape_committee_votes(self, bill: Bill, bill_id: str):
        yield from self.scrape_votes_page(
            f"https://api.legmt.gov/committees/v1/executiveActions/findByBillId?billId={bill_id}",
            bill,
            bill_id,
        )

    # this scrapes both regular and committee votes, which have slightly different json
    def scrape_votes_page(self, vote_url: str, bill: Bill, bill_id: str):
        try:
            page = self.get(vote_url).json()
        except scrapelib.HTTPError:
            # no data = 404 instead of empty json
            return

        for row in page:
            # at least one example where this value is "null" in source
            # https://api.legmt.gov/bills/v1/votes/findByBillId?billId=2308
            motion = row["motion"] if row["motion"] else "Unknown"

            # the API sometimes repeats a legislator's vote under a new record id
            # (e.g. executiveActions billId=724, id 4221 lists all 21 members twice)
            # so keep only the first vote per legislator
            seen = set()
            legislator_votes = []
            for v in row["legislatorVotes"]:
                leg_id = (
                    v["legislatorId"]
                    if "legislatorId" in v
                    else v["membership"]["legislatorId"]
                )
                if leg_id not in seen:
                    seen.add(leg_id)
                    legislator_votes.append(v)
            row["legislatorVotes"] = legislator_votes

            counts = {
                "YES": 0,
                "NO": 0,
                "ABSENT": 0,
                "EXCUSED": 0,
                "ABSTAIN": 0,
            }
            for v in row["legislatorVotes"]:
                vote_type_key = "voteType" if "voteType" in v else "committeeVote"
                # validation doesn't allow hybrid votes eg YES_EXCUSED, YES_BY_PROXY
                # so translate these to YES and NO
                if v[vote_type_key] in ("YES_EXCUSED", "YES_BY_PROXY", "YES_VOTE"):
                    counts["YES"] += 1
                elif v[vote_type_key] in ("NO_EXCUSED", "NO_BY_PROXY", "NO_VOTE"):
                    counts["NO"] += 1
                elif v[vote_type_key] in ("ABSTAIN", "ABSTAINED"):
                    counts["ABSTAIN"] += 1
                else:
                    if v[vote_type_key] not in counts:
                        self.warning(
                            f"Unknown vote type {v[vote_type_key]} found at {vote_url}"
                        )
                    else:
                        counts[v[vote_type_key]] += 1

            passed = counts["YES"] > counts["NO"]

            # regular vs committee votes
            if "billStatus" in row and row["billStatus"] and "id" in row["billStatus"]:
                if str(row["billStatus"]["id"]) in self.actions_by_id:
                    bill_action = self.actions_by_id[str(row["billStatus"]["id"])]
                else:
                    # somehow earlier part of scrape didn't find this action
                    # see if we can find the action in the Vote's copy of the bill data
                    action_names = [
                        status["billStatusCode"]["name"]
                        for status in row["bill"]["draft"]["billStatuses"]
                        if status["id"] == row["billStatus"]["id"]
                    ]
                    if len(action_names) > 0:
                        bill_action = action_names[0]
                    else:
                        self.warning(
                            f"Unable to find Vote's bill action matching {str(row['billStatus']['id'])} on {vote_url}"
                        )
                        bill_action = None

                if (
                    "billStatusCode" in row["billStatus"]
                    and "chamber" in row["billStatus"]["billStatusCode"]
                ):
                    chamber = (
                        "lower"
                        if row["billStatus"]["billStatusCode"]["chamber"] == "HOUSE"
                        else "upper"
                    )
                elif "systemId" in row and "chamber" in row["systemId"]:
                    chamber = (
                        "lower" if row["systemId"]["chamber"] == "HOUSE" else "upper"
                    )
                else:
                    chamber = None
                when = dateutil.parser.parse(row["dateTime"])
            elif "standingCommitteeMeeting" in row:
                if not row["billStatusId"] or not row["legislatorVotes"]:
                    # voice vote, skip it there's no data
                    self.info(f"Skipping voice vote {row['id']}")
                    continue

                chamber = (
                    "lower"
                    if row["standingCommitteeMeeting"]["standingCommittee"]["chamber"]
                    == "HOUSE"
                    else "upper"
                )
                if str(row["billStatusId"]) in self.actions_by_id:
                    bill_action = self.actions_by_id[str(row["billStatusId"])]
                else:
                    self.warning(
                        f"Unable to find bill action {str(row['billStatusId'])}"
                    )
                    bill_action = None
                when = dateutil.parser.parse(row["voteTime"])
            elif "billStatus" in row and row["billStatus"] is None:
                # Possibly when voting on a crossover bill?
                # see the third entry on https://api.legmt.gov/bills/v1/votes/findByBillId?billId=559
                bill_action = None
                when = dateutil.parser.parse(row["dateTime"])
                chamber = "lower" if row["systemId"]["chamber"] == "HOUSE" else "upper"
            else:
                self.warning(
                    f"Found MT vote with neither an action nor a meeting. {vote_url}"
                )
                continue

            when = self.tz.localize(when)
            vote_id = f"{bill.legislative_session}-{bill.identifier}-{str(row['id'])}"

            vote = VoteEvent(
                identifier=vote_id,
                start_date=when,
                motion_text=motion,
                bill_action=bill_action,
                result="pass" if passed else "fail",
                chamber=chamber,
                bill=bill,
                classification=[],
            )

            for count_key in counts.keys():
                vote.set_count(count_key.lower(), counts[count_key])
            # the Vote History app matches voteId against floor vote and
            # executive action (committee vote) ids alike
            vote.add_source(
                f"https://votes.legmt.gov/#/vote-history/{bill_id}"
                f"?voteId={row['id']}&autoScroll=false"
            )

            for v in row["legislatorVotes"]:
                leg_id = (
                    v["legislatorId"]
                    if "legislatorId" in v
                    else v["membership"]["legislatorId"]
                )
                voter = self.legislators_by_id[str(leg_id)]
                vote_type_key = "voteType" if "voteType" in v else "committeeVote"

                if "YES" in v[vote_type_key]:
                    vote.yes(voter)
                elif "NO" in v[vote_type_key]:
                    vote.no(voter)
                elif v[vote_type_key] == "ABSENT":
                    vote.vote("absent", voter)
                elif v[vote_type_key] == "EXCUSED":
                    vote.vote("excused", voter)
                elif v[vote_type_key] == "ABSTAINED":
                    vote.vote("abstain", voter)
                else:
                    self.warning(
                        f"Could not match vote {vote_id} option for legislator vote: {v}"
                    )
                    vote.vote("other", voter)

            yield vote
