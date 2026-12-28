import os
import re
from urllib import parse as urlparse
import datetime
import scrapelib
import collections

import lxml.html
from openstates.exceptions import EmptyScrape
from openstates.scrape import Scraper, VoteEvent


SPELLED_OUT_BILL_REGEX = re.compile(
    # Section headings spell the bill type out, e.g.
    # "HOUSE BILL 1620 ON THIRD READING" or
    # "COMMITTEE SUBSTITUTESENATE BILL 1599 ON SECOND READING"
    # (the missing space in SUBSTITUTESENATE is how the journal renders it)
    r"(HOUSE|SENATE)\s+(BILL|JOINT\s+RESOLUTION|CONCURRENT\s+RESOLUTION|RESOLUTION)\s+(\d+)"
)

SPELLED_OUT_BILL_TYPES = {
    "BILL": "B",
    "JOINT RESOLUTION": "JR",
    "CONCURRENT RESOLUTION": "CR",
    "RESOLUTION": "R",
}

LOCAL_CALENDAR_VOTE_REGEX = re.compile(r"^\(viva voce vote\)", re.IGNORECASE)

LOCAL_CALENDAR_COUNTS_REGEX = re.compile(
    # count group optionally followed by named dissenters, e.g.
    # (31-0)  or  (30-1) "Nay" Middleton
    r"\((\d+)\s*-\s*(\d+)\)((?:[^(])*)"
)

LOCAL_CALENDAR_BILL_REGEX = re.compile(
    # bill-then-author, e.g. "SB 2474 (Hinojosa)"; committee substitutes
    # appear as "CSSB 401 (Kolkhorst)"
    r"^\s*((?:CS)?[HS][JC]?[BR][\s\xa0]+\d+)\s*\("
)

NAY_NAMES_REGEX = re.compile(r"[\"“]Nay[\"”]\s+([^()\"“]+)")

SAME_ROLL_REGEX = re.compile(r"same as (?:the )?previous roll", re.IGNORECASE)

PASSAGE_MOTION_REGEX = re.compile(
    r"(final )?passage|adoption|concur in the|adopt the conference committee report"
)


def next_tag(el):
    """
    Return next tag, skipping <br>s.
    """
    el = el.getnext()
    while el.tag == "br":
        el = el.getnext()
    return el


def clean_journal(root, logger):
    # Remove page breaks
    for el in root.xpath("//hr[@noshade and @size=1]"):
        parent = el.getparent()
        previous = el.getprevious()
        if previous:
            parent.remove(previous)
        logger.debug(f"Killed hr: {el.text_content()}")
        parent.remove(el)

    # Does lxml not support xpath ends-with?
    for el in root.xpath("//p[contains(text(), 'REGULAR SESSION')]"):
        if el.text.endswith("REGULAR SESSION"):
            parent = el.getparent()
            logger.debug(f"Killed REGULAR SESSION: {el.text_content()}")
            parent.remove(el)

    for el in root.xpath("//p[contains(text(), 'JOURNAL')]"):
        if (
            "HOUSE JOURNAL" in el.text or "SENATE JOURNAL" in el.text
        ) and "Day" in el.text:
            parent = el.getparent()
            logger.debug(f"Killed HOUSE/SENATE/JOURNAL: {el.text_content()}")
            parent.remove(el)

    # Remove empty paragraphs
    for el in root.xpath("//p[not(node())]"):
        if el.tail and el.tail != "\r\n" and el.getprevious() is not None:
            el.getprevious().tail = el.tail
        logger.debug(f"Killed empty para: {el.text_content()}")
        el.getparent().remove(el)

    # Journal pages sometimes replace spaces with <font color="White">i</font>
    # (or multiple i's for bigger spaces)
    for el in root.xpath('//font[@color="White"]'):
        if el.text:
            logger.debug("Replaced white text")
            el.text = " " * len(el.text)


def names(el):
    text = (el.text or "") + (el.tail or "")
    # drop the label, which can itself contain a comma ("Present, not voting —")
    text = re.split(r"[\u2014:]", text, maxsplit=1)[-1]
    split_name_list = text.split(";")
    if len(split_name_list) < 7:
        # probably failed to properly split on semi-colons; try commas.
        # But TX names legitimately use a comma to disambiguate shared
        # surnames, e.g. "Davis, A." or "Lopez, J." -- don't split those
        # apart. Only skip a comma when it's immediately followed by a
        # lone initial that ends the name (semicolon or end of string);
        # if a capitalized word follows the initial instead (senate lists
        # disambiguate with a *leading* initial, e.g. "Hancock, A.
        # Hinojosa, J. Hinojosa, Huffman"), the comma is a real separator.
        split_name_list = re.split(r",(?!\s*[A-Z]\.(?:;|$))", text)

    names = []
    for name in split_name_list:
        name = name.strip().replace("\r\n", "").replace("  ", " ")

        if not name:
            continue

        name = clean_name_special_cases(name)

        if ";" in name:
            names_still_with_semicolon = name.split(";")
            for n in names_still_with_semicolon:
                n = n.strip().replace(".", "")
                if " — " in n:
                    # Take everything after the label (e.g. "Absent —"),
                    # not just the last whitespace token -- a comma-initial
                    # name like "Jones, V" has a space in it and would
                    # otherwise get shredded down to just "V".
                    n = n.split(" — ")[-1]
                names.append(n)
        else:
            names.append(name)

    if names:
        # First item in the list will have stuff to ignore before an mdash
        names[0] = clean_starting_name(names[0]).strip()
        # Get rid of trailing '.', if there is one -- don't blindly chop
        # the last character, or a real trailing character (e.g. the "l"
        # in "Virdell") gets truncated.
        if names[-1].endswith("."):
            names[-1] = names[-1][:-1]

    return names


