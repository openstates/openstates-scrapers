import os
import re
import pytz
import datetime as dt
from collections import Counter, defaultdict
from requests.exceptions import RequestException
from scrapelib import HTTPError
import lxml.html
import lxml.etree
from openstates.scrape import Scraper, Bill, VoteEvent
from openstates.utils import convert_pdf

from utils import LXMLMixin

from .utils import (
    ROLL_OPTIONS,
    house_get_actor_from_action,
    parse_journal_rolls,
    senate_get_actor_from_action,
    split_journal_pages,
)
from functools import lru_cache

bill_types = {
    "HB ": "bill",
    "HR ": "resolution",
    "HJR": "joint resolution",
    "HCR": "concurrent resolution",
    "SB ": "bill",
    "SR ": "resolution",
    "SJR": "joint resolution",
    "SCR": "concurrent resolution",
    "SRM": "resolution",
}

TIMEZONE = pytz.timezone("America/Chicago")

FLOOR_ACTION_RE = re.compile(
    r"offered|adopted|amend|perfect|third read|conference", re.IGNORECASE
)


class UnrecognizedSessionType(BaseException):
    def __init__(self, session):
        super().__init__(f"Session {session} has the unrecognized session types.")


class MOBillScraper(Scraper, LXMLMixin):
    _house_base_url = "https://www.house.mo.gov"
    # List of URLS that aren't working when we try to visit them (but
    # probably should work):
    _bad_urls = []
    _subjects = defaultdict(list)
    _session_id = ""

    @lru_cache(maxsize=512)
    def normalize_sponsor_name(self, name: str) -> str:
        # Strip whitespace and newlines
        name = name.strip()
        # Strip district number e.g. '(16)'
        name = re.sub(r"\s*\(\d+\)", "", name)
        # Convert 'Last, First' -> 'First Last'
        if "," in name:
            parts = name.split(",", 1)
            name = f"{parts[1].strip()} {parts[0].strip()}"
        return name.strip()

    def custom_header_func(self, url):
        return {"user-agent": "openstates.org"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._header_func = self.custom_header_func

    def _get_action(self, actor, action):
        # Alright. This covers both chambers and everything else.
        flags = [
            ("Introduced", "introduction"),
            ("Offered", "introduction"),
            ("First Read", "reading-1"),
            ("Read Second Time", "reading-2"),
            ("Second Read", "reading-2"),
            # make sure passage is checked before reading-3
            ("Third Read and Passed", "passage"),
            ("Reported Do Pass", "committee-passage"),
            ("Voted Do Pass", "committee-passage"),
            ("Third Read", "reading-3"),
            ("Referred", "referral-committee"),
            ("Withdrawn", "withdrawal"),
            ("S adopted", "passage"),
            ("Truly Agreed To and Finally Passed", "passage"),
            ("Signed by Governor", "executive-signature"),
            ("Approved by Governor", "executive-signature"),
            ("Vetoed by Governor", "executive-veto"),
            ("Vetoed in Part by Governor", "executive-veto-line-item"),
            ("Legislature voted to override Governor's veto", "veto-override-passage"),
        ]
        categories = []
        for flag, acat in flags:
            if flag in action:
                categories.append(acat)

        return categories or None

    def _get_session_code(self, session):
        if len(session) == 4:
            return f"{session[2:4]}1"
        elif "S1" in session:
            return f"{session[2:4]}3"
        elif "S2" in session:
            return f"{session[2:4]}4"
        else:
            raise UnrecognizedSessionType(session)

    def _get_votes(self, date, actor, action, bill, url):
        vre = r"(?P<leader>.*)(AYES|YEAS):\s+(?P<yeas>\d+)\s+(NOES|NAYS):\s+(?P<nays>\d+).*"
        if "YEAS" in action.upper() or "AYES" in action.upper():
            match = re.match(vre, action)
            if match:
                v = match.groupdict()
                yes, no = int(v["yeas"]), int(v["nays"])
                vote = VoteEvent(
                    chamber=actor,
                    motion_text=v["leader"],
                    result="pass" if yes > no else "fail",
                    classification="passage",
                    start_date=TIMEZONE.localize(date),
                    bill=bill,
                )
                vote.add_source(url)
                yield vote

    def _parse_cosponsors_from_bill(self, bill, url):
        bill_page = self.get(url).text
        bill_page = lxml.html.fromstring(bill_page)
        table = bill_page.xpath('//table[@id="CoSponsorTable"]')
        assert len(table) == 1
        for row in table[0].xpath("./tr"):
            name = row[0].text_content()
            if re.search(r"no co-sponsors", name, re.IGNORECASE):
                continue
            bill.add_sponsorship(
                row[0].text_content(),
                entity_type="person",
                classification="cosponsor",
                primary=False,
            )

    def session_type(self, session):
        # R or S1
        if len(session) == 4:
            return "R"
        elif "S1" in session:
            return "E1"
        elif "S2" in session:
            return "E2"
        else:
            self.error("Unrecognized Session Type")

    def _scrape_senate_subjects(self, session: str):
        self.info("Collecting subject tags from upper chamber")

        subject_list_url = f"https://www.senate.mo.gov/BillTracking/bills/keywords?year={session[:4]}&session={self.session_type(session)}"
        page = self.lxmlize(subject_list_url)

        for row in page.xpath(
            "//div[contains(@class,'card') and contains(@class,'collapsed')]"
        ):
            subject = (
                row.cssselect("div.card__header span.heading--label")[0]
                .text_content()
                .strip()
            )

            for bill_id in row.xpath(".//a[contains(@href, 'BillInformation')]"):
                bill_id = bill_id.text_content().strip()
                self._subjects[bill_id].append(subject)

    def _parse_senate_billpage(
        self, bill_url, bill_identifier, bill_sponsor_link, year
    ):
        try:
            bill_page = self.get(bill_url).content
        except HTTPError:
            self.error(f"500 Error, unable to fetch {bill_url}")
            return

        bill_page = lxml.html.fromstring(bill_page)

        bill_id_and_meta_string = bill_page.xpath(
            '//div[contains(@class, "detail-grid__item") and contains(string(.), "Title")]/div[1]'
        )[0].text_content()
        bill_title = bill_page.xpath(
            '//div[contains(@class,"main-header-description")]'
        )[0].text_content()

        bill_desc = ""
        summary_nodes = bill_page.xpath(
            '//div[contains(@class,"card")][.//div[@aria-controls="billSummaryBody"]]//div[contains(@class,"text-content--preformatted")]'
        )

        if summary_nodes:
            bill_desc = summary_nodes[0].text_content().strip()
        else:
            # fallback: "No summary available" case
            # example: SR 979 https://www.senate.mo.gov/BillTracking/Bills/BillInformation?year=2026&billid=15371923&handler=Amendments%27
            fallback = bill_page.xpath(
                '//div[contains(@class,"card")][.//div[@aria-controls="billSummaryBody"]]//div[contains(@class,"card__body")]//p/text()'
            )
            bill_desc = fallback[0].strip() if fallback else None

        bill_lr = bill_page.xpath(
            '//div[contains(@class, "detail-grid__item") and contains(string(.), "LR Number")]/div[1]'
        )[0].text_content()

        bill_type = bill_types.get(bill_identifier[:3], "bill")
        subs = self._subjects.get(bill_identifier, [])
        bid = bill_id_and_meta_string.replace(" ", "")

        if bid == "XXXXXX":
            self.warning(f"Skipping Junk Bill {bid}")
            return

        bill = Bill(
            bill_identifier,
            title=bill_title,
            chamber="upper",
            legislative_session=self._session_id,
            classification=bill_type,
        )
        bill.subject = subs

        if bill_desc:
            bill.add_abstract(bill_desc, note="abstract")
        bill.add_source(bill_url)

        if bill_title:
            bill.add_title(bill_title)

        bill_sponsor = bill_page.xpath(
            '//div[contains(@class, "detail-grid__item") and contains(string(.), "Sponsor")]/div[1]'
        )[0].text_content()

        bill_sponsor = self.normalize_sponsor_name(bill_sponsor)
        if "Senators" in bill_sponsor_link:
            chamber = "upper"
        else:
            chamber = None

        bill.add_sponsorship(
            bill_sponsor,
            entity_type="person",
            classification="primary",
            primary=True,
            chamber=chamber,
        )

        if bill_lr:
            bill.extras["MO_BILL_LR"] = bill_lr

        # MO Senate website lists Senate sponsors, so we assume chamber is upper
        chamber = "upper"
        co_spons = '//div[contains(@class, "detail-grid__item") and contains(string(.), "Co-Sponsors")]/div/span'
        co_sponsors_elements = bill_page.xpath(co_spons)
        if co_sponsors_elements:
            for element in co_sponsors_elements:
                name = element.text_content()
                name = self.normalize_sponsor_name(name)
                bill.add_sponsorship(
                    name,
                    entity_type="person",
                    classification="cosponsor",
                    primary=False,
                    chamber=chamber,
                )

        # get the actions
        actions_url = f"{bill_url}&handler=Actions"
        self._parse_senate_actions(bill, actions_url)

        versions_url = f"{bill_url}&handler=BillText"
        self._parse_senate_bill_versions(bill, versions_url)

        # amendments are only offered on the floor, which most bills never reach
        if not bill.actions or any(
            FLOOR_ACTION_RE.search(action["description"]) for action in bill.actions
        ):
            amdts_url = f"{bill_url}&handler=Amendments"
            self._parse_senate_amends(bill, amdts_url)

        yield bill

    def _parse_senate_bill_versions(self, bill: Bill, url: str):
        try:
            page = self.get(url).content
        except HTTPError:
            self.error(f"500 Error, unable to fetch {url}")
            return
        page = lxml.html.fromstring(page)

        for link in page.cssselect("div.link-card-stack a"):
            link_url = link.xpath("@href")[0]
            link_text = link.text_content().strip()
            if link_url.endswith("pdf"):
                mimetype = "application/pdf"
            else:
                mimetype = None
            bill.add_version_link(
                link_text,
                link_url,
                media_type=mimetype,
                on_duplicate="ignore",
            )

    def _parse_senate_actions(self, bill: Bill, url: str):
        try:
            page = self.get(url).content
        except HTTPError:
            self.error(f"500 Error, unable to fetch {url}")
            return
        page = lxml.html.fromstring(page)
        for row in page.cssselect("table tbody tr"):
            tds = row.cssselect("td")
            date = tds[0].text_content().strip()
            date = dt.datetime.strptime(date, "%m/%d/%Y")
            action = tds[1].text_content().strip()
            actor = senate_get_actor_from_action(action)
            type_class = self._get_action(actor, action)
            bill.add_action(
                action,
                TIMEZONE.localize(date),
                chamber=actor,
                classification=type_class,
            )

    def _parse_senate_amends(self, bill: Bill, url: str):
        try:
            page = self.get(url)
        except HTTPError:
            self.error(f"500 Error, unable to fetch {url}")
            return
        if "No amendments available for this bill" in page.text:
            return

        page = lxml.html.fromstring(page.content)
        for link in page.cssselect("div.link-card-stack a"):
            link_url = link.xpath("@href")[0]
            link_text = " ".join(link.text_content().split())

            if "adopted" in link_text.lower():
                bill.add_version_link(
                    link_text,
                    link_url,
                    # "SA 1 to SS for SCS S offered" is an amendment; "SS ..." substitutes are full text
                    classification=(
                        "amendment" if re.search(r"\bSA \d", link_text) else ""
                    ),
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )
            else:
                bill.add_document_link(
                    link_text,
                    link_url,
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )

    def _scrape_upper_chamber(self, session):
        self.info("Scraping bills from upper chamber.")

        index_url = f"https://www.senate.mo.gov/BillTracking/Bills/BillList?year={session[:4]}&session={self.session_type(session)}"

        index_page = self.get(index_url).text
        index_page = lxml.html.fromstring(index_page)

        for card_header in index_page.cssselect("div.bill-card-header"):
            bill_sponsor_link = None
            bill_identifier_element = card_header.cssselect("div.bill-number a")
            if not bill_identifier_element:
                self.warning("Missing bill identifier element. Skipping.")
                continue

            link_el = bill_identifier_element[0]
            bill_identifier = link_el.text_content().strip()
            bill_identifier_link = link_el.get("href")  # None-safe, no IndexError

            # Extract sponsor handler link if present
            sponsor_elements = card_header.cssselect("div.bill-sponsor-handler div a")
            if sponsor_elements:
                bill_sponsor_link = sponsor_elements[0].get("href")

            if bill_identifier_link is None:
                self.warning(
                    f"Missing bill identifier link for bill {bill_identifier}. Skipping."
                )
                continue

            yield from self._parse_senate_billpage(
                bill_identifier_link, bill_identifier, bill_sponsor_link, session
            )

    def _scrape_lower_chamber(self, session):
        self.info("Scraping bills from lower chamber.")
        session_id = self._get_session_code(session)

        bill_list_content = self.get(
            f"https://documents.house.mo.gov/xml/{session_id}-BillList.xml"
        )
        bl_response = lxml.etree.fromstring(bill_list_content.content)

        for bill in bl_response.xpath("//BillXML"):
            bill_url = bill.xpath("./BillXMLLink/text()")[0]
            bill_type = bill.xpath("./BillType/text()")[0]
            bill_num = bill.xpath("./BillNumber/text()")[0]
            bill_year = bill.xpath("./SessionYear/text()")[0]
            bill_code = bill.xpath("./SessionCode/text()")[0]
            bill_id = f"{bill_type} {bill_num}"

            bill_content = self.get(bill_url)
            try:
                ib_response = lxml.etree.fromstring(bill_content.content)
            except lxml.etree.XMLSyntaxError:
                self.logger.error(
                    f"Error parsing XML for bill {bill_num} at {bill_url}"
                )
                continue

            yield from self.parse_house_bill(
                ib_response, bill_id, bill_year, bill_code, session
            )

    def parse_house_bill(self, response, bill_id, bill_year, bill_code, session):
        official_title = response.xpath("//BillInformation/CurrentBillString/text()")[0]
        try:
            bill_desc = response.xpath("//BillInformation/Title/LongTitle/text()")[0]
        except IndexError:
            bill_desc = "No title provided by the state website"
        bill_type = "bill"
        triplet = bill_id[:3]
        if triplet in bill_types:
            bill_type = bill_types[triplet]
            bill_number = int(bill_id[3:].strip())
        else:
            bill_number = int(bill_id[3:])
        bid = bill_id.replace(" ", "")

        if bill_desc == "":
            if bill_number <= 20:
                # blank bill titles early in session are approp. bills
                bill_desc = "Appropriations Bill"
            else:
                self.logger.error(
                    "Blank title. Skipping. {} / {} / {}".format(
                        bill_id, bill_desc, official_title
                    )
                )
                return

        bill = Bill(
            identifier=bill_id,
            title=bill_desc,
            chamber="lower",
            legislative_session=session,
            classification=bill_type,
        )

        bill.add_title(official_title, note="official")
        bill_url = f"https://www.house.mo.gov/BillContent.aspx?bill={bid}&year={bill_year}&code={bill_code}&style=new"
        bill.add_source(bill_url)

        # add sponsors
        self.parse_house_sponsors(response, bill_id, bill)
        # add actions
        votes = self.parse_house_actions(response, bill)
        # yield if there are votes in the actions
        for vote in votes:
            yield vote
        # add bill versions
        self.parse_house_bill_versions(response, bill)
        # add bill subjects
        self.parse_house_bill_subjects(response, bill)

        yield bill

    def parse_house_sponsors(self, response, bill_id, bill):
        bill_sponsors = response.xpath("//BillInformation/Sponsor")
        for sponsor in bill_sponsors:
            sponsor_type = sponsor.xpath("./SponsorType/text()")[0]
            if sponsor_type == "Co-Sponsor":
                classification = "cosponsor"
                primary = False
            elif sponsor_type == "Sponsor":
                classification = "primary"
                primary = True
            elif sponsor_type == "HouseConferee" or sponsor_type == "SenateConferee":
                # these appear not to be actual sponsors of the bill but rather people who will
                # negotiate differing versions of the bill in a cross-chamber conference
                continue
            elif sponsor_type == "Handler":
                # slightly distinct from sponsor: The member who manages a bill on the floor of the House or Senate.
                # https://house.mo.gov/billtracking/info/glossary.htm
                # we decided to consider this a "cosponsor" relationship
                classification = "cosponsor"
                primary = False
            else:
                # didn't recognize sponsorship type, so we can't make this a sponsor
                # as classification is required (cannot be empty string)
                continue

            bill_sponsor = sponsor.xpath("./FullName/text()")[0]
            if bill_sponsor == "" and "HEC" in bill_id:
                bill.add_sponsorship(
                    "Petition", entity_type="", classification="primary", primary=True
                )
            else:
                bill.add_sponsorship(
                    bill_sponsor,
                    entity_type="person",
                    classification=classification,
                    primary=primary,
                )

    # Get the house bill actions and return the possible votes
    def parse_house_actions(self, response, bill):
        # add actions
        bill_actions = response.xpath("//BillInformation/Action")
        votes = []
        used_rolls = []

        for action in bill_actions:
            action_url = (
                action.xpath("./Link/text()")[0]
                .replace(".aspx", "actions.aspx")
                .strip()
            )
            # the correct action description in the website is the combination of
            # Description, Comments, and RollCall
            # = Description - Comments - RollCall
            action_title = action.xpath("./Description/text()")[0]
            # if there is comments
            if action.xpath("./Comments"):
                action_comment = action.xpath("./Comments/text()")[0]
                action_title = f"{action_title} - {action_comment}"
            action_date = dt.datetime.strptime(
                action.xpath("./PubDate/text()")[0], "%Y-%m-%d"
            )
            actor = house_get_actor_from_action(action_title)
            type_class = self._get_action(actor, action_title)

            # if there is rollcall
            if action.xpath("./RollCall"):
                try:
                    rc_yes = action.xpath("./RollCall/TotalYes/text()")[0]
                except IndexError:
                    rc_yes = ""
                try:
                    rc_no = action.xpath("./RollCall/TotalNo/text()")[0]
                except IndexError:
                    rc_no = ""
                try:
                    rc_present = action.xpath("./RollCall/TotalPresent/text()")[0]
                except IndexError:
                    rc_present = ""
                action_title = f"{action_title} - AYES: {rc_yes} NOES: {rc_no} PRESENT: {rc_present}"

                # the action text doesn't always say which chamber voted,
                # e.g. "Truly Agreed To and Finally Passed" on a Senate roll call
                if action.xpath("./SenateJournalStartPage"):
                    vote_chamber = "upper"
                elif action.xpath("./HouseJournalStartPage"):
                    vote_chamber = "lower"
                else:
                    vote_chamber = actor
                if "committee-passage" in (type_class or []):
                    vote_class = "committee-passage"
                elif re.search("Reconsider|Emergency Clause|Do Not Pass", action_title):
                    vote_class = []
                else:
                    vote_class = "passage"
                # Passing takes 82 votes (an emergency clause 109), so a
                # defeated one can still have more ayes than noes
                passed = (
                    int(rc_yes or 0) > int(rc_no or 0)
                    and "Defeated" not in action_title
                )
                vote = VoteEvent(
                    chamber=vote_chamber,
                    motion_text=action_title,
                    result="pass" if passed else "fail",
                    classification=vote_class,
                    start_date=TIMEZONE.localize(action_date),
                    bill=bill,
                )
                vote.set_count("yes", int(rc_yes or 0))
                vote.set_count("no", int(rc_no or 0))
                vote.set_count("other", int(rc_present or 0))
                self._add_journal_roll(vote, action, bill, used_rolls)

                vote.add_source(action_url)
                votes.append(vote)

            bill.add_action(
                action_title,
                TIMEZONE.localize(action_date),
                chamber=actor,
                classification=type_class,
            )

            # get journals (uncomments if this script needs)
            # journal_link = action.xpath('./JournalLink/text()').get()
            # if journal_link:
            #     house_journal_start = action.xpath(
            #         './HouseJournalStartPage/text()').get()
            #     senate_journal_start = action.xpath(
            #         './SenateJournalStartPage/text()').get()
            #     house_journal_end = action.xpath(
            #         './HouseJournalEndPage/text()').get()
            #     senate_journal_end = action.xpath(
            #         './SenateJournalEndPage/text()').get()
            #     version = ' - '.join(list(filter(None, [house_journal_start, house_journal_end]))) or ' - '.join(
            #         list(filter(None, [senate_journal_start, senate_journal_end])))
            #     if version:
            #         version = 'S' if senate_journal_start else 'H' + version
            #     else:
            #         version = "Missing description"
            #     if 'pdf' in journal_link:
            #         mimetype = "application/pdf"
            #     else:
            #         mimetype = "text/html"
            #     bill.add_version_link(
            #         version,
            #         journal_link,
            #         media_type=mimetype,
            #         on_duplicate="ignore",
            #     )
        votes.extend(
            self.parse_house_text_roll_calls(response, bill, votes, used_rolls)
        )
        return votes

    def parse_house_text_roll_calls(self, response, bill, votes, used_rolls):
        """Floor roll calls listed under a bill version but on no action.

        The version's roll calls (with their PDF) usually repeat an action's
        totals, but some are on no action: previous questions, motions to
        recommit, and every roll call of measures like 2026 HC 1 and HR 1.
        """
        on_actions = Counter()
        for v in votes:
            counts = {c["option"]: c["value"] for c in v.counts}
            on_actions[(counts["yes"], counts["no"], counts["other"])] += 1
        # a roll call can be listed under several versions
        rolls = {
            rc.findtext("RollCallPDF"): tuple(
                int(rc.findtext(tag) or 0)
                for tag in ("TotalYes", "TotalNo", "TotalPresent")
            )
            for rc in response.xpath("//BillInformation/BillText/RollCalls/RollCall")
            if rc.findtext("RollCallPDF")
        }
        extra = Counter(rolls.values()) - on_actions
        # Of rolls with equal totals, the actions have the ones on their own
        # session day (jrn054.pdf, 054.005.pdf), and that day's later ones: a
        # previous question comes right before the vote it leads to.
        action_days = {
            (a.findtext("JournalLink", "").rsplit("/", 1)[-1][3:6],)
            + tuple(
                int(a.findtext(f"RollCall/{tag}") or 0)
                for tag in ("TotalYes", "TotalNo", "TotalPresent")
            )
            for a in response.xpath("//BillInformation/Action[RollCall]")
        }
        for url, totals in sorted(
            rolls.items(),
            key=lambda roll: (roll[0].rsplit("/", 1)[-1][:3], *roll[1]) in action_days,
        ):
            if not extra[totals]:
                continue
            extra[totals] -= 1
            header = self._roll_call_header(url)
            if not header:
                continue
            date, calendar, question = header
            motion = f"{calendar}: {question}" if question else calendar
            yes, no, present = totals
            vote = VoteEvent(
                chamber="lower",
                motion_text=f"{motion} - AYES: {yes} NOES: {no} PRESENT: {present}",
                result="pass" if yes > no else "fail",
                # a roll call on the calendar's own question is the measure's
                # passage (or adoption) on third reading; other motions (previous
                # question, recommit) have no valid vote classification
                classification=(
                    "passage" if "THIRD READ" in calendar and not question else []
                ),
                start_date=TIMEZONE.localize(date),
                bill=bill,
            )
            vote.set_count("yes", yes)
            vote.set_count("no", no)
            vote.set_count("other", present)
            # voter names come from that day's journal, which actions cite
            # (page ranges vary, so try each until one has this roll)
            for action in response.xpath(
                f"//BillInformation/Action[PubDate='{date:%Y-%m-%d}']"
                "[HouseJournalStartPage]"
            ):
                found = len(used_rolls)
                self._add_journal_roll(vote, action, bill, used_rolls)
                if len(used_rolls) > found:
                    break
                vote.sources = []  # the cited page doesn't have this roll
            vote.add_source(url)
            # equal previous questions share a motion, tally and day
            vote.dedupe_key = url
            yield vote

    def _roll_call_header(self, url):
        """(date, calendar, question) from a House roll call PDF's header, e.g.
        "HCs FOR THIRD READING ... Date : 1/22/2026", then the bill, sponsor,
        title and LR number lines, then the motion if it isn't the calendar's
        own question ("PREVIOUS QUESTION")."""
        try:
            filename, _ = self.urlretrieve(url)
        except RequestException:
            self.warning(f"Could not fetch roll call {url}")
            return None
        text = convert_pdf(filename, "text").decode("utf-8", "replace")
        os.remove(filename)
        match = re.search(
            r"Session Day\s*:\s*\d+\s+(?P<calendar>.+?)\s+Date\s*:\s*(?P<date>[\d/]+)",
            text,
        )
        if not match:
            self.warning(f"Could not read roll call header in {url}")
            return None
        date = dt.datetime.strptime(match.group("date"), "%m/%d/%Y")
        lines = [line.strip() for line in text[match.end() :].splitlines()]
        lines = [line for line in lines if line]
        # after "Roll Call : N  <bill>": sponsor, title (1+ lines), LR number
        lr = next(
            (
                i
                for i, line in enumerate(lines)
                if re.fullmatch(r"\d+[HS]\.\d+\w", line)
            ),
            None,
        )
        question = []
        for line in lines[lr + 1 :] if lr is not None else []:
            if re.match(r"[YN@P]\s+-\s", line):
                break
            question.append(line)
        return date, match.group("calendar"), " ".join(question)

    @lru_cache(maxsize=None)
    def _journal_rolls(self, url):
        try:
            filename, _ = self.urlretrieve(url)
        except HTTPError:
            self.warning(f"Could not fetch journal {url}")
            return [], None, None
        text = convert_pdf(filename, "text").decode("utf-8", "replace")
        os.remove(filename)
        pages = split_journal_pages(text)
        # the journal page printed on the PDF's first page, from the first numbered page
        first_page = next(
            (num - i for i, (num, _) in enumerate(pages) if num is not None), None
        )
        # House rolls list the Speaker as "Mr. Speaker"
        speaker = re.search(
            r"\bSpeaker ([A-Z][a-z]+) (?:in the Chair|resumed the Chair)", text
        )
        return (
            parse_journal_rolls(pages),
            speaker.group(1) if speaker else None,
            first_page,
        )

    @lru_cache(maxsize=None)
    def _senate_journals(self, year):
        url = f"https://www.senate.mo.gov/journallist/?SelectedYear={year}"
        # e.g. /26info/Journals/RDay6205061522-1559.pdf: day 62, May 6, pages 1522-1559.
        # R is the regular session, V the veto session, T1/T2 extraordinary sessions.
        # A few files are named "Rday" instead.
        return [
            (prefix, mmdd, int(start), int(end), f"https://www.senate.mo.gov{path}")
            for path, prefix, mmdd, start, end in set(
                re.findall(
                    r"(/\d\dinfo/Journals/([A-Z]\d?)[Dd]ay\d\d(\d{4})(\d+)-(\d+)\.pdf)",
                    self.get(url).text,
                )
            )
        ]

    def _senate_journal_url(self, page, date):
        session = self._session_id
        prefixes = ("R", "V") if len(session) == 4 else (f"T{session[-1]}",)
        candidates = [
            (mmdd, url)
            for prefix, mmdd, start, end, url in self._senate_journals(session[:4])
            if prefix in prefixes and start <= page <= end
        ]
        if not candidates:
            return None
        # veto session pages restart at 1, so take the journal closest to the action date
        day = int(date[5:7] + date[8:10])
        return min(candidates, key=lambda c: abs(int(c[0]) - day))[1]

    def _add_journal_roll(self, vote, action, bill, used_rolls):
        """Add voter names from the House or Senate journal roll call this action cites."""
        senate = action.xpath("./SenateJournalStartPage/text()")
        house = action.xpath("./HouseJournalStartPage/text()")
        date = action.xpath("./PubDate/text()")[0]
        if senate:
            start = int(senate[0])
            end = int((action.xpath("./SenateJournalEndPage/text()") or senate)[0])
            url = self._senate_journal_url(start, date)
        elif house:
            start = int(house[0])
            end = int((action.xpath("./HouseJournalEndPage/text()") or house)[0])
            url = (action.xpath("./JournalLink/text()") or [""])[0].split("#")[0]
        else:
            self._roll_stats["no journal page"] += 1
            return
        if not url or not url.endswith(".pdf"):
            self._roll_stats["no journal"] += 1
            return

        rolls, speaker, first_page = self._journal_rolls(url)
        # link the PDF page the action cites, e.g. journal page 2624 is PDF page 4
        # of a journal starting at page 2621
        if first_page is not None and start >= first_page:
            vote.add_source(f"{url}#page={start - first_page + 1}")
        else:
            vote.add_source(url)
        counts = {c["option"]: c["value"] for c in vote.counts}
        # combined bills are cited as e.g. "HCS HBs 1663, 1607 & 1973"
        prefix, number = bill.identifier.split()
        bill_re = re.compile(rf"\b{prefix}s?\s+(?:\d+\s*(?:,|&|and)\s*)*{number}\b")
        status = "no roll in journal"
        for roll in rolls:
            if (
                id(roll) in used_rolls
                or not start <= (roll["page"] or 0) <= end + 1
                or not bill_re.search(roll["context"])
            ):
                continue
            yes = roll["counts"].get("ayes", roll["counts"].get("yeas"))
            no = roll["counts"].get("noes", roll["counts"].get("nays"))
            if (yes, no, roll["counts"].get("present", 0)) != (
                counts["yes"],
                counts["no"],
                counts["other"],
            ):
                status = "counts differ from journal"
                continue
            used_rolls.append(id(roll))
            if not roll["complete"]:
                status = "journal names don't match its counts"
                break
            for key, count in roll["counts"].items():
                if ROLL_OPTIONS[key] in ("absent", "excused", "abstain"):
                    vote.set_count(ROLL_OPTIONS[key], count)
            for option, name in roll["votes"]:
                if name == "Mr. Speaker" and speaker:
                    name = speaker
                vote.vote(option, name)
            status = "full roll"
            break
        self._roll_stats[status] += 1
        if status != "full roll":
            self.info(
                f"{bill.identifier} {vote.motion_text}: {status} ({url} p. {start})"
            )

    # Get the house bill versions
    def parse_house_bill_versions(self, response, bill):
        # house bill text
        for row in response.xpath("//BillInformation/BillText"):
            # some rows are just broken links, not real versions
            if row.xpath("./BillTextLink/text()"):
                version = row.xpath("./DocumentName/text()")[0]
                if not version:
                    version = "Missing description"
                path = row.xpath("./BillTextLink/text()")[0]
                if ".pdf" in path:
                    mimetype = "application/pdf"
                else:
                    mimetype = "text/html"
                bill.add_version_link(
                    version, path, media_type=mimetype, on_duplicate="ignore"
                )

        # house bill summaries
        for row in response.xpath("//BillInformation/BillSummary"):
            try:
                document = row.xpath("./DocumentName/text()")[0]
            except IndexError:
                # occasionally the xml element is just empty, ignore
                continue
            if document:
                path = row.xpath("./SummaryTextLink/text()")[0]
                summary_name = "Bill Summary ({})".format(document)
                if ".pdf" in path:
                    mimetype = "application/pdf"
                else:
                    mimetype = "text/html"
                bill.add_document_link(
                    summary_name, path, media_type=mimetype, on_duplicate="ignore"
                )

        # house bill amendments
        for row in response.xpath("//BillInformation/Amendment"):
            try:
                version = row.xpath("./AmendmentDescription/text()")[0]
            except IndexError:
                version = None
            path = row.xpath("./AmendmentText/text()")[0].strip()
            path_name = path.split("/")[-1].replace(".pdf", "")
            summary_name = f"Amendment {version or path_name}"

            status_desc = row.xpath("./StatusDescription/text()")[0]
            if status_desc:
                summary_name = f"{summary_name} ({status_desc})"

            if ".pdf" in path:
                mimetype = "application/pdf"
            else:
                mimetype = "text/html"
            bill.add_version_link(
                summary_name,
                path,
                classification="amendment",
                media_type=mimetype,
                on_duplicate="ignore",
            )

        # house fiscal notes
        for row in response.xpath("//BillInformation/FiscalNote"):
            path = row.xpath("./FiscalNoteLink/text()")[0].strip()
            version = path.split("/")[-1].replace(".pdf", "")
            summary_name = f"Fiscal Note {version}"
            if ".pdf" in path:
                mimetype = "application/pdf"
            else:
                mimetype = ""
            bill.add_document_link(
                summary_name, path, media_type=mimetype, on_duplicate="ignore"
            )

        # house Witnesses
        for row in response.xpath("//BillInformation/Witness"):
            witness_elems = row.xpath("./WitnessFormsLink/text()")
            if not witness_elems or len(witness_elems) == 0:
                self.logger.warning(
                    f"Found missing Witness Form link for bill {bill.identifier}"
                )
                continue
            path = witness_elems[0].strip()
            summary_name = "Bill Summary (Witnesses)"
            if ".pdf" in path:
                mimetype = "application/pdf"
            else:
                mimetype = ""
            bill.add_document_link(
                summary_name, path, media_type=mimetype, on_duplicate="ignore"
            )

    def parse_house_bill_subjects(self, response, bill):
        for row in response.xpath("//BillInformation/SubjectIndex"):
            subject = row.xpath("./SubjectName/text()")[0]
            if not subject:
                subject = "Missing subject"
            bill.add_subject(subject)

    def scrape(self, chamber=None, session=None):
        # special sessions and other year manipulation messes up the session variable
        # but we need it for correct output
        self._session_id = session
        self._roll_stats = Counter()

        if chamber in ["upper", None]:
            self._scrape_senate_subjects(session)
            yield from self._scrape_upper_chamber(session)
        if chamber in ["lower", None]:
            yield from self._scrape_lower_chamber(session)

        self.info(f"Journal roll calls: {dict(self._roll_stats)}")

        if len(self._bad_urls) > 0:
            self.warning("WARNINGS:")
            for url in self._bad_urls:
                self.warning("{}".format(url))
