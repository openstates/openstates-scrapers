import re
import datetime
import functools
import zoneinfo
import urllib.parse
import lxml.html
from collections import defaultdict
from io import BytesIO

from openstates.scrape import Scraper, Bill, VoteEvent as Vote

from utils import LXMLMixin, SSLRetryMixin

import fitz
import requests
import scrapelib
from urllib3.exceptions import InsecureRequestWarning


requests.packages.urllib3.disable_warnings(InsecureRequestWarning)

# Base URL for the details of a given bill.
BILL_DETAIL_URL_BASE = "https://www.revisor.mn.gov/bills/"
BILL_DETAIL_URL = "https://www.revisor.mn.gov/bills/bill.php?b=%s&f=%s&ssn=0&y=%s"

# The versions of a bill use a different base URL.
VERSION_URL_BASE = "https://www.revisor.mn.gov/bills/"
VERSION_URL = (
    "https://www.revisor.mn.gov/bin/getbill.php"
    "?session_year=%s&session_number=%s&number=%s&version=list"
)

# Search URL
BILL_SEARCH_URL = (
    "https://www.revisor.mn.gov/bills/"
    "status_result.php?body=%s&session=%s&bill=%s-%s"
    "&bill_type=%s&submit_bill=GO"
)

# https://www.revisor.mn.gov/bills/status_search.php?body=House
# select[name="session"] values
SITE_IDS = {
    "2009-2010": "0862009",
    "2010 1st Special Session": "1862010",
    "2010 2nd Special Session": "2862010",
    "2011-2012": "0872011",
    "2011s1": "1872011",
    "2012s1": "1872012",
    "2013-2014": "0882013",
    "2013s1": "1882013",
    "2015-2016": "0892015",
    "2015s1": "1892015",
    "2017-2018": "0902017",
    "2017s1": "1902017",
    "2019-2020": "0912019",
    "2019s1": "1912019",
    "2020s1": "1912020",
    "2020s2": "2912020",
    "2020s3": "3912020",
    "2020s4": "4912020",
    "2020s5": "5912020",
    "2020s6": "6912020",
    "2020s7": "7912020",
    "2021-2022": "0922021",
    "2021s1": "1922021",
    "2023-2024": "0932023",
    "2025-2026": "0942025",
    "2025s1": "1942025",
}

# house.mn.gov SessionKey values, used to look up House roll calls
HOUSE_VOTE_SESSION_KEYS = {
    "2019-2020": "249",
    "2020s1": "252",
    "2020s2": "253",
    "2020s3": "254",
    "2020s4": "255",
    "2020s5": "256",
    "2020s6": "258",
    "2020s7": "259",
    "2021-2022": "257",
    "2023-2024": "300",
    "2025-2026": "302",
    "2025s1": "304",
}

bill_link_number_re = re.compile(r"([A-Z]+)0*([1-9]+[0-9]*)")

version_date_re = re.compile(r"Posted on\s+(.+)")


def ensure_url_fully_qualified(url):
    if "http" not in url:
        url = "https://www.senate.mn" + url
    return url


