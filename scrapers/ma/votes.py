from spatula import (
    URL,
    HtmlListPage,
    PdfPage,
    HtmlPage,
    XPath,
)
from openstates.exceptions import EmptyScrape
from openstates.scrape import VoteEvent, Scraper
from openstates.utils import convert_pdf
import os
import re
import pytz
import requests
import datetime as dt
from collections import Counter, defaultdict


class VoteTotalMismatch(Exception):
    def __init__(self):
        super().__init__("Vote total mismatch")


class MAVoteScraper(Scraper):
    def scrape(self, session=None):
        speaker = next(
            (
                s.get("extras", {}).get("house_speaker")
                for s in self.jurisdiction.legislative_sessions
                if s["identifier"] == session
            ),
            None,
        )
        found = False
        for directory in (
            HouseJournalDirectory(session=session, speaker=speaker),
            SenateJournalDirectory(session=session, scraper=self),
        ):
            for vote in directory.do_scrape(scraper=self):
                found = found or bool(vote)
                yield vote
        if not found:
            # a new session goes weeks without a roll call
            raise EmptyScrape(f"No roll calls posted yet for the {session}")


def journal_directory(chamber, session):
    # Without a number this page lists whichever session the site calls current
    number = re.match(r"\d+", session).group()
    return URL(f"https://malegislature.gov/Journal/{chamber}/{number}", verify=False)


class HouseJournalDirectory(HtmlPage):
    def __init__(self, source=None, session=None, speaker=None):
        super().__init__(source=source or journal_directory("House", session))
        self.session = session
        self.speaker = speaker

    def process_page(self):
        # find all links to a file called RollCalls
        # One of these files exists for each year directory
        roll_calls = [
            x for x in XPath("//a/@href").match(self.root) if x.endswith("RollCalls")
        ]
        for rc in roll_calls:
            yield HouseRollCall(
                source=URL(rc, verify=False),
                session=self.session,
                speaker=self.speaker,
                listing_url=self.source.url,
            )


class SenateJournalDirectory(HtmlListPage):
    votes_list = []

    def __init__(self, source=None, session=None, scraper=None):
        super().__init__(source=source or journal_directory("Senate", session))
        self.session = session
        self.scraper = scraper

    def process_page(self):
        # Find all link to each month
        month_links = XPath(
            "//a[@aria-controls='journalList']/@href", min_items=0
        ).match(self.root)
        for month_link in month_links:
            yield SenateJournalMonth(
                source=URL(month_link, verify=False),
                votes_list=self.votes_list,
                session=self.session,
                scraper=self.scraper,
            )


class SenateJournalMonth(HtmlListPage):
    def __init__(self, source, votes_list, session=None, scraper=None):
        super().__init__(source=source)
        self.votes_list = votes_list
        self.session = session
        self.scraper = scraper

    def process_page(self):
        journal_pdf_links = XPath("//tr/td/a/@href", min_items=0).match(self.root)
        for journal_pdf_link in journal_pdf_links:
            # if journal_pdf_link in (
            #     "https://malegislature.gov/Journal/Senate/193/806/sj03302023_1100AM.pdf",
            #     "https://malegislature.gov/Journal/Senate/193/768/sj03232023_0100PM.pdf",
            # ):
            yield SenateJournal(
                source=URL(journal_pdf_link, verify=False),
                votes_list=self.votes_list,
                session=self.session,
                scraper=self.scraper,
            )