def clean_name_special_cases(name):
    if name == "Gonzalez Toureilles":
        name = "Toureilles"
    elif name == "Mallory Caraway":
        name = "Caraway"
    elif name == "Martinez Fischer":
        name = "Fischer"
    elif name == "Rios Ybarra":
        name = "Ybarra"
    return name


def clean_starting_name(name):
    return re.split(r"[\u2014:]", name)[-1]


def paragraph_key(el):
    """A stable identity for a journal paragraph, used to make sure the
    four vote scanners below (whose trigger conditions aren't mutually
    exclusive -- e.g. a paragraph can contain both "yeas"-style text and
    a trailing "(N - N - N)" tally) don't each turn the same paragraph
    into its own VoteEvent. Keyed on the element's position in the
    document, not its text -- journal boilerplate ("The bill was read
    third time and was passed by the following vote: Yeas 31, Nays 0.")
    repeats verbatim for different bills."""
    return el.getroottree().getpath(el)


def votes(root, session, chamber, speaker=None):
    # Shared across all four scanners so a paragraph already claimed by
    # an earlier one is skipped by the rest.
    claimed_paragraphs = set()
    for vote in record_votes_with_yeas(
        root, session, chamber, claimed_paragraphs, speaker
    ):
        yield vote
    for vote in viva_voce_votes(root, session, chamber, claimed_paragraphs):
        yield vote
    for vote in record_votes_with_short_count_notation(
        root, session, chamber, claimed_paragraphs
    ):
        yield vote
    for vote in local_calendar_votes(root, session, chamber, claimed_paragraphs):
        yield vote


def first_int(res):
    if res is not None:
        return int(next(group for group in res.groups() if group is not None))


def identify_classification(motion_text: str) -> list[str]:
    motion = motion_text.lower()
    classifications = []
    if motion.startswith("adoption") and "amendment" in motion:
        classifications.append("amendment")
    elif PASSAGE_MOTION_REGEX.match(motion):
        classifications.append("passage")
    if "third reading" in motion:
        classifications.append("reading-3")

    return classifications


class BaseVote(object):
    # How many preceding elements to search for the bill a vote belongs to.
    # Senate journals often put several paragraphs between the last bill
    # mention and the vote itself, e.g.:
    #   HOUSE BILL 1620 ON THIRD READING
    #   Senator X moved that ... HB 1620 be placed on its third reading ...
    #   The motion prevailed by the following vote: Yeas 30, Nays 0.
    #   Absent-excused: Gutierrez.
    #   The bill was read third time and was passed by the following
    #   vote: Yeas 30, Nays 0. (Same as previous roll call)
    bill_lookbehind = 10

    def __init__(self, el):
        self.el = el

    @property
    def text(self):
        return self.el.text_content()

    @property
    def previous(self):
        return self.el.getprevious().getprevious()

    @property
    def next(self):
        return self.el.getnext().getnext()

    @property
    def is_valid(self):
        return self.bill_id is not None and self.chamber is not None

    @property
    def bill_id(self):
        bill_id = get_bill(self.el)
        el = self.el
        checked = 0
        while bill_id is None and checked < self.bill_lookbehind:
            el = el.getprevious()
            if el is None:
                break
            if el.tag == "br":
                continue
            checked += 1
            bill_id = get_bill(el)
        return clean_bill_id(bill_id)

    @property
    def chamber(self):
        bill_id = self.bill_id or ""
        # bill identifiers can start with CS or CH, and there are several variants
        # these seem to be committee substitutes/reports on existing bills
        if bill_id.startswith("H") or bill_id.startswith("CSH"):
            return "lower"
        if bill_id.startswith("S") or bill_id.startswith("CSS"):
            return "upper"