class MNBillScraper(SSLRetryMixin, Scraper, LXMLMixin):
    # For testing purposes, this will do a lite version of things.  If
    # testing_bills is set, only these bills will be scraped.  Use SF0077
    testing = False
    testing_bills = ["SR83"]
    testing_year = "2025"

    # Regular expressions to match category of actions
    _categorizers = (
        ("Introduced", "introduction"),
        (
            "Introduction and first reading, referred to",
            ["introduction", "referral-committee"],
        ),
        (
            "Committee report, to pass as amended and re-refer to",
            ["referral-committee"],
        ),
        ("Introduction and first reading", "introduction"),
        ("Resolution introduced, referred to", "referral-committee"),
        ("Referred (by Chair )?to", "referral-committee"),
        ("Second reading", "reading-2"),
        (
            "Comm(ittee)? report: (T|t)o pass( as amended)? and re-refer(red)? to",
            ["committee-passage", "referral-committee"],
        ),
        ("Comm(ittee)? report: (T|t)o pass( as amended)?", "committee-passage"),
        ("Comm(ittee)? report, to adopt", "committee-passage"),
        ("Third reading Passed", "passage"),
        ("Bill was passed", "passage"),
        ("Third reading", "reading-3"),
        ("Governor('s action)? (A|a)pproval", "executive-signature"),
        (".+? (V|v)eto", "executive-veto"),
        ("Presented to Governor", "executive-receipt"),
        ("Amended", "amendment-passage"),
        ("Amendments offered", "amendment-introduction"),
        (" repassed ", "passage"),
        ("Resolution was adopted", "passage"),
        ("(?i)^Adopted", "passage"),
        (" re-referred ", "referral-committee"),
        ("Received from", "receipt"),
    )

    def scrape(
        self,
        session=None,
        chamber=None,
        bill_type=None,
        bill_num_start=None,
        bill_num_end=None,
        bill_has_action_since=None,
    ):
        """
        Scrape all bills for a given chamber and a given session.

        This method uses the legislature's search page to collect all the bills
        for a given chamber and session.

        :param session: Legislative session identifier (e.g. "2025-2026", "2025s1").
            Defaults to the current session if not provided.
        :param chamber: "upper" (Senate) or "lower" (House). Scrapes both chambers
            if not provided.
        :param bill_type: Limit scraping to a single bill type: "bill", "concurrent",
            or "resolution". Scrapes all three types if not provided.
        :param bill_num_start: First bill number to include (inclusive). Defaults in logic to 1.
            Useful for partial scrapes or resuming interrupted runs.
        :param bill_num_end: Last bill number to include (exclusive). Defaults in logic to 10000.
            Useful for partial scrapes or resuming interrupted runs.
        :param bill_has_action_since: If provided, only bills with a last-action date on or
            after this date are scraped. Format: "today" or "YYYY-MM-DD" (e.g. "2026-01-01").
        """
        # If testing, print a message
        if self.is_testing():
            self.debug("TESTING...")

        # SSL broken as of Jan 2020
        self.verify = False

        self._house_vote_bills = self.house_vote_bills(session)

        chambers = [chamber] if chamber else ["upper", "lower"]
        for chamber in chambers:
            # If testing and certain bills to test, only test those
            if self.is_testing() and len(self.testing_bills) > 0:
                # Get bill topics for matching later
                self.get_bill_topics(chamber, session)
                for b in self.testing_bills:
                    bill_url = BILL_DETAIL_URL % (
                        self.search_chamber(chamber),
                        b,
                        self.testing_year,
                    )
                    version_url = VERSION_URL % (
                        self.search_session(session)[-4:],
                        self.search_session(session)[0],
                        b,
                    )
                    yield self.get_bill_info(chamber, session, bill_url, version_url)
                return
            else:
                # Find list of all bills
                bills = self.get_full_bill_list(
                    chamber,
                    session,
                    bill_type,
                    bill_num_start,
                    bill_num_end,
                    bill_has_action_since,
                )

                # Get bill topics for matching later, ONLY if we have bills to match them to
                if len(bills) > 0:
                    self.get_bill_topics(chamber, session)

                # Get each bill
                for b in bills:
                    yield self.get_bill_info(
                        chamber, session, b["bill_url"], b["version_url"]
                    )

    def get_full_bill_list(
        self,
        chamber,
        session,
        bill_type=None,
        bill_num_start=None,
        bill_num_end=None,
        bill_has_action_since=None,
    ):
        """
        Uses the legislator search to get a full list of bills.  Search page
        returns a maximum of 500 results.

        :param chamber: "upper" (Senate) or "lower" (House).
        :param session: Legislative session identifier (e.g. "2025-2026", "2025s1").
        :param bill_type: Limit results to a single bill type: "bill", "concurrent",
            or "resolution". Fetches all three types if not provided.
        :param bill_num_start: First bill number in the range to fetch (inclusive).
            Defaults in logic to 1.
        :param bill_num_end: Last bill number in the range to fetch (exclusive).
            Defaults in logic to 10000. When both ``bill_num_start`` and ``bill_num_end`` are
            given, the search stride is capped to the size of that range.
        :param bill_has_action_since: If provided, skip any bill whose last-action date is
            before this date. Format: "today" or "YYYY-MM-DD" (e.g. "2026-01-01").
        :returns: List of dicts, each with ``bill_url`` and ``version_url`` keys.
        """
        search_chamber = self.search_chamber(chamber)
        search_session = self.search_session(session)
        total_rows = list()
        bills = []
        stride = 500

        if bill_num_start is None:
            bill_num_start = 1
        else:
            bill_num_start = int(bill_num_start)

        # If testing, only do a few
        if self.is_testing():
            bill_num_start = 1
            bill_num_end = 300
        elif bill_num_start and bill_num_end:
            bill_num_end = int(bill_num_end)
            total_num = bill_num_end - bill_num_start
            if total_num < stride:
                stride = total_num
        elif bill_num_end is None:
            bill_num_end = 10000
        else:
            bill_num_end = int(bill_num_end)

        if bill_type is None:
            bill_types = ["bill", "concurrent", "resolution"]
        else:
            bill_types = [bill_type]

        if bill_has_action_since is not None:
            if bill_has_action_since == "today":
                # special case value, we translate this to today's date
                action_since_date = datetime.datetime.now(
                    zoneinfo.ZoneInfo("America/Chicago")
                ).date()
            else:
                action_since_date = datetime.date.fromisoformat(bill_has_action_since)
            self.logger.info(
                f"Scraping only bills with action equal to or greater than {action_since_date}"
            )
        else:
            action_since_date = None

        # Get total list of rows
        for current_bill_type in bill_types:
            for start in range(bill_num_start, bill_num_end, stride):
                # body: "House" or "Senate"
                # session: legislative session id
                # bill: Range start-end (e.g. 1-10), inclusive. The search caps at
                # 500 rows sorted high to low, so a 501-wide range drops its first bill
                url = BILL_SEARCH_URL % (
                    search_chamber,
                    search_session,
                    start,
                    start + stride - 1,
                    current_bill_type,
                )
                # Parse HTML
                html = self.get(url, verify=False).text
                doc = lxml.html.fromstring(html)

                # get table containing bills
                rows = doc.xpath('//table[contains(@class,"table")]/tbody/tr')
                total_rows.extend(rows)
                # Out of rows
                if len(rows) == 0:
                    self.debug("Total Bills Found: %d" % len(total_rows))
                    break

        # Go through each row found
        for row in total_rows:
            bill = {}

            # Fourth column: bill last action date — filter if bill_has_action_since is set
            if action_since_date is not None:
                bill_last_action_string = row.xpath("td[4]/a/text()")
                if bill_last_action_string:
                    bill_last_action_date = self.parse_dates(bill_last_action_string[0])
                    if bill_last_action_date < action_since_date:
                        continue

            # Second column: status link
            bill_details_link = row.xpath("td[2]/a")[0]
            bill["bill_url"] = urllib.parse.urljoin(
                BILL_DETAIL_URL_BASE, bill_details_link.get("href")
            )

            # Version link sometimes goes to wrong place, forge it
            # strip leading zeroes from bill number, because that can cause 404s
            bill["version_url"] = VERSION_URL % (
                search_session[-4:],
                search_session[0],
                re.sub(
                    r"([a-zA-Z]+)(0+)([1-9]+)",
                    r"\1\3",
                    bill_details_link.text_content(),
                ),  # SF0120 => SF120
            )

            bills.append(bill)

        return bills

    def get_bill_info(self, chamber, session, bill_detail_url, version_list_url):
        """
        Extracts all the requested info for a given bill.

        Calls the parent's methods to enter the results into JSON files.
        """
        chamber = "lower" if chamber.lower() == "house" else chamber
        chamber = "upper" if chamber.lower() == "senate" else chamber

        # Get html and parse
        doc = self.lxmlize(bill_detail_url, verify=False)

        # Check if bill hasn't been transmitted to the other chamber yet
        transmit_check = self.get_node(
            doc, '//h1[text()[contains(.,"Bills")]]/following-sibling::ul/li/text()'
        )
        if (
            transmit_check is not None
            and "has not been transmitted" in transmit_check.strip()
        ):
            self.logger.debug(
                "Bill has not been transmitted to other chamber "
                "... skipping {0}".format(bill_detail_url)
            )
            return

        # Get the basic parts of the bill
        bill_id = self.get_node(
            doc, '//h1[contains(@class,"card-title float-left mr-4")]/text()'
        )
        self.logger.debug(bill_id)
        bill_title_text = self.get_node(
            doc, '//h2[text()[contains(.,"Description")]]/following-sibling::p/text()'
        )
        if bill_title_text is not None:
            bill_title = bill_title_text.strip()
        else:
            long_desc_url = self.get_node(
                doc, '//a[text()[contains(.,"Long Description")]]/@href'
            )
            long_desc_page = self.lxmlize(long_desc_url, verify=False)
            long_desc_text = self.get_node(
                long_desc_page, "//h1/following-sibling::p/text()"
            )
            if long_desc_text is not None:
                bill_title = long_desc_text.strip()
            else:
                bill_title = "No title found."
                self.logger.warning("No title found for {}.".format(bill_id))
        self.logger.debug(bill_title)
        bill_type = {"F": "bill", "R": "resolution", "C": "concurrent resolution"}[
            bill_id[1].upper()
        ]

        bill = Bill(
            bill_id,
            legislative_session=session,
            chamber=chamber,
            title=bill_title,
            classification=bill_type,
        )

        # Add source
        bill.add_source(bill_detail_url)

        for subject in self._subject_mapping[bill_id]:
            bill.add_subject(subject)

        bill = self.extract_companion(bill, doc, session)

        # Grab sponsors
        bill = self.extract_sponsors(bill, doc, chamber)

        # Add Actions performed on the bill.
        bill, votes = self.extract_actions(bill, doc)

        bill = self.extract_versions(bill, doc)

        bill = self.extract_citations(bill, doc)

        for vote in votes:
            yield vote

        if bill.identifier in self._house_vote_bills:
            yield from self.scrape_votes(
                session, bill.identifier, self._house_vote_bills[bill.identifier]
            )

        yield bill

    def get_bill_topics(self, chamber, session):
        """
        Uses the leg search to map topics to bills.
        """
        search_chamber = {"lower": "House", "upper": "Senate"}[chamber]
        search_session = self.search_session(session)
        self._subject_mapping = defaultdict(list)

        url = "%sstatus_search.php?body=%s&search=topic&session=%s" % (
            BILL_DETAIL_URL_BASE,
            search_chamber,
            search_session,
        )
        topic_list_result = self.get(url, verify=False)
        html = topic_list_result.text
        doc = lxml.html.fromstring(html)

        # For testing purposes, we don't really care about getting
        # all the topics, just a few
        if self.is_testing():
            option_set = doc.xpath('//select[@name="topic[]"]/option')[0:5]
        else:
            option_set = doc.xpath('//select[@name="topic[]"]/option')[0:]

        for option in option_set:
            # Subjects look like "Name of Subject (##)" -- split off the #
            subject = option.text.rsplit(" (")[0]
            value = option.get("value")
            opt_url = (
                "%sstatus_result.php?body=%s&search=topic&session=%s"
                "&topic[]=%s&submit_topic=GO"
                % (BILL_DETAIL_URL_BASE, search_chamber, search_session, value)
            )
            response = self.get(opt_url, verify=False)
            opt_html = response.text
            opt_doc = lxml.html.fromstring(opt_html)
            for bill in opt_doc.xpath("//table/tbody/tr/td[2]/a/text()"):
                bill = self.make_bill_id(bill)
                self._subject_mapping[bill].append(subject)

    # if a date isn't found in the actions table,
    # check the action text itself
    def parse_inline_action_date(self, text):
        inline_date = re.findall(r"\d{2}/\d{2}/\d+", text, re.MULTILINE)
        if inline_date:
            return inline_date[0]
        return False

    # action date formats are inconsistent
    def parse_dates(self, datestr):
        # Fixing a typo in source data on following URL
        # https://www.revisor.mn.gov/bills/bill.php?b=House&f=HF2184&ssn=0&y=2025
        datestr = (
            datestr.replace("/225", "/2025")
            .replace("/226", "/2026")
            .replace("05/272026", "05/27/2026")
        )
        date_formats = ["%m/%d/%Y", "%m/%d/%y"]
        for fmt in date_formats:
            try:
                return datetime.datetime.strptime(datestr, fmt).date()
            except ValueError:
                pass

        raise ValueError("'%s' is not a recognized date/time" % datestr)

    def extract_actions(self, bill, doc):
        """
        Extract the actions taken on a bill.
        A bill can have actions taken from either chamber.  The current
        chamber's actions will be the first table of actions. The other
        chamber's actions will be in the second table.
        """
        votes = []
        bill_actions = []
        for chamber in ["house", "senate"]:
            tables = doc.cssselect(f".{chamber} table.actions")
            current_chamber_type = "upper" if chamber == "senate" else "lower"
            if len(tables) > 0:
                chamber_actions, chamber_votes = self.process_actions_table(
                    bill, tables[0], current_chamber_type
                )
                bill_actions = bill_actions + chamber_actions
                votes = votes + chamber_votes

        # action_tables = doc.xpath('//table[contains(@class,"actions")]')

        # Add actions to bill
        for action in bill_actions:
            act = bill.add_action(
                action["action_text"],
                action["action_date"],
                chamber=action["action_chamber"],
                classification=action["action_type"],
            )

            if "committees" in action:
                committee = action["committees"]
                act.add_related_entity(committee, "organization")

        return bill, votes

    def process_actions_table(self, bill: Bill, cur_table, current_chamber):
        votes = list()
        pages = list()
        bill_actions = list()
        for row in cur_table.xpath(".//tr"):
            bill_action = dict()

            # Split up columns
            date_col, the_rest = row.xpath("td")

            # The second column can hold a link to full text
            # and pages (what should be in another column),
            # but also links to committee elements or other spanned
            # content.
            action_date = date_col.text_content().strip()
            action_text = row.xpath("td[2]/div/div")[0].text_content().strip()
            # Remove large whitespace blocks
            action_text = re.sub(r"\s+", " ", action_text)

            committee = the_rest.xpath("a[contains(@href,'committee')]/text()")
            extra = "".join(the_rest.xpath("span[not(@style)]/text() | a/text()"))
            # skip non-actions (don't have date)
            if action_text in ("Chapter number", "See also", "See"):
                continue
            if action_date:
                action_date = self.parse_dates(action_date)
            else:
                inline_date = self.parse_inline_action_date(action_text)
                if inline_date:
                    action_date = self.parse_dates(inline_date)
                else:
                    self.warning("ACTION without date: %s" % action_text)
                    continue

            # categorize actions
            action_type = None
            for pattern, atype in self._categorizers:
                if re.match(pattern, action_text):
                    action_type = atype
                    if "referral-committee" in action_type and len(committee) > 0:
                        bill_action["committees"] = committee[0]
                    break

            # Resolutions read just "Introduction" in the Senate and "Resolution
            # introduced, referred to" in the House. A concurrent resolution gets
            # one in each chamber, so only tag the chamber it started in.
            if re.match("Introduction$|Resolution introduced", action_text) and (
                bill.identifier[0] == ("S" if current_chamber == "upper" else "H")
            ):
                action_type = ["introduction"] + ([action_type] if action_type else [])

            if extra:
                action_text += " " + extra
            bill_action["action_text"] = action_text
            if isinstance(action_type, list):
                for atype in action_type:
                    if atype is not None and (
                        atype.startswith("governor")
                        or atype.startswith("executive")
                        or atype.startswith("became")
                    ):
                        bill_action["action_chamber"] = "executive"
                        break
                else:
                    bill_action["action_chamber"] = current_chamber
            else:
                if action_type is not None and (
                    action_type.startswith("governor")
                    or action_type.startswith("executive")
                    or action_type.startswith("became")
                ):
                    bill_action["action_chamber"] = "executive"
                else:
                    bill_action["action_chamber"] = current_chamber
            bill_action["action_date"] = action_date
            bill_action["action_type"] = action_type
            bill_actions.append(bill_action)

            # see if there is a link to a journal page in this action item
            # sometimes a vote has no link, and the relevant page is the previously-mentioned page
            page_links = row.xpath(
                'td//div[contains(@class, "action_item")]//a[contains(@href,"gotopage")]/@href'
            )
            if len(page_links) > 1:
                raise Exception(
                    f"{bill.identifier}: Unexpectedly have multiple page links in a single action"
                )
            elif len(page_links) > 0:
                pages.append(page_links[0])

            # Try to extract vote
            # senate vote only, house votes come from house.mn.gov (scrape_votes)
            if current_chamber == "upper":
                try:
                    vote = self.extract_vote_from_action(
                        bill, bill_action, current_chamber, row, pages
                    )
                except Exception as e:
                    # Senate journal vote links/pages are occasionally malformed
                    # or point at content that doesn't parse as expected. Don't let
                    # one bad vote link take down the whole bill scrape for it.
                    self.warning(
                        f"{bill.identifier}: failed to extract Senate vote from "
                        f"action {bill_action['action_text']!r}: {e}"
                    )
                    vote = None
                if vote:
                    votes.append(vote)

        return bill_actions, votes

    # MN provides data in two parts,
    # the session law (or chaptered law), which makes the list of changes legal until a new code is printed
    # and all the various parts of the code that are getting amended by the given bill.
    def extract_citations(self, bill, bill_doc):
        for link in bill_doc.xpath(
            '//div[contains(string(.), "Session Law Chapter") and a[contains(@href,"/laws")]]/a'
        ):
            cite_url = link.xpath("@href")[0]
            chapter = link.xpath("text()")[0]
            html = self.get(cite_url, verify=False).text
            doc = lxml.html.fromstring(html)

            title = doc.xpath(
                "string(//div[contains(@class,'col-12 col-md-8')]/h1)"
            ).strip()
            bill.add_citation(
                title,
                f"Chapter {chapter}",
                citation_type="chapter",
                url=cite_url,
            )

            amends = self.get_nodes(
                doc,
                "//h1[contains(@class,'bill_sec_header') and contains(text(),'is amended')]",
            )
            for amend in amends:
                full_cite = amend.xpath("text()")[0]
                cite_parts = full_cite.split(",")
                bill.add_citation(
                    cite_parts[0].strip(),
                    "".join(cite_parts[1:-1]).strip(),
                    citation_type="final",
                    url=cite_url,
                )
        return bill

    def extract_companion(self, bill, doc, session):
        companion = doc.xpath(
            "//div[contains(text(), 'Companion:') and not(contains(text(), 'None'))]/a[1]"
        )

        if not companion:
            return bill

        bill_id = self.make_bill_id(companion[0].xpath("text()")[0])
        if companion:
            bill.add_related_bill(
                identifier=bill_id,
                legislative_session=session,
                relation_type="companion",
            )
        return bill

    def extract_sponsors(self, bill, doc, chamber):
        """
        Extracts sponsors from bill page.
        """
        sponsors = doc.xpath('//div[@class="author"]/ul/li/a/text()')
        for index, sponsor in enumerate(sponsors):
            if index == 0:
                sponsor_type = "primary"
                is_primary = True
            else:
                sponsor_type = "cosponsor"
                is_primary = False

            sponsor_name = sponsor.strip()
            bill.add_sponsorship(
                sponsor_name,
                classification=sponsor_type,
                entity_type="person",
                primary=is_primary,
            )

        return bill

    # Senate Resolution text server is throwing weird HTTP errors at urls like:
    # https://www.revisor.mn.gov/bills/text.php?number=SC9&version=latest&session=ls93&session_year=2024&session_number=0
    # that url normally just does a redirect to another url, anyway
    # so this func rewrites to the final URL that a normal browser arrives at
    def rewrite_senate_resolution_url(self, url):
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        # check that we have expected params in the incoming URL
        if not all(
            k in params for k in ("session", "number", "session_number", "session_year")
        ):
            self.logger.error(
                f"Tried to rewrite senate URL but missing expected params in {url}"
            )
            return url

        bill_num_parts = re.search(r"([A-Z]+)([0-9]+)", params["number"][0])
        new_url_base = "https://www.senate.mn/resolutions/display_resolution.html?"
        new_params = {
            "ls": params["session"][0].replace("ls", ""),
            "bill_type": bill_num_parts[1],
            "bill_number": bill_num_parts[2],
            "ss_number": params["session_number"][0],
            "ss_year": params["session_year"][0],
        }
        new_query = "&".join([f"{key}={new_params[key]}" for key in new_params])
        new_url = f"{new_url_base}{new_query}"
        return new_url

    def extract_versions(self, bill, doc):
        # Get all versions of the bill.
        version_rows = doc.xpath("//div[@id='versions']/table//tr[td]")

        # If there is NOT a 'Version List' expander to show versions table,
        #  this gets versions from link on page that follows the label
        #  "Current bill text:"
        if not version_rows:
            current = doc.xpath("//div[contains(text(), 'Current bill text')]/a[1]")[0]
            current_html_url = current.xpath("@href")[0]
            # if senate resolution, rewrite URL to avoid weird HTTP server errros
            if "https://www.revisor.mn.gov/bills/text.php" in current_html_url and (
                "sc" in bill.identifier.lower() or "sr" in bill.identifier.lower()
            ):
                current_html_url = self.rewrite_senate_resolution_url(current_html_url)
            # like the old bare requests.get, still parse whatever an error page returns
            try:
                current_response = self.get(current_html_url, verify=False)
            except scrapelib.HTTPError as e:
                current_response = e.response
            current_content = lxml.html.fromstring(current_response.content)

            other_page_version_rows = current_content.xpath(
                "//div[@id='versions']/table/tbody/tr"
            )

            for version_row in other_page_version_rows:
                # Should be two links in the first TD, text of first one is version name
                vers_title = version_row.xpath(".//td[1]/a/text()")[0]
                vers_posted_on = version_row.xpath(".//td[2]/text()")[0]
                date_match = version_date_re.search(vers_posted_on)
                raw_date = date_match[1]
                vers_day = datetime.datetime.strptime(raw_date, "%m/%d/%Y").date()

                href = version_row.xpath(".//td[1]/a/@href")[0]

                vers_html_url = href
                vers_html_url = ensure_url_fully_qualified(vers_html_url)
                vers_pdf_url = f"{vers_html_url}pdf/"

                bill.add_version_link(
                    vers_title,
                    vers_html_url,
                    date=vers_day,
                    media_type="text/html",
                    on_duplicate="ignore",
                )
                bill.add_version_link(
                    vers_title,
                    vers_pdf_url,
                    date=vers_day,
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )

        # Otherwise if there IS a 'Version List' to show versions table
        for row in version_rows:
            html_link = row.xpath("td[1]/a")[0]
            version_title = html_link.text_content().strip().replace("  ", " ")
            # 'Posted on <date>' can be in td[2] or td[3]
            version_day = row.xpath(".//td[contains(text(),'Posted')]/text()")[
                0
            ].strip()
            version_day = version_day.replace("Posted on", "").strip()
            version_day = datetime.datetime.strptime(version_day, "%m/%d/%Y").date()
            html_url = html_link.xpath("@href")[0]
            bill.add_version_link(
                version_title,
                html_url,
                date=version_day,
                media_type="text/html",
                on_duplicate="ignore",
            )
            if row.xpath("td[2]/a[@aria-label='PDF document']"):
                pdf_url = row.xpath("td[2]/a[@aria-label='PDF document']/@href")[0]
                bill.add_version_link(
                    version_title,
                    pdf_url,
                    date=version_day,
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )

        return bill

    # one Senate journal PDF (1-2.4MB) holds every roll call of that day
    @functools.cache
    def get_journal_pdf(self, url):
        return self.get(url).content

    @functools.cache
    def get_journal_page(self, number, session):
        return self.get(
            f"https://www.senate.mn/api/journal/gotopage?page={number}&ls={session}"
        ).json()

    def extract_vote_from_action(self, bill, action, chamber, action_row, pages):
        """
        Gets vote data.  For the Senate, we can only get yes and no
        counts, but for the House, we can get details on who voted
        what.
        For only Senate vote.
        For House vote, refer to scrape_votes.
        """
        # Check if there is vote at all
        has_vote = action_row.xpath(
            'td//div[contains(@class, "action_item")][contains(., "vote")]'
        )
        if len(has_vote) > 0:
            vote_element = has_vote[0]
            parts = re.search(
                r"vote:\s+([0-9]*)-([0-9]*)",
                vote_element.text_content(),
                flags=re.M | re.U,
            )
            if parts is not None:
                yeas = int(parts.group(1))
                nays = int(parts.group(2))
                # Check for URL
                vote_date = action["action_date"]
                if not vote_element.xpath(".//a[@href]/@href"):
                    # in this case, use the previous vote url
                    vote_url = pages[-1]
                    self.warning(
                        f"No vote url in the page. trying to use the previous vote url: {vote_url}"
                    )
                    if not vote_url:
                        return None
                else:
                    vote_url = vote_element.xpath(".//a[@href]/@href")[0]

                vote_url_obj = urllib.parse.urlparse(vote_url)
                vote_url_qs = urllib.parse.parse_qs(vote_url_obj.query)
                session = vote_url_qs["session"][0].replace("ls", "")
                number = re.sub("[^0-9]", "", vote_url_qs["number"][0])
                vote_pdf_res = self.get_journal_page(number, session)
                page_number = vote_pdf_res["internal_page"]
                filename = vote_pdf_res["filename"]
                biennium = vote_pdf_res["fileBiennium"]
                pdf_url = f"https://www.senate.mn/journals/{biennium}/{filename}.pdf"

                # Vote found
                vote = Vote(
                    chamber=chamber,
                    start_date=vote_date,
                    motion_text=action["action_text"],
                    result="pass" if yeas > nays else "fail",
                    bill=bill,
                    classification="passage",
                )
                vote.add_source(f"{pdf_url}#{page_number}")
                vote.set_count("yes", yeas)
                vote.set_count("no", nays)

                doc = fitz.open("pdf", BytesIO(self.get_journal_pdf(pdf_url)))

                first_page = max(0, page_number - 2)
                last_page = min(page_number, doc.page_count - 1)

                page = "\n".join(
                    [
                        doc[p].get_text()
                        for p in range(
                            first_page,
                            last_page + 1,
                        )
                        if not doc.is_closed
                    ]
                )
                page = page.replace("\u200b", "")
                yes_voters = []
                no_voters = []

                wait_yes = False
                seen_yes = False
                wait_no = False
                seen_no = False

                for line in page.splitlines():
                    if (
                        re.match(r"^\d+$", line)
                        or "DAY" in line
                        or "SENATE" in line
                        or not line
                    ):
                        continue
                    if seen_yes:
                        if len(line.split(" ")) > 2 or len(yes_voters) == yeas:
                            seen_yes = False
                            wait_no = True
                        else:
                            yes_voters.append(line)
                    if seen_no:
                        if len(line.split(" ")) > 2 or len(no_voters) == nays:
                            seen_no = False
                            break
                        else:
                            no_voters.append(line)

                    if f"yeas {yeas} and nays {nays}" in line:
                        wait_yes = True
                        continue
                    elif yeas == 0 and wait_yes:
                        wait_no = True
                        continue
                    elif "Those who voted in the affirmative were" in line and wait_yes:
                        seen_yes = True
                        continue
                    elif nays == 0 and wait_no:
                        break
                    elif "Those who voted in the negative were" in line and wait_no:
                        seen_no = True
                        continue

                if (len(yes_voters) == yeas) and (len(no_voters) == nays):
                    for line in yes_voters:
                        vote.yes(line)
                    for line in no_voters:
                        vote.no(line)
                else:
                    self.warning(
                        f"{vote.bill_identifier}: Inconsistent between vote number and length of voters: {yeas}: {nays} \n {yes_voters} \n {no_voters}"
                    )
                # # Attach to bill
                return vote

        return None

    # House roll calls come from house.mn.gov and are yielded alongside the
    # Senate votes above, so one import carries both chambers: the vote
    # importer deletes a bill's stored votes that the current import doesn't
    # carry, so importing each chamber separately wipes the other's.
    def house_vote_bills(self, session):
        """Map each bill with House roll calls ("HF 3") to its URL form ("HF0003")."""
        session_internal_id = HOUSE_VOTE_SESSION_KEYS.get(session)
        if not session_internal_id:
            self.warning("no session internal ID recorded for %s", session)
            return {}
        votes_summary_endpoint = "https://www.house.mn.gov/Votes/GetVoteSummary"
        votes = self.post(
            votes_summary_endpoint,
            {
                "SessionKey": session_internal_id,
                "sortOption": "BillNumber",
            },
        ).json()
        # JSON has a Date property that looks like '/Date(-62135575200000)/' - useful?
        bills = {}
        for vote in votes:
            bill_id_with_leading = vote["Number"]
            bill_id_match = bill_link_number_re.search(bill_id_with_leading)
            bill_id = f"{bill_id_match.group(1)} {bill_id_match.group(2)}"
            bills[bill_id] = bill_id_with_leading
        return bills

    def scrape_votes(self, session, bill_id, bill_id_for_url):
        # URL looks like https://www.house.mn.gov/Votes/Details?SessionKey=302&BillNumber=HF0003
        link_url = f"https://www.house.mn.gov/Votes/Details?SessionKey={HOUSE_VOTE_SESSION_KEYS.get(session)}&BillNumber={bill_id_for_url}"
        html = self.get(link_url).text
        doc = lxml.html.fromstring(html)
        for vote_container in doc.xpath('//div[contains(@class, "collapsible-panel")]'):
            # Parse Vote Event metadata
            header_table_cells = vote_container.xpath(
                './/div[contains(@class, "panel-header")]//tbody//td'
            )
            motion_text_line_breaks = header_table_cells[1].xpath("./br")
            motion_text = motion_text_line_breaks[-1].tail
            yes_votes = int(header_table_cells[3].text_content())
            no_votes = int(header_table_cells[4].text_content())

            is_amendment = False
            amendment_br_elems = header_table_cells[2].xpath("./br")
            if len(amendment_br_elems) > 0:
                if amendment_br_elems[0].tail and amendment_br_elems[0].tail.strip():
                    is_amendment = True

            if is_amendment:
                motion_classification = "amendment"
            else:
                motion_classification = "passage"

            date_text = f"{header_table_cells[6].text_content()}"
            date = datetime.datetime.strptime(date_text, "%m/%d/%Y").date()

            if bill_id[0] == "H":
                bill_chamber = "lower"
            elif bill_id[0] == "S":
                bill_chamber = "upper"
            else:
                raise Exception(f"Unexpected bill ID to parse chamber: {bill_id}")

            journal_page_number = header_table_cells[5].xpath("./a")[0].text_content()
            # TODO add source journal URL
            # You can make a POST request to https://www.house.mn.gov/Votes/GetPage
            # to get redirected to the source journal page (HTML) for this vote
            # with values like {PageNumber: "643", SessionKey: 302}

            # several amendment votes can share a date, motion text and even a
            # journal page, so the amendment number (e.g. H0025A5) tells them apart
            amendment_number = (header_table_cells[2].text or "").strip()
            identifier = f"Journal page {journal_page_number}"
            if amendment_number:
                identifier += f", {amendment_number}"

            vote = Vote(
                identifier=identifier,
                chamber="lower",
                start_date=date,
                motion_text=motion_text,
                result="pass" if yes_votes > no_votes else "fail",
                classification=motion_classification,
                legislative_session=session,
                bill=bill_id,
                bill_chamber=bill_chamber,
            )
            vote.set_count("yes", yes_votes)
            vote.set_count("no", no_votes)
            vote.add_source(link_url)
            vote.dedupe_key = (
                f"{session}-{bill_id}-{date_text}-{motion_text}-{journal_page_number}"
            )
            if amendment_number:
                vote.dedupe_key += f"-{amendment_number}"

            # parse individual votes
            # first table is the YES and second table is the NO
            # plenty of "spacer" TDs in here that are just whitespace for no good reason
            content_vote_tables = vote_container.xpath(
                ".//div[contains(@class, 'panel-content')]//table"
            )
            for i, vote_table in enumerate(content_vote_tables):
                content_vote_cells = vote_table.xpath(".//td")
                for content_vote_cell in content_vote_cells:
                    voter = content_vote_cell.text_content()
                    if voter.strip():
                        if i == 0:
                            vote.yes(voter)
                        else:
                            vote.no(voter)

            yield vote

    def make_bill_id(self, bill):
        """
        Given a string, ensure that it is in a consistent format.  Bills
        can be written as HF 123, HF123, or HF0123.

        Historically, HF 123 has been used for top level bill id.
        (HF0123 is a better id and should be considered in the future)
        """
        if bill is None:
            return bill

        return re.sub(r"(\w+?)0*(\d+)", r"\1 \2", bill)

    def chamber_from_bill(self, bill):
        """
        Given a bill id, determine chamber.
        """
        if bill is None:
            return bill

        return "lower" if bill.lower().startswith("hf") else "upper"

    def other_chamber(self, chamber):
        """
        Given a chamber, get the other.
        """
        return "lower" if chamber == "upper" else "upper"

    def search_chamber(self, chamber):
        """
        Given chamber, like lower, make into MN site friendly search chamber.
        """
        return {"lower": "House", "upper": "Senate"}[chamber]

    def search_session(self, session):
        """
        Given session ID, make into MN site friendly search.
        """
        return SITE_IDS[session]

    def is_testing(self):
        """
        Determine if this is test mode.
        """
        return False if self.testing is False or self.testing is None else True