class SenateJournal(PdfPage):
    tally = r"\(yeas\s*(?P<firstyeatotal>\d+)\s*(?:-|to)?\s*[Nn]ays?.(?P<firstnaytotal>\d+)\)"
    vote_id = r"\[Yeas\.?.and.Nays\.?.(?:No\.?.)?(?P<votenumber>\d+)\]"
    vote_section = r"YEAS(?P<yealines>.*?)(?P<secondyeatotal>\d+)\.(?P<extrayealines>.*?)NAYS(?P<naylines>.*?)(?P<secondnaytotal>\d+)\.(?:(?P<extranaylines>.{0,30}?)ABSENT OR NOT VOTING(?P<nvlines>.*?)(?P<secondnvtotal>\d+))?"

    vote_id_re = re.compile(vote_id, re.DOTALL)

    total_vote_re = re.compile(
        f"(?P<rawmotion>.*?){tally}.*?{vote_id}.*?{vote_section}", re.DOTALL
    )

    not_name_re = re.compile(r"^(\d|UNCORRECTED|Joint Rules|\.)")

    # The leading .* skips to the last "question on", so the motion can't
    # start in an earlier vote's text.
    precise_motion = r".*question\s+on\s+(.+?)\s+was\s+determined"
    precise_motion_re = re.compile(precise_motion, re.DOTALL)

    # The matter being considered is named in parentheses, e.g. "(House, No.
    # 5175),--" or "(see House, No. 5531)"; other mentions are amendment text.
    bill_id = r"\([^()]*?(House|Senate),\s+No\.\s+(\d+)"
    bill_id_re = re.compile(bill_id, re.DOTALL)

    # Second line of a roll call PDF, e.g.
    # "S.3072 -- Question on adoption of the amendment 59"
    roll_call_title_re = re.compile(
        r"^([HS])\.(\d+)\s+--\s+Question on\s+(.+)$", re.MULTILINE
    )

    motion_classification = {
        r"passing.+engross": "passage",
        r"adoption.+amendment": "amendment",
        r"passing.+enacted": "passage",
        r"approving.+plan": "passage",
    }

    date_time_re = re.compile(r"sj(\d{8})_")

    text = None
    journal_date = None
    vote_date = None

    def __init__(self, source, votes_list, session=None, scraper=None):
        super().__init__(source=source)
        self.votes_list = votes_list
        self.session = session
        self.scraper = scraper

    def process_date(self):
        # Find the match
        datetime_match = self.date_time_re.search(self.source.url)

        if datetime_match:
            date_str = datetime_match.group(1)
            vote_date = dt.datetime.strptime(date_str, "%m%d%Y")
            formatted_date = vote_date.strftime("%Y-%m-%d")

            return formatted_date

        else:
            raise Exception(
                f"Datetime with known format not in pdf url: {self.source.url}"
            )

    def process_page(self):
        self.vote_date = self.process_date()

        # Remove special characters that look like the - character
        self.text = self.text.replace("–", "-").replace("−", "-").replace("—", "-")

        self.title_bills = {}
        votes = []
        ids = list(self.vote_id_re.finditer(self.text))
        for i, vote_id in enumerate(ids):
            # The motion and tally come just before a roll call's number, and
            # its names end before the next one's.
            start = max(ids[i - 1].end() if i else 0, vote_id.start() - 950)
            end = ids[i + 1].start() if i + 1 < len(ids) else len(self.text)
            v_match = self.total_vote_re.match(self.text, start, end)
            if v_match:
                votes.append(self.parse_match(v_match, i))
            else:
                self.logger.warning(
                    f"Could not parse roll call {vote_id.group('votenumber')} "
                    f"in {self.source.url}"
                )
        self.match_redraft_bills(votes)
        yield from votes

    def match_redraft_bills(self, votes):
        # Roll calls on a Senate redraft are titled with it (S.4 for the House
        # budget, S.2722 for H 4206), and the last bill the journal names can
        # come from amendment text or a matter taken up mid-debate. Give the
        # roll calls titled with the same redraft the bill most of them have.
        groups = defaultdict(list)
        for vote in votes:
            if vote and self.title_bills.get(vote.identifier, "")[:1] == "S":
                groups[self.title_bills[vote.identifier]].append(vote)
        for group in groups.values():
            bill_id, count = Counter(v.bill_identifier for v in group).most_common(1)[0]
            if count * 2 <= len(group):
                continue
            for vote in group:
                if vote.bill_identifier != bill_id:
                    self.logger.info(
                        f"Roll call {vote.identifier} moved from "
                        f"{vote.bill_identifier} to {bill_id}, as most roll calls "
                        f"on {self.title_bills[vote.identifier]} in {self.source.url}"
                    )
                    vote.set_bill(
                        bill_id, chamber="lower" if bill_id[0] == "H" else "upper"
                    )

    def parse_match(self, match, index):
        bill_id = self.get_bill_id(match, index)
        if not bill_id:
            self.logger.warning(
                f"No valid bill id found preceding vote lines in {self.source.url}"
            )
            return {}

        raw_motion_text = match.group("rawmotion")

        motion_text = self.precise_motion_re.search(raw_motion_text)
        if motion_text:
            motion_text = motion_text.group(1)
        else:
            self.logger.warning(
                f"No valid motion text found preceding vote lines in {self.source}"
            )
            return
        normalized_motion = motion_text.replace("\n", " ").capitalize()

        # The journal never numbers amendments, so take the motion from the
        # roll call PDF's title when it has one. Its bill is the one voted on,
        # except that Senate Ways and Means redrafts (e.g. S.3072 for H 5316)
        # are titled with the redraft, so only a House bill there replaces the
        # journal's.
        session_number = re.match(r"\d+", self.session).group()
        roll_call_url = (
            f"https://malegislature.gov/RollCall/{session_number}/"
            f"SenateRollCall{match.group('votenumber')}.pdf"
        )
        title = self.get_roll_call_title(roll_call_url)
        if title:
            title_bill_id, title_motion = title
            self.title_bills[match.group("votenumber")] = title_bill_id
            normalized_motion = title_motion[0].upper() + title_motion[1:]
            if title_bill_id != bill_id and title_bill_id[0] == "H":
                self.logger.info(
                    f"Roll call {match.group('votenumber')} is on {title_bill_id}, "
                    f"not {bill_id} as parsed from {self.source.url}"
                )
                bill_id = title_bill_id

        vote_classification = None
        for pattern, classification in self.motion_classification.items():
            if re.compile(pattern).search(normalized_motion.lower()):
                vote_classification = classification
                break

        if not vote_classification:
            self.logger.warning(
                f"""
                No vote_classification from {normalized_motion}" in journal at {self.source.url}
                """
            )

        # Get the total counts
        first_total_yea = int(match.group("firstyeatotal"))
        first_total_nay = int(match.group("firstnaytotal"))
        total_yea = int(match.group("secondyeatotal"))
        total_nay = int(match.group("secondnaytotal"))

        # # Get non-voting total count, but section may be missing
        # possible_total_nv = match.group("secondnvtotal")
        # if possible_total_nv is None:
        #     possible_total_nv = "0"
        # total_nv = int(possible_total_nv)

        # Get list of voter names for each section
        yea_voters = self.find_names(match.group("yealines"))
        nay_voters = self.find_names(match.group("naylines"))
        yea_voters.extend(self.find_names(match.group("extrayealines")))

        # extre nay lines section may be missing
        possible_extra_nay_voters = match.group("extranaylines")
        if possible_extra_nay_voters is None:
            possible_extra_nay_voters = ""
        nay_voters.extend(self.find_names(possible_extra_nay_voters))

        # # non-voting voter name section may be missing
        # possible_nv_voters = match.group("nvlines")
        # if possible_nv_voters is None:
        #     possible_nv_voters = ""
        # nv_voters = self.find_names(possible_nv_voters)

        # # To help flag certain high priority console logging during debugging
        # red_color = '\033[91m'
        # reset_color = '\033[0m'

        first_margin = first_total_yea - first_total_nay
        final_margin = total_yea - total_nay
        abs_first, abs_final = abs(first_margin), abs(final_margin)
        if abs_first < abs_final:
            determinative_margin = abs_first
            vote_passed = True if first_margin > 0 else False
        else:
            determinative_margin = abs_final
            vote_passed = True if final_margin > 0 else False

        yea_mismatch = first_total_yea != total_yea
        nay_mismatch = first_total_nay != total_nay
        if yea_mismatch or nay_mismatch:
            self.logger.warning(
                f"Cannot accurately parse to determine margins for vote {index + 1} in {self.source.url}"
            )
            return {}

        # # Check that total voters and total votes match up
        yea_matches_miscount = len(yea_voters) - total_yea
        nay_matches_miscount = len(nay_voters) - total_nay
        for miscount in yea_matches_miscount, nay_matches_miscount:
            # Allows for minor miscount in cases of PDF formatting issues
            if abs(miscount) > determinative_margin:
                self.logger.warning(
                    f"Cannot accurately parse to determine margins for vote {index + 1} in {self.source.url}"
                )
                return {}
        if bill_id[0] == "H":
            bill_chamber = "lower"
        elif bill_id[0] == "S":
            bill_chamber = "upper"
        else:
            raise Exception(f"Unexpected bill ID to parse chamber: {bill_id}")

        vote_event = VoteEvent(
            chamber="upper",
            legislative_session=self.session,
            start_date=self.vote_date,
            motion_text=normalized_motion,
            bill=bill_id,
            result="pass" if vote_passed else "fail",
            classification=vote_classification,
            bill_chamber=bill_chamber,
            identifier=match.group("votenumber"),
        )

        vote_event.set_count("yes", total_yea)
        vote_event.set_count("no", total_nay)
        for name in yea_voters:
            vote_event.yes(name)
        for name in nay_voters:
            vote_event.no(name)

        vote_event.add_source(roll_call_url, note="Vote record pdf")
        vote_event.add_source(self.source.url, note="Senate journal pdf")

        return vote_event

    # Finds names in text, ignoring some common phrases and empty lines
    def find_names(self, text):
        text = [x.strip().rstrip(" -") for x in text.split("\n")]
        text = [x for x in text if x != ""]
        # A page's margin notes also have commas, but nothing or a dash after
        # them: "Woburn/Burlington,", "Brewster,-- land."
        names = [
            x
            for x in text
            if not self.not_name_re.match(x)
            and re.search(r",\s*\w", x)
            and ",-" not in x
        ]

        return names

    def get_bill_id(self, match, index):
        # The bill voted on is the last one named before this vote's tally.
        bill_id_matches = self.bill_id_re.findall(self.text, 0, match.end("rawmotion"))
        if not bill_id_matches:
            self.logger.warning(
                f"No preceding bill id for vote {index + 1} in {self.source.url}"
            )
            return None
        chamber, number = bill_id_matches[-1]
        return f"{chamber[0]} {number}"

    def get_roll_call_title(self, url):
        """Returns the (bill id, motion) in a roll call PDF's title, or None."""
        try:
            filename, _ = self.scraper.urlretrieve(url)
        except requests.exceptions.RequestException as e:
            self.logger.warning(f"Could not fetch roll call {url}: {e}")
            return None
        try:
            text = convert_pdf(filename, "text-nolayout").decode("utf-8")
        finally:
            os.remove(filename)
        title = self.roll_call_title_re.search(text)
        if not title:
            self.logger.warning(f"No bill and motion in roll call {url}")
            return None
        chamber, number, motion = title.groups()
        return f"{chamber} {number}", motion.strip()