# Note: Vote count patterns are inconsistent across journals and may follow the pattern
# "145 Yeas, 0 Nays" (https://journals.house.texas.gov/HJRNL/85R/HTML/85RDAY02FINAL.HTM) or
# "Yeas 20, Nays 10" (https://journals.senate.texas.gov/SJRNL/85R/HTML/85RSJ02-08-F.HTM)
class MaybeVote(BaseVote):
    yeas_pattern = re.compile(r"yeas[\s\xa0]+(\d+)|(\d+)[\s\xa0]+yeas", re.IGNORECASE)
    nays_pattern = re.compile(r"nays[\s\xa0]+(\d+)|(\d+)[\s\xa0]+nays", re.IGNORECASE)
    # House: "1 Present, not voting"; Senate: "Present-not voting 1"
    present_pattern = re.compile(
        r"present(?:-not[\s\xa0]+voting)?[\s\xa0]+(\d+)|(\d+)[\s\xa0]+present",
        re.IGNORECASE,
    )
    record_pattern = re.compile(r"\(record[\s\xa0]+(\d+)\)", re.IGNORECASE)
    result_pattern = re.compile(
        r"\b(adopted|passed|prevailed|failed|lost)\b", re.IGNORECASE
    )
    check_prev_pattern = re.compile(r"the (motion|resolution)", re.IGNORECASE)
    votes_pattern = re.compile(r"^(yeas|nays|present|absent)", re.IGNORECASE)
    amendment_pattern = re.compile(
        r"the amendment to|amendment no\.?\s*\d+", re.IGNORECASE
    )
    motion_text_pattern = re.compile(r"moved (?:that|to|the) (.+)$", re.IGNORECASE)
    # e.g. "The bill was read third time and was passed by the following
    # vote: ..." or "... read second time and was passed to engrossment ..."
    # "The bill was again read third time and was again finally passed ..."
    reading_motion_pattern = re.compile(
        r"read (second|third) time and was (?:again )?(?:finally )?"
        r"(passed to engrossment|passed|adopted)",
        re.IGNORECASE,
    )
    # The bill (or resolution, or conference committee report) is the subject
    # of the vote sentence, e.g. "CSHB 4, as amended, was passed to
    # engrossment by (Record 25): ...", "SJR 35 failed of adoption ...",
    # "SB 1 as again amended was finally passed by the following vote: ...",
    # or "On motion of Senator Perry ..., the resolution was considered
    # immediately and was adopted by the following vote: ..."
    bill_result_pattern = re.compile(
        r"(?:\b(?:CS)?[HS][JC]?[BR][\s\xa0]+\d+|\bthe (?:bill|resolution"
        r"|conference committee report))(?:,? as (?:again )?amended,?)?"
        r"(?: was read and| was considered immediately and"
        r"| was laid before the house on committee report and)?"
        r" (?:was )?(?:again )?(?:finally )?(passed to engrossment"
        r"|passed to third reading|passed|adopted|failed to pass|failed of adoption)\b",
        re.IGNORECASE,
    )
    # e.g. "The vote of the house was taken on final passage of HB 3326 and
    # the vote was announced yeas 69, nays 70."
    vote_taken_pattern = re.compile(
        r"vote of the house was taken on (final passage|passage to engrossment"
        r"|passage to third reading|adoption) of",
        re.IGNORECASE,
    )
    # A verification of a close vote: "The vote of the house was taken on
    # final passage of HB 3326 and the vote was announced yeas 69, nays 70.",
    # "A verification of the vote was requested and was granted.", then
    # "The roll of those voting yea and nay was again called and the verified
    # vote resulted, as follows (Record 1276): ..."
    verified_vote_pattern = re.compile(
        r"^\s*the roll of those voting yea and nay was again called", re.IGNORECASE
    )
    verified_lookbehind = 4
    # e.g. "The motion to table prevailed by (Record 30): ..."
    motion_sentence_pattern = re.compile(
        r"^\s*the motion to (.+?) (?:prevailed|was lost|failed)\b", re.IGNORECASE
    )
    # A journal's MESSAGE FROM THE HOUSE/SENATE section reports the other
    # chamber's actions as bare "HB 1620 (129 Yeas, 9 Nays, 2 Present, not
    # voting)" lines. Those votes belong to the other chamber and are
    # scraped from its own journal, so they must not produce (wrongly
    # attributed) events here.
    other_chamber_report_pattern = re.compile(
        r"^\s*(?:CS)?[HS][JC]?[BR][\s\xa0]+\d+[\s\xa0]*\(\d+[\s\xa0]+Yeas",
        re.IGNORECASE,
    )

    @property
    def is_valid(self):
        return (
            super(MaybeVote, self).is_valid
            and self.yeas is not None
            and self.nays is not None
            and not self.is_other_chamber_report
        )

    @property
    def is_other_chamber_report(self):
        return self.other_chamber_report_pattern.match(self.text) is not None

    @property
    def is_amendment(self):
        return self.amendment_pattern.search(self.text) is not None

    @property
    def passed(self):
        # the last result word is the vote's own result, e.g. "SJR 35 failed of
        # adoption (not receiving the necessary two-thirds vote) by ..."
        results = self.result_pattern.findall(self.text)
        if results:
            return results[-1].lower() not in ("failed", "lost")
        elif self.yeas > 0 or self.nays > 0:
            return self.yeas > self.nays
        else:
            return False

    @property
    def yeas(self):
        res = self.yeas_pattern.search(self.text)
        return first_int(res)

    @property
    def nays(self):
        res = self.nays_pattern.search(self.text)
        return first_int(res)

    @property
    def present(self):
        res = self.present_pattern.search(self.text)
        return first_int(res)

    @property
    def record(self):
        res = self.record_pattern.search(self.text)
        return first_int(res)

    @property
    def votes(self):
        votes = collections.defaultdict(list)
        el = next_tag(self.el)
        while el.text:
            res = re.match(self.votes_pattern, el.text)
            if not res:
                break
            option = res.groups()[0].lower()
            # "Absent, Excused —" (House) and "Absent-excused:" (Senate) name
            # members on excused leave; a bare "Absent —" does not
            label = re.split(r"[\u2014:]", el.text, maxsplit=1)[0]
            if option == "absent" and "excused" in label.lower():
                option = "excused"
            votes[option].extend(names(el))
            el = next_tag(el)
        return votes

    @property
    def motion_text(self):
        # The vote sentence itself is the most reliable source, e.g.
        # "The bill was read third time and was passed by the following
        # vote: Yeas 30, Nays 0."
        reading = self.reading_motion_pattern.search(self.text)
        if reading:
            ordinal, action = (g.lower() for g in reading.groups())
            if action == "adopted":
                return "adoption"
            if action == "passed to engrossment":
                return "passage to engrossment"
            return "final passage" if ordinal == "third" else "passage"

        # e.g. "The amendment to HB 900 was read and failed of adoption
        # by the following vote: Yeas 12, Nays 19."
        if self.is_amendment:
            return "adoption of amendment"

        result = self.bill_result_pattern.search(
            self.text
        ) or self.vote_taken_pattern.search(self.text)
        if result:
            action = result.group(1).lower()
            if action.endswith("engrossment"):
                return "passage to engrossment"
            return "adoption" if "adopt" in action else "passage"

        if self.verified_vote_pattern.match(self.text):
            # the verified roll call is on the motion of the vote it verifies
            el, checked = self.el, 0
            while checked < self.verified_lookbehind:
                el = el.getprevious()
                if el is None:
                    break
                if el.tag == "br":
                    continue
                checked += 1
                if "vote of the house was taken on" in el.text_content().lower():
                    return MaybeVote(el).motion_text

        previous_text = self.previous.text_content()
        match = self.motion_text_pattern.search(previous_text)
        if match:
            return match.groups()[0]

        motion = self.motion_sentence_pattern.search(self.text)
        if motion:
            return motion.group(1)
        return None