class HouseVoteRecordParser:
    tz = pytz.timezone("US/Eastern")
    total_yea_re = re.compile(r"(\d+) yeas", re.IGNORECASE)
    total_nay_re = re.compile(r"(\d+) nays", re.IGNORECASE)
    total_nv_re = re.compile(r"(\d+) n/v", re.IGNORECASE)
    bill_re = re.compile(r"(h|s)\.? ?(\d+) ?(.*)", re.IGNORECASE)
    number_re = re.compile(r"no\.? ?(\d+)", re.IGNORECASE)

    # One "<vote letter> <name>" cell of the roll grid in `pdftotext -layout`
    # output, e.g. "Y   Mr. Speaker" or "N   Tyler *". Each letter is paired
    # with the name printed beside it. Without -layout, pdftotext emits the
    # letter columns in a different order than the names, so zipping two
    # separately collected lists attached votes to the wrong legislators.
    cell_re = re.compile(
        r"(?:^|(?<=\s))([YNXP])\s+(\S(?:.*?\S)?)(?=\s{2,}[YNXP]\s|\s*$)"
    )
    time_re = re.compile(r"\d{2}/\d{2}/\d{4} \d{1,2}:\d{2} [AP]M")

    def __init__(self, vote_text, session=None, speaker=None):
        self.speaker = speaker
        self.votes = []
        self.names = []
        self.time = None
        self.total_yea = None
        self.total_nay = None
        self.total_nv = None
        self.bill_id = None
        self.vote_number = None
        self.motion = None
        self.motion_parts = []
        self.session = session
        self.raw = vote_text
        for line in vote_text.split("\n"):
            self.read_line(line)

    def read_line(self, line):
        stripped = line.strip()

        # These lines contain no useful info and are skipped
        if stripped in ["\x0c", ""] or "=" in stripped:
            return

        # Header: motion lines, then "Yea and Nay <date time>", then
        # "No. <n>  <yeas> YEAS  <nays> NAYS  <n/v> N/V" on one line.
        if self.vote_number is None:
            if (match := self.time_re.search(stripped)) is not None:
                when = dt.datetime.strptime(match.group(0), "%m/%d/%Y %I:%M %p")
                self.time = self.tz.localize(when)
            elif (match := self.number_re.match(stripped)) is not None:
                self.vote_number = int(match.group(1))
                self.motion = " ".join(self.motion_parts)
                if (bill_match := self.bill_re.match(self.motion)) is not None:
                    self.bill_id = f"{bill_match.group(1)}{bill_match.group(2)}"
                if (total := self.total_yea_re.search(stripped)) is not None:
                    self.total_yea = int(total.group(1))
                if (total := self.total_nay_re.search(stripped)) is not None:
                    self.total_nay = int(total.group(1))
                if (total := self.total_nv_re.search(stripped)) is not None:
                    self.total_nv = int(total.group(1))
            else:
                self.motion_parts.append(stripped)
            return

        # Roll grid. "*" marks a vote cast after the roll closed, and some
        # names are printed as "--Name--". Neither mark is part of the name.
        for vote_val, name in self.cell_re.findall(line):
            name = name.rstrip(" *").replace("--", "")
            # The rolls list the presiding officer as "Mr. Speaker"
            if name == "Mr. Speaker":
                name = self.speaker or name
            self.votes.append(vote_val)
            self.names.append(name)

    # Raises an error or writes warning to logger. Returns true if data is valid
    def error_if_invalid(self):
        votes_match_names = len(self.names) == len(self.votes)
        if not votes_match_names:
            raise VoteTotalMismatch()

    def get_warning(self):
        # Some votes may not have any motion listed or without bill_id
        warning = None
        if not self.motion:
            warning = (
                f"Found vote with no motion listed, skipping vote #{self.vote_number}"
            )
        elif not self.bill_id:
            warning = (
                f"Vote without a bill identifier, skipping vote #{self.vote_number}"
            )
        return warning

    def classification(self):
        motion = self.motion.lower()
        if re.search(r"adoption of .*amendment", motion):
            return "amendment"
        if "shall item" in motion:
            # an item veto, e.g. H. 4240 "Shall item 7004-3036 ... stand"
            return "veto-override"
        if "of the chair stand" in motion:
            return []
        return "passage"

    def createVoteEvent(self):
        vote_passed = self.total_yea > self.total_nay

        # Check for bill id in motion text
        bill_id = self.bill_id

        if bill_id[0] == "H":
            bill_chamber = "lower"
        elif bill_id[0] == "S":
            bill_chamber = "upper"
        else:
            raise Exception(f"Unexpected bill ID to parse chamber: {bill_id}")

        vote = VoteEvent(
            chamber="lower",
            legislative_session=self.session,
            start_date=self.time,
            motion_text=self.motion,
            bill=bill_id,
            result="pass" if vote_passed else "fail",
            classification=self.classification(),
            bill_chamber=bill_chamber,
        )

        vote.set_count("yes", self.total_yea)
        vote.set_count("no", self.total_nay)
        vote.set_count("not voting", self.total_nv)

        vote_dictionary = {
            "Y": "yes",
            "N": "no",
            "X": "not voting",
            # P=PRESENT per the sheet's legend; excluded from its YEAS/NAYS/N/V
            # totals, so it is not a yes.
            "P": "other",
        }

        # Add all individual votes
        for name, vote_val in zip(self.names, self.votes):
            vote.vote(vote_dictionary[vote_val], name)
        return vote


class HouseRollCall(PdfPage):
    # HouseVoteRecordParser pairs each vote letter with the name beside it,
    # which needs the columns kept in place.
    preserve_layout = True

    def __init__(self, source, session=None, speaker=None, listing_url=None):
        super().__init__(source=source)
        self.session = session
        self.speaker = speaker
        self.listing_url = listing_url

    def process_page(self):
        # Each bill vote starts with the same text, so use it as a separator.
        separator = "MASSACHUSETTS HOUSE OF REPRESENTATIVES"

        # Ignore first element after split because it's going to be blank
        vote_text = self.text.split(separator)[1:]

        for vote in vote_text:
            vote_parser = HouseVoteRecordParser(
                vote, session=self.session, speaker=self.speaker
            )
            if (warning := vote_parser.get_warning()) is not None:
                self.logger.warning(warning)
            else:
                vote_parser.error_if_invalid()
                vote_event = vote_parser.createVoteEvent()
                vote_event.add_source(self.source.url, note="Vote record pdf")
                vote_event.add_source(self.listing_url, note="House journal listing")
                yield vote_event