# Some votes are recorded as voice votes
class MaybeViva(BaseVote):
    amendment_pattern = re.compile(r"the amendment to", re.IGNORECASE)
    floor_amendment_pattern = re.compile(r"floor amendment no", re.IGNORECASE)
    passed_pattern = re.compile(
        # 'voted "Yea"' is matched loosely because the "Yea" is sometimes
        # rendered as white-on-white text, which clean_journal blanks out
        r"(all members are deemed to have voted|adopted|passed|prevailed)",
        re.IGNORECASE,
    )
    viva_voce_pattern = re.compile(r"viva voce vote", re.IGNORECASE)
    motion_pattern = re.compile(
        r"on the (.+?)(?:\s+except as follows)?\s*[.:]?\s*$", re.IGNORECASE
    )

    @property
    def is_valid(self):
        return (
            super(MaybeViva, self).is_valid
            and self.viva_voce_pattern.search(self.previous.text_content()) is not None
        )

    @property
    def is_amendment(self):
        return bool(
            self.amendment_pattern.search(self.previous.text_content())
            or self.floor_amendment_pattern.search(self.text)
        )

    @property
    def passed(self):
        # The sentence announcing the vote ("The bill ... was passed to
        # engrossment by a viva voce vote.") is as authoritative as the
        # "All Members are deemed to have voted ..." line itself
        return bool(
            self.passed_pattern.search(self.text)
            or self.passed_pattern.search(self.previous.text_content())
        )

    @property
    def motion_text(self):
        match = self.motion_pattern.search(self.text.strip())
        if match:
            return match.groups()[0]
        else:
            return None


# Some votes are recorded in a terse vote count notation
# seems to be the case when the opposite chamber passes a bunch of bills?
# see record_votes_with_short_count_notation() for examples of ShortCount vote text
class MaybeShortCount(BaseVote):
    nay_votes_pattern = re.compile(r"\(([^)]+)\s+-\s+no\)", re.IGNORECASE)
    nay_vote_request_pattern = re.compile(
        r"\(([^)]+)\s+requested to be recorded voting no", re.IGNORECASE
    )

    @property
    def is_valid(self):
        return (
            super(MaybeShortCount, self).is_valid
            and self.counts["yeas"] is not None
            and self.counts["nays"] is not None
        )

    @property
    def counts(self):
        match = short_count_notation_regex.search(self.text)
        if match:
            return {
                "yeas": int(match.groups()[0]),
                "nays": int(match.groups()[1]),
                "other": int(match.groups()[2]),
            }
        else:
            return {
                "yeas": None,
                "nays": None,
                "other": None,
            }

    @property
    def passed(self):
        return self.counts["yeas"] > self.counts["nays"]

    @property
    def votes(self):
        # short notation seems to assume everyone is voting yes
        # and only makes note of those voting no
        no_voter_names = []
        no_match = self.nay_votes_pattern.search(self.text)
        if no_match:
            name_list = re.sub(r",?\sand\s", ", ", no_match.groups()[0])
            no_voter_names.extend(name_list.split(", "))
        no_requested_later_match = self.nay_vote_request_pattern.search(self.text)
        if no_requested_later_match:
            name_list = re.sub(r",?\sand\s", ", ", no_requested_later_match.groups()[0])
            no_voter_names.extend(name_list.split(", "))
        return {"nays": no_voter_names}


def get_bill(el):
    # allow for bill numbers like HB, SB, HR, SR, HJR, SJR, SCR followed by digits
    # \s space character is used because there are some non-space whitespaces
    text = el.text_content()
    b = re.findall(r"[HS][JC]?[BR]\s+\d+", text)
    if b:
        return b[0]
    spelled = SPELLED_OUT_BILL_REGEX.search(text)
    if spelled:
        chamber, bill_type, number = spelled.groups()
        bill_type = SPELLED_OUT_BILL_TYPES[" ".join(bill_type.split())]
        return f"{chamber[0]}{bill_type} {number}"


def clean_bill_id(bill_id):
    if bill_id:
        bill_id = bill_id.replace("\xa0", " ")
        bill_id = re.sub(r"CS(SB|HB)", r"\1", bill_id)
        bill_id = bill_id.split(" - ")[0]  # clean off things like " - continued"
    return bill_id


short_count_notation_regex = re.compile(
    r"\((\d+)\s+-\s+(\d+)\s+-\s+(\d+)\)", re.IGNORECASE
)


def record_votes_with_short_count_notation(root, session, chamber, claimed_paragraphs):
    # votes with short vote count notation may look like:
    # SB 422 (Cook, Patterson, and Thimesch - no) (135 - 3 - 1)
    # or
    # SB 2479 (Ashby, Buckley, Bumgarner, Cain, Clardy, Darby, Gates, Gerdes, C.E. Harris, C.J. Harris, Hefner,
    # Holland, Hull, Lambert, Leach, Metcalf, Patterson, Schatzline, Shaheen, Shine, Slawson, Smith, Tinderholt,
    # Toth, Troxclair, Vasut, and Wilson - no) (111 - 27 - 1) (Harrison and Isaac requested to be recorded
    # voting no after the deadline established by Rule 5, Section 52, of the House Rules.)

    # so we catch them by finding the (135 - 3 - 1) notation
    paragraphs = root.xpath('//div[@class = "textpara"]')
    vote_elements = []
    for p in paragraphs:
        if short_count_notation_regex.search(p.text_content()):
            vote_elements.append(p)

    maybe_votes = [MaybeShortCount(el) for el in vote_elements]

    for mv in maybe_votes:
        if not mv.is_valid:
            continue

        key = paragraph_key(mv.el)
        if key in claimed_paragraphs:
            continue

        if mv.passed:
            motion_text = "passage"
        else:
            motion_text = "other"

        v = VoteEvent(
            chamber=chamber,
            start_date=None,
            motion_text=motion_text,
            result="pass" if mv.passed else "fail",
            classification=identify_classification(motion_text),
            legislative_session=session,
            bill=mv.bill_id,
            bill_chamber=mv.chamber,
        )
        claimed_paragraphs.add(key)

        v.set_count("yes", mv.counts["yeas"] or 0)
        v.set_count("no", mv.counts["nays"] or 0)
        v.set_count("other", mv.counts["other"] or 0)

        # these votes only seem to list explicit voters who vote no
        for each in mv.votes["nays"]:
            each = clean_vote_name(each)
            v.no(each)

        yield v


def local_calendar_votes(root, session, chamber, claimed_paragraphs):
    # The senate's Local & Uncontested Calendar lists each bill with a
    # terse per-bill vote entry in the journal, e.g.:
    #   SB 2474 (Hinojosa)
    #   Relating to civil and administrative penalties ...
    #   (viva voce vote) (30-1) "Nay" Middleton (30-1) "Nay" Middleton
    # Two count groups are the second-reading and final-passage votes,
    # which the bill history lists as two record votes on the same day.
    for el in root.xpath('//div[@class = "textpara"]'):
        text = " ".join(el.text_content().split())
        if not LOCAL_CALENDAR_VOTE_REGEX.match(text):
            continue

        key = paragraph_key(el)
        if key in claimed_paragraphs:
            continue

        # The bill is the "SB 2474 (Author)" line a couple of elements
        # up; the description line in between may mention other bills,
        # so require the anchored bill-then-author format
        bill_id = None
        prev = el
        for _ in range(4):
            prev = prev.getprevious()
            if prev is None:
                break
            if prev.tag == "br":
                continue
            bill_match = LOCAL_CALENDAR_BILL_REGEX.match(prev.text_content())
            if bill_match:
                bill_id = clean_bill_id(bill_match.groups()[0])
                break

        if bill_id is None:
            continue
        bill_chamber = {"H": "lower", "S": "upper"}.get(bill_id[0])
        claimed_paragraphs.add(key)

        count_groups = LOCAL_CALENDAR_COUNTS_REGEX.findall(text)
        for i, (yeas, nays, trailing) in enumerate(count_groups):
            if len(count_groups) == 2:
                motion_text = "passage to engrossment" if i == 0 else "final passage"
            else:
                motion_text = "passage"
            yeas, nays = int(yeas), int(nays)
            passed = yeas > nays

            v = VoteEvent(
                chamber=chamber,
                start_date=None,
                motion_text=motion_text,
                result="pass" if passed else "fail",
                classification=identify_classification(motion_text),
                legislative_session=session,
                bill=bill_id,
                bill_chamber=bill_chamber,
            )
            v.set_count("yes", yeas)
            v.set_count("no", nays)

            nay_match = NAY_NAMES_REGEX.search(trailing)
            if nay_match:
                name_list = re.sub(r",?\sand\s", ", ", nay_match.groups()[0])
                for name in name_list.split(", "):
                    name = name.strip().strip(".")
                    if name:
                        v.no(clean_vote_name(name))

            yield v


def record_votes_with_yeas(root, session, chamber, claimed_paragraphs, speaker=None):
    # votes with "yeas" may look like:
    # SB 186 was passed by (Record 2040): 122 Yeas, 17 Nays, 1 Present, not voting.
    # or
    # SJR 35 failed of adoption (not receiving the necessary two-thirds vote) by (Record 2041): 88 Yeas, 0 Nays, 54
    # Present, not voting.
    # or
    # Amendment No. 1 failed of adoption by (Record 2044): 48 Yeas, 78 Nays, 1 Present, not voting
    vote_selectors = [
        '[@class = "textpara"]',
        '[contains(translate(., "YEAS", "yeas"), "yeas")]',
    ]
    vote_elements = root.xpath("//div{}".format("".join(vote_selectors)))
    maybe_votes = [MaybeVote(el) for el in vote_elements]

    previous_roll = None
    for mv in maybe_votes:
        # skip the "Yeas: Alvarado, ..." name lists, which aren't votes themselves
        if mv.yeas is None or mv.nays is None or mv.is_other_chamber_report:
            continue

        # "Yeas 18, Nays 8. (Same as previous roll call)" lists no names; they
        # are under the roll before it, which may not be on a bill
        roll = mv
        if (
            previous_roll is not None
            and SAME_ROLL_REGEX.search(mv.text)
            and (mv.yeas, mv.nays) == (previous_roll.yeas, previous_roll.nays)
        ):
            roll = previous_roll
        previous_roll = roll

        if not mv.is_valid:
            continue

        key = paragraph_key(mv.el)
        if key in claimed_paragraphs:
            continue

        # A vote whose motion can't be named (e.g. "The request was granted
        # by (Record 8)", a request to extend speaking time) is not a vote on
        # the bill, even when it passed.
        motion_text = mv.motion_text or "other"

        v = VoteEvent(
            chamber=chamber,
            start_date=None,
            motion_text=motion_text,
            result="pass" if mv.passed else "fail",
            classification=identify_classification(motion_text),
            legislative_session=session,
            bill=mv.bill_id,
            bill_chamber=mv.chamber,
        )
        claimed_paragraphs.add(key)

        v.set_count("yes", mv.yeas or 0)
        v.set_count("no", mv.nays or 0)
        v.set_count("not voting", mv.present or 0)

        member_votes = roll.votes
        v.set_count("absent", len(member_votes["absent"]))
        v.set_count("excused", len(member_votes["excused"]))

        for each in member_votes["yeas"]:
            each = clean_vote_name(each, speaker)
            v.yes(each)
        for each in member_votes["nays"]:
            each = clean_vote_name(each, speaker)
            v.no(each)
        for each in member_votes["present"]:
            each = clean_vote_name(each, speaker)
            v.vote("not voting", each)
        for each in member_votes["absent"]:
            each = clean_vote_name(each, speaker)
            v.vote("absent", each)
        for each in member_votes["excused"]:
            each = clean_vote_name(each, speaker)
            v.vote("excused", each)

        yield v


def senate_roll_call(root):
    # The day's opening roll call, e.g.
    #   The roll was called and the following Senators were present: Alvarado, ...
    #   Absent-excused: West.
    roll_call = root.xpath(
        '//div[@class = "textpara"][contains(., "following Senators were present")]'
    )
    if not roll_call:
        return []
    members = names(roll_call[0])
    el = next_tag(roll_call[0])
    while el is not None and (el.text or "").startswith("Absent"):
        members.extend(names(el))
        el = next_tag(el)
    return members


def fill_implied_yeas(vote, members):
    # Senate journals name only the members who didn't vote yea; every
    # other senator on the day's roll call voted yea
    if any(v["option"] == "yes" for v in vote.votes):
        return
    yeas = next(c["value"] for c in vote.counts if c["option"] == "yes")
    listed = {v["voter_name"] for v in vote.votes}
    implied = [m for m in members if m not in listed]
    if yeas and listed <= set(members) and len(implied) == yeas:
        for name in implied:
            vote.yes(name)


def clean_vote_name(name, speaker=None):
    # Removes extra text like Committee Meeting —  and Excused —
    if " — " in name:
        name = " ".join(name.split(" — ")[1:])
    # "(C)" marks whoever is in the chair, usually "Mr. Speaker(C)"
    name = name.replace("(C)", "")
    if name in ("Mr. Speaker", "Mr Speaker"):
        name = speaker or name
    return name


def viva_voce_votes(root, session, chamber, claimed_paragraphs):
    vote_elements = root.xpath('//div[starts-with(., "All Members are deemed")]')
    maybe_votes = [MaybeViva(el) for el in vote_elements]

    for mv in maybe_votes:
        if not mv.is_valid:
            continue

        key = paragraph_key(mv.el)
        if key in claimed_paragraphs:
            continue

        if mv.motion_text:
            motion_text = mv.motion_text
        elif mv.passed:
            motion_text = "passage"
        else:
            motion_text = "other"

        v = VoteEvent(
            chamber=chamber,
            start_date=None,
            motion_text=motion_text,
            result="pass" if mv.passed else "fail",
            classification=identify_classification(motion_text),
            legislative_session=session,
            bill=mv.bill_id,
            bill_chamber=mv.chamber,
        )
        claimed_paragraphs.add(key)

        v.set_count("yes", 0)
        v.set_count("no", 0)
        v.set_count("absent", 0)
        v.set_count("not voting", 0)

        yield v


def get_journal_session_url_file_part(session, chamber):
    if "R" not in session and len(session) == 3:
        # seems URL is different for special sessions, at least for 88/89
        if chamber == "upper":
            # senate, for ex: 89S1 - eg /SJRNL/891/HTML/89S1SJ08-08-F.HTM
            session = "%sS%s" % (session[0:2], session[2:])
        else:
            # house, for ex: 89C1 - eg /HJRNL/891/HTML/89C1DAY01FINAL.HTM
            session = "%sC%s" % (session[0:2], session[2:])

    return session


def get_journal_date_range(session_start_date, today, session_end_date=None):
    """
    Return the (first, last) calendar days to check for journals, or None if
    the session has not started yet.

    Journals are checked from the session start date (or Jan 1 if unknown)
    through today, or through Dec 31 of the session's year for a session that
    began in an earlier year, and never more than a week past the session's
    end date (the week is in case that date is a little early).
    """
    today = datetime.datetime(today.year, today.month, today.day)
    if session_end_date:
        end = datetime.datetime.strptime(session_end_date, "%Y-%m-%d")
        today = min(today, end + datetime.timedelta(days=7))
    if not session_start_date:
        return datetime.datetime(today.year, 1, 1), today

    start = datetime.datetime.strptime(session_start_date, "%Y-%m-%d")
    if start > today:
        # e.g. a regular session marked active for pre-filing before it
        # convenes: there are no journals to find yet
        return None
    if start.year < today.year:
        return start, datetime.datetime(start.year, 12, 31)
    return start, today


class TXVoteScraper(Scraper):
    def scrape(self, session=None, chamber=None, url_match=None):
        self._seen_vote_keys = set()
        self._senate_members = []

        if session == "821":
            self.warning("no journals for session 821")
            return

        if len(session) == 2:
            session = "%sR" % session

        chambers = [chamber] if chamber else ["upper", "lower"]

        # go through every day of the session up to today
        # (or end of the year of the session, if prior year)
        # and see if there were any journals that day
        session_start_date = self.get_session_date_string(session, "start_date")
        date_range = get_journal_date_range(
            session_start_date,
            datetime.datetime.today(),
            self.get_session_date_string(session, "end_date"),
        )
        if date_range is None:
            raise EmptyScrape(
                f"Session {session} starts {session_start_date}; no journals yet"
            )
        journal_day, today = date_range
        day_num = 1
        urls_scraped = []
        urls_failed_on_exception = []
        while journal_day <= today:
            if "lower" in chambers:
                journal_root = (
                    "https://journals.house.texas.gov/HJRNL/%s/HTML/" % session
                )
                session_url_part = get_journal_session_url_file_part(session, "lower")
                journal_url = (
                    journal_root
                    + session_url_part
                    + "DAY"
                    + str(day_num).zfill(2)
                    + "FINAL.HTM"
                )
                if url_match is None or url_match.lower() in journal_url.lower():
                    try:
                        resp = self.get(journal_url)
                    except scrapelib.HTTPError:
                        urls_failed_on_exception.append(journal_url)
                        pass
                    else:
                        urls_scraped.append(journal_url)
                        yield from self.scrape_journal(
                            journal_url, resp.text, "lower", session, session_url_part
                        )

                # Check if this "legislative day" has a Continuing journal entry
                # a "Cont" entry can occur the next actual calendar day
                continuing_url = journal_url.replace("FINAL", "CFINAL")
                if url_match is None or url_match.lower() in continuing_url.lower():
                    try:
                        resp = self.get(continuing_url)
                    except scrapelib.HTTPError:
                        urls_failed_on_exception.append(continuing_url)
                        pass
                    else:
                        urls_scraped.append(continuing_url)
                        yield from self.scrape_journal(
                            continuing_url,
                            resp.text,
                            "lower",
                            session,
                            session_url_part,
                        )

            if "upper" in chambers:
                journal_root = (
                    "https://journals.senate.texas.gov/SJRNL/%s/HTML/" % session
                )
                session_url_part = get_journal_session_url_file_part(session, "upper")
                journal_url = journal_root + "%sSJ%s-%s-F.HTM" % (
                    session_url_part,
                    str(journal_day.month).zfill(2),
                    str(journal_day.day).zfill(2),
                )
                if url_match is None or url_match.lower() in journal_url.lower():
                    try:
                        resp = self.get(journal_url)
                    except scrapelib.HTTPError:
                        urls_failed_on_exception.append(journal_url)
                        pass
                    else:
                        urls_scraped.append(journal_url)
                        yield from self.scrape_journal(
                            journal_url, resp.text, "upper", session, session_url_part
                        )

                # Check if this "legislative day" has a Continuing journal entry
                # a "Cont" entry can occur the next actual calendar day
                continuing_url = journal_url.replace("F.", "F1.")
                if url_match is None or url_match.lower() in continuing_url.lower():
                    try:
                        resp = self.get(continuing_url)
                    except scrapelib.HTTPError:
                        urls_failed_on_exception.append(continuing_url)
                        pass
                    else:
                        urls_scraped.append(continuing_url)
                        yield from self.scrape_journal(
                            continuing_url,
                            resp.text,
                            "upper",
                            session,
                            session_url_part,
                        )

            journal_day += datetime.timedelta(days=1)
            day_num += 1

        urls_tried = "\n".join(urls_scraped)
        urls_failed_on_exception = "\n".join(urls_failed_on_exception)
        # log out URLs that were either scraped or failed out (ignored)
        # useful if you want to ensure a certain URL is getting tried
        self.logger.debug(f"Scraped urls: {urls_tried}")
        self.logger.debug(f"Failed urls: {urls_failed_on_exception}")

    def scrape_journal(self, url, page, chamber, session, session_url_filename_part):
        root = lxml.html.fromstring(page)
        clean_journal(root, self.logger)

        if chamber == "lower":
            div = root.xpath("//div[@class = 'textpara']")[0]
            date_str = " ".join(div.text.split()[-4:]).strip()
            date = datetime.datetime.strptime(date_str, "%A, %B %d, %Y").date()
        else:
            session_start_date = self.get_session_date_string(session, "start_date")
            year = datetime.datetime.strptime(session_start_date, "%Y-%m-%d").year
            if year is None:
                return
            fname = os.path.split(urlparse.urlparse(url).path)[-1]
            date_str = (
                re.match(
                    r"%sSJ(\d\d-\d\d).*\.HTM" % session_url_filename_part, fname
                ).group(1)
                + " %s" % year
            )
            date = datetime.datetime.strptime(date_str, "%m-%d %Y").date()

        if chamber == "upper":
            # a day continued after recess has no roll call of its own
            self._senate_members = senate_roll_call(root) or self._senate_members
        for vote in votes(root, session, chamber, self.house_speaker(session)):
            if chamber == "upper" and self._senate_members:
                fill_implied_yeas(vote, self._senate_members)
            vote.start_date = date
            vote.add_source(url)

            # A content-based key: the same vote can be described by two
            # journal paragraphs (or appear in overlapping journal parts),
            # and should produce a single VoteEvent. Two votes with the
            # same counts on the same bill and day are kept when their
            # motions differ (e.g. rule suspension then final passage).
            vote.dedupe_key = self.build_vote_dedupe_key(vote, chamber)
            if vote.dedupe_key in self._seen_vote_keys:
                self.logger.debug(f"Skipping duplicate vote: {vote.dedupe_key}")
                continue
            self._seen_vote_keys.add(vote.dedupe_key)
            yield vote

    @staticmethod
    def build_vote_dedupe_key(vote, chamber) -> str:
        counts = ",".join(
            "{}:{}".format(count["option"], count["value"])
            for count in sorted(vote.counts, key=lambda count: count["option"])
            # a repeated description of a vote may list no absentees
            if count["option"] != "absent"
        )
        return "#".join(
            [
                vote.bill or "",
                chamber,
                str(vote.start_date),
                vote.motion_text or "",
                counts,
            ]
        )

    def house_speaker(self, session):
        return next(
            (
                s.get("extras", {}).get("house_speaker")
                for s in self.jurisdiction.legislative_sessions
                if s["identifier"] in (session, session.strip("R"))
            ),
            None,
        )

    def get_session_date_string(self, session, field) -> str:
        session_instance = next(
            (
                s
                for s in self.jurisdiction.legislative_sessions
                if s["identifier"] == session or s["identifier"] == session.strip("R")
            ),
            None,
        )

        if session_instance is None:
            self.warning("Session metadata could not be found for %s", session)
            return None

        return session_instance.get(field)
