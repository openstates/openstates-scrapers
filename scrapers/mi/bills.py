import dateutil
import re
import lxml.html
import scrapelib
import collections
import functools
import zlib
from datetime import date, timedelta
from utils.media import get_media_type

from openstates.scrape import Scraper, Bill, VoteEvent

_categorizers = {
    "approved by governor with line item(s) vetoed": "executive-veto-line-item",
    "read a first time": "reading-1",
    "read a second time": "reading-2",
    "read a third time": "reading-3",
    "introduced by": "introduction",
    "passed": "passage",
    "referred to committee": "referral-committee",
    "reported": "committee-passage",
    "received": "introduction",
    "presented to governor": "executive-receipt",
    "presented to the governor": "executive-receipt",
    "approved by governor": "executive-signature",
    "approved by the governor": "executive-signature",
    "adopted": "passage",
    "amendment(s) adopted": "amendment-passage",
    "amendment(s) defeated": "amendment-failure",
    "vetoed by governor": "executive-veto",
}
BASE_URL = "https://legislature.mi.gov"


def categorize_action(action: str) -> str:
    action_lower = action.lower()

    if action_lower.startswith("passed by"):
        return None

    for prefix, atype in _categorizers.items():
        if action_lower.startswith(prefix):
            return atype


def element_text(el) -> str:
    return el.text_content().replace("\xa0", " ").replace("\r\n", " ")


class MIBillScraper(Scraper):
    headers = {}

    # convert from MI's redirector to a bill permalink
    def make_bill_url(self, url: str) -> str:
        match = re.search(r"objectName=([^&]+)", url)
        return f"https://legislature.mi.gov/Bills/Bill?ObjectName={match.group(1)}"

    def scrape(self, session):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/118.0"
        }
        search_url = f"https://legislature.mi.gov/Search/ExecuteSearch?chamber=&docTypesList=HB%2CSB&docTypesList=HR%2CSR&docTypesList=HCR%2CSCR&docTypesList=HJR%2CSJR&sessions={session}&sponsor=&number=&dateFrom=&dateTo=&contentFullText="
        page = self.get(search_url, headers=self.headers, verify=False).content
        page = lxml.html.fromstring(page)
        page.make_links_absolute(search_url)

        # UNCOMMENT TO TEST SINGLE BILL
        # Test one specific bill in scrape only
        # bill id string's numerals must be 0-padded to 4 digits
        # bill_id_to_test = "HB 5150"
        # for link in [
        #     link
        #     for link in page.xpath(
        #         "//div[contains(@class,'tableScrollWrapper')]/table[1]/tbody/tr/td[1]/a"
        #     )
        #     if bill_id_to_test in link.xpath("text()")[0].split(" of ")[0]
        # ]:
        #     bill_url = self.make_bill_url(link.xpath("@href")[0])
        #     bill_id = link.xpath("text()")[0].split(" of ")[0]
        #     yield from self.scrape_bill(session, bill_id, bill_url)

        # The search results can repeat a bill at a pagination boundary. Keep
        # the canonical detail URL so a repeated listing cannot produce a
        # duplicate bill (and duplicate import record).
        seen_bill_urls = set()
        for link in page.xpath(
            "//div[contains(@class,'tableScrollWrapper')]/table[1]/tbody/tr/td[1]/a"
        ):
            bill_url = self.make_bill_url(link.xpath("@href")[0])
            if bill_url in seen_bill_urls:
                continue
            seen_bill_urls.add(bill_url)
            bill_id = link.xpath("text()")[0].split(" of ")[0]
            yield from self.scrape_bill(session, bill_id, bill_url)

    def scrape_bill(self, session: str, bill_id: str, url: str) -> None:
        page = self.get(url, headers=self.headers, verify=False).content
        page = lxml.html.fromstring(page)
        page.make_links_absolute(url)

        title = page.xpath("string(//div[@id='ObjectSubject'])").strip()

        heading = page.xpath("//h1[@id='BillHeading']/text()")[0].lower()

        if "house" in heading:
            chamber = "lower"
        elif "senate" in heading:
            chamber = "upper"
        elif "join" in heading:
            chamber = "joint"

        bill_type = "bill"
        for key in ["concurrent resolution", "joint resolution", "resolution"]:
            if key in heading:
                bill_type = key

        bill = Bill(bill_id, session, title, chamber=chamber, classification=bill_type)

        bill.add_source(url)

        self.scrape_actions(bill, page)
        self.scrape_legal(bill, page)
        self.scrape_sponsors(bill, page)
        self.scrape_subjects(bill, page)
        self.scrape_versions(bill, page)
        yield from self.scrape_votes(bill, page)
        yield bill

    def scrape_actions(self, bill: Bill, page: lxml.html.HtmlElement):
        # there can be multiple substitute printings with the same name,
        # but different text
        seen_subs = {}
        for row in page.xpath("//div[@id='History']/table/tbody/tr"):
            when = row.xpath("td[1]/text()")[0]
            when = dateutil.parser.parse(when).date()

            action = row.xpath("string(td[3])").strip()

            journal = row.xpath("string(td[2])").strip()

            if "HJ" in journal:
                actor = "lower"
            elif "SJ" in journal:
                actor = "upper"

            bill.add_action(
                action, when, chamber=actor, classification=categorize_action(action)
            )

            if "substitute" in action.lower() and row.xpath("td[3]/a/@href"):
                version_url = row.xpath("td[3]/a/@href")[0]
                sub = re.search(r"\(.*?\)", action)

                version_name = None
                if sub:
                    version_name = f"Substitute {sub.group(0)}"
                elif "committee of the whole" in action.lower():
                    version_name = "Substitute, reported by Committee of the Whole"
                elif "committee on" in action.lower():
                    match = re.search(
                        r"committee\s+on\s+(.+)\s+with", action, re.IGNORECASE
                    )
                    if match and match.group(1):
                        version_name = f"Substitute {match.group(1)}"

                if not version_name:
                    version_name = "Substitute"

                if version_name in seen_subs:
                    seen_subs[version_name] += 1
                    version_name = f"{version_name} - {seen_subs[version_name]}"
                else:
                    seen_subs[version_name] = 1
                self.info(f"Found Substitute {version_name}, {version_url}")
                bill.add_version_link(
                    version_name,
                    version_url,
                    media_type=get_media_type(version_url, default="text/html"),
                    on_duplicate="ignore",
                )

            # chapter law
            if "assigned pa" in action.lower():
                match = re.search(r"(\d+)'(\d+)", action)
                if match:
                    act_num = match.group(1).lstrip("0")
                    act_year = f"20{match.group(2)}"
                    bill.add_citation(
                        "Michigan Public Acts",
                        f"Public Act {act_num} of {act_year}",
                        citation_type="chapter",
                    )
                else:
                    self.logger.warning(
                        f"Could not match Public Act pattern in string {action} for {bill}"
                    )

    def scrape_votes(self, bill: Bill, page: lxml.html.HtmlElement):

        # Iterate through vote history table rows
        for row in page.xpath("//div[@id='History']/table/tbody/tr"):
            # Extract vote metadata
            when = row.xpath("td[1]/text()")[0]
            when = dateutil.parser.parse(when).date()
            action = row.xpath("string(td[3])").strip()
            journal = row.xpath("string(td[2])").strip()

            # Determine chamber from journal reference
            if "HJ" in journal:
                actor = "lower"
            elif "SJ" in journal:
                actor = "upper"

            # Process roll call votes
            # House format: "Roll Call #44" (no space); Senate: "ROLL CALL # 1" (space)
            rcmatch = re.search(r"Roll Call #\s*(\d+)", action, re.IGNORECASE)
            if rcmatch:
                rc_num = rcmatch.groups()[0]
                vote_url = None
                journal_link = None

                # In format: mileg.aspx?page=getobject&objectname=2011-SJ-02-10-011
                journal_link = row.xpath("td[2]/a/@href")
                chamber_name = {"upper": "Senate", "lower": "House"}[actor]

                # Build vote URL from journal link or generate fallback
                if journal_link:
                    objectname = journal_link[0].rsplit("=", 1)[-1]
                    vote_url = BASE_URL + "/documents/%s/Journal/%s/htm/%s.htm" % (
                        bill.legislative_session,
                        chamber_name,
                        objectname,
                    )
                else:
                    self.warning(
                        f"Missing journal link for {bill.identifier} {action}, Trying to generate it using journal reference {journal}"
                    )
                    vote_url = (
                        self.make_michigan_votes_url_when_journal_link_not_available(
                            action_date=when,
                            journal_reference=journal,
                            base_url=BASE_URL,
                            legislative_session=bill.legislative_session,
                            chamber=chamber_name,
                        )
                    )

                # Parse and validate vote results
                vote_url = self.find_journal(vote_url)
                results = (
                    self.parse_roll_call(vote_url, rc_num, bill.legislative_session)
                    if vote_url
                    else {}
                )

                if results == {}:
                    # the bill page links a journal without this roll call, or
                    # one that doesn't exist (site errors), so keep the action
                    # text's counts, no voters
                    counts = {
                        option: int(count.group(1))
                        for option in ("yeas", "nays", "excused", "not voting")
                        if (count := re.search(rf"{option} (\d+)", action, re.I))
                    }
                    yeas, nays = counts.get("yeas", 0), counts.get("nays", 0)
                    vote = VoteEvent(
                        start_date=when,
                        chamber=actor,
                        bill=bill,
                        motion_text=action,
                        result="pass" if yeas > nays else "fail",
                        classification="passage",
                    )
                    for option, value in counts.items():
                        vote.set_count(
                            {"yeas": "yes", "nays": "no"}.get(option, option), value
                        )
                    vote.add_source(vote_url or bill.sources[0]["url"])
                    yield vote
                elif results is not None:
                    vote_passed = len(results["yes"]) > len(results["no"])
                    vote = VoteEvent(
                        start_date=when,
                        chamber=actor,
                        bill=bill,
                        motion_text=action,
                        result="pass" if vote_passed else "fail",
                        classification="passage",
                    )

                    # Verify vote count matching the expected count in the action string
                    count = re.search(r"YEAS (\d+)", action, re.IGNORECASE)
                    count = int(count.groups()[0]) if count else 0
                    if count != len(results["yes"]):
                        self.warning(
                            "vote count mismatch for %s %s, %d != %d"
                            % (bill.identifier, action, count, len(results["yes"]))
                        )

                    count = re.search(r"NAYS (\d+)", action, re.IGNORECASE)
                    count = int(count.groups()[0]) if count else 0
                    if count != len(results["no"]):
                        self.warning(
                            "vote count mismatch for %s %s, %d != %d"
                            % (bill.identifier, action, count, len(results["no"]))
                        )

                    vote.set_count("yes", len(results["yes"]))
                    vote.set_count("no", len(results["no"]))
                    vote.set_count("other", len(results["other"]))
                    # House journals don't name excused or non-voting members,
                    # so take those counts from the action text
                    if not results["other"]:
                        for option in ("excused", "not voting"):
                            count = re.search(rf"{option} (\d+)", action, re.I)
                            if count:
                                vote.set_count(option, int(count.group(1)))
                    possible_vote_results = ["yes", "no", "other"]
                    for pvr in possible_vote_results:
                        for name in results[pvr]:
                            if bill.legislative_session == "2017-2018":
                                names = name.split("\t")
                                for n in names:
                                    vote.vote(pvr, n.strip())
                            else:
                                # Prevents voter names like "House Bill No. 4451, entitled" and other sentences
                                if len(name.split()) < 5:
                                    vote.vote(pvr, name.strip())

                    vote.add_source(vote_url)
                    yield vote

    def make_michigan_votes_url_when_journal_link_not_available(
        self,
        action_date: date,
        journal_reference: str,
        base_url: str,
        legislative_session: str,
        chamber: str,
    ) -> str:

        journal_match = re.search(r"[HS]J\s+(\d+)", journal_reference)
        if not journal_match:
            self.warning(f"Could not extract journal number from '{journal_reference}'")
            return None

        if not isinstance(action_date, date):
            self.warning(
                f"Invalid action_date while generating vote url: {action_date}, must be a datetime.date object"
            )
            return None

        journal_num = journal_match.group(1).zfill(3)
        date_formatted = action_date.strftime("%m-%d")
        journal_prefix = "SJ" if chamber == "Senate" else "HJ"
        year = str(action_date.year)
        objectname = f"{year}-{journal_prefix}-{date_formatted}-{journal_num}"
        return f"{base_url}/documents/{legislative_session}/Journal/{chamber}/htm/{objectname}.htm"

    # A journal holds a whole day's roll calls, and bills far apart in the
    # list point back to the same journal, so keep every journal fetched,
    # compressed (about 10x smaller)
    @functools.cache
    def get_journal(self, url):
        return zlib.compress(self.get(url, headers=self.headers, verify=False).content)

    def find_journal(self, url):
        """The journal URL, or the previous day's when the bill page dates the
        journal a day late (2025 SB 78 links 2025-SJ-05-21-046, which is
        published as 2025-SJ-05-20-046). None if neither can be fetched."""
        urls = [url]
        # "2025-SJ-05-21-046.htm" -> "2025-SJ-05-20-046.htm"
        match = re.search(r"(\d{4})-([HS]J)-(\d{2})-(\d{2})-(\d+)\.htm$", url)
        if match:
            year, journal, month, day, number = match.groups()
            earlier = date(int(year), int(month), int(day)) - timedelta(days=1)
            urls.append(
                url[: match.start()]
                + f"{earlier:%Y}-{journal}-{earlier:%m-%d}-{number}.htm"
            )
        for candidate in urls:
            try:
                self.get_journal(candidate)
                return candidate
            except scrapelib.HTTPError:
                self.warning(f"Could not fetch journal {candidate}")
        return None

    def parse_roll_call(self, url, rc_num, session):
        try:
            content = zlib.decompress(self.get_journal(url))
        except scrapelib.HTTPError:
            self.warning(
                f"Could not fetch roll call document at {url}, unable to extract vote"
            )
            return
        # journals are UTF-8 but don't say so in the response headers, so parse
        # the bytes and let lxml use the charset the document itself declares
        vote_doc = lxml.html.fromstring(content)
        vote_doc_textonly = vote_doc.text_content()

        if re.search("In\\s+The\\s+Chair", vote_doc_textonly) is None:
            self.warning('"In The Chair" indicator not found, unable to extract vote')
            return

        # Split the file into lines using the <p> tags; Senate journals often
        # print the "Excused"/"Not Voting" (sometimes "Nays") headers as <h4>
        pieces = []
        for el in vote_doc.xpath(
            "//p[not(ancestor::tr)] | //h4[not(ancestor::tr)] | //tr[not(ancestor::tr)]"
        ):
            if el.tag == "tr":
                pieces.extend(self.row_lines(el))
            else:
                pieces.append(element_text(el))

        # Go until we find the roll call
        for i, p in enumerate(pieces):
            if p.startswith(f"Roll Call No. {rc_num}"):
                break
        else:
            self.warning(f"Roll Call No. {rc_num} not found in {url}")
            return {}

        vtype = None
        results = collections.defaultdict(list)
        # The journal's own opening roll ("Albert—present") names every member,
        # including the multi-word ones, and is the only way to tell where one
        # name ends and the next begins in a collapsed line of names
        roster = set()
        for p in pieces:
            # a line can hold several ("Damoose—present Geiss—present")
            if re.match(r".+?—(?:present|excused|absent)", p.strip(), re.I):
                roster.update(
                    re.findall(r"\s*(.+?)—(?:present|excused|absent)", p, re.I)
                )

        # Once we find the roll call, go through voters
        for j, p in enumerate(pieces[i:]):
            # Stop at the next roll call so its voters aren't merged into this one
            if j and p.startswith("Roll Call No."):
                break
            # "In The Chair:" can share a <p> with the last voter names
            p, chair, _ = p.partition("In The Chair:")
            # A header can share a line with the next one ("Nays—0 Excused—5"),
            # so check them last-to-first
            if "Excused" in p or "Not Voting" in p:
                vtype = "other"
            elif "Nays" in p:
                vtype = "no"
            elif "Yeas" in p:
                vtype = "yes"
            elif "Roll Call No" in p:
                continue
            # Senate journals print the clock time ("7:56 a.m.") inside a roll
            # call taken after midnight
            elif re.fullmatch(r"\d{1,2}:\d{2} [ap]\.m\.", p.strip()):
                continue
            elif vtype:
                # Split on tabs (House journals) or multiple spaces (Senate journals)
                for line in re.split(r"\t|(?<!,)\s{2,}", p):
                    if line.strip():
                        if session == "2017-2018":
                            for leg in line.split():
                                results[vtype].append(leg)
                        else:
                            results[vtype].extend(self.split_names(line, roster))
            else:
                self.warning("piece without vtype set: %s", p)
            if chair:
                break

        return results

    @staticmethod
    def row_lines(row):
        """Journals are converted from PDF, and the converter can stack several
        printed lines into one table row: each cell holds its column's lines
        separated by blank paragraphs, and a "Nays—2" header or "In The Chair"
        can sit in a column beside names printed above or below it. Read the
        row line by line, putting headers before the names on the same line
        and the chair after them."""
        columns = []
        for td in row.xpath("td"):
            blocks = [[]]
            for p in td.xpath(".//p | .//h4"):
                text = element_text(p)
                if text.strip():
                    blocks[-1].append(text)
                else:
                    blocks.append([])
            columns.append(blocks)

        def order(text):
            if "In The Chair" in text:
                return 2
            if re.search("Roll Call No|Yeas|Nays|Excused|Not Voting", text):
                return 0
            return 1

        lines = []
        for k in range(max(map(len, columns), default=0)):
            line = [text for col in columns if k < len(col) for text in col[k]]
            lines.extend(sorted(line, key=order))
        return lines

    @staticmethod
    def split_names(line, roster):
        """Senate journals collapse a row of names into one space-separated
        line ("Albert Bellino Bumstead Daley"), and names themselves can
        contain spaces ("McDonald Rivet"), so split on the journal's roster.
        Anything that isn't entirely member names is left untouched."""
        names = []
        rest = line.strip()
        while rest:
            match = max(
                (n for n in roster if rest == n or rest.startswith(f"{n} ")),
                key=len,
                default=None,
            )
            if not match:
                return [line]
            names.append(match)
            rest = rest[len(match) :].strip()
        return names

    def scrape_legal(self, bill: Bill, page: lxml.html.HtmlElement):
        for row in page.xpath(
            "//div[@id='ObjectSubject']/a[contains(@href,'?sectionNumbers')]/text()"
        ):
            bill.add_citation(
                "Michigan Compiled Laws", f"MCL {row.strip()}", citation_type="proposed"
            )

    def scrape_sponsors(self, bill: Bill, page: lxml.html.HtmlElement):
        for row in page.xpath(
            "//li[contains(@title, 'sponsored')]/a[contains(@class,'primarySponsor')]"
        ):
            sponsor = row.xpath("text()")[0].split("(")[0].strip()
            bill.add_sponsorship(
                sponsor, classification="primary", entity_type="person", primary=True
            )

        for row in page.xpath(
            "//li[contains(@title, 'sponsored')]/a[not(contains(@class,'primarySponsor'))]"
        ):
            sponsor = row.xpath("text()")[0].split("(")[0].strip()
            bill.add_sponsorship(
                sponsor, classification="cosponsor", entity_type="person", primary=False
            )

    def scrape_subjects(self, bill: Bill, page: lxml.html.HtmlElement):
        # union with the second expression is just in case they fix the typo
        for row in page.xpath(
            "//div[@id='CateogryList']/a|//div[@id='CategoryList']/a"
        ):
            bill.add_subject(row.xpath("text()")[0].strip())

    def scrape_versions(self, bill: Bill, page: lxml.html.HtmlElement):
        for row in page.xpath("//div[@class='billDocuments']/div[@class='billDocRow']"):
            name = row.xpath(".//div[@class='text']/span/strong/text()")[0]
            if row.xpath(".//div[@class='pdf']/a/@href"):
                bill.add_version_link(
                    name,
                    row.xpath(".//div[@class='pdf']/a/@href")[0],
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )
            if row.xpath(".//div[@class='html']/a/@href"):
                bill.add_version_link(
                    name,
                    row.xpath(".//div[@class='html']/a/@href")[0],
                    media_type="text/html",
                    on_duplicate="ignore",
                )

        for row in page.xpath(
            "//div[@id='HFAAnalysisSection']/div/div[@class='billDocRow']|//div[@id='SFAAnalysisSection']/div/div[@class='billDocRow']"
        ):
            name = row.xpath(".//div[@class='text']/span/strong/text()")[0]
            if row.xpath(".//div[@class='pdf']/a/@href"):
                bill.add_document_link(
                    name,
                    row.xpath(".//div[@class='pdf']/a/@href")[0],
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )
            if row.xpath(".//div[@class='html']/a/@href"):
                bill.add_document_link(
                    name,
                    row.xpath(".//div[@class='html']/a/@href")[0],
                    media_type="text/html",
                    on_duplicate="ignore",
                )

    #         # check if action mentions a sub
    #         submatch = re.search(
    #             r"WITH SUBSTITUTE\s+([\w\-\d]+)", action, re.IGNORECASE
    #         )
    #         if submatch and tds[2].xpath("a"):
    #             version_url = tds[2].xpath("a/@href")[0]
    #             version_name = tds[2].xpath("a/text()")[0].strip()
    #             version_name = "Substitute {}".format(version_name)
    #             self.info("Found Substitute {}".format(version_url))
    #             if version_url.lower().endswith(".pdf"):
    #                 mimetype = "application/pdf"
    #             elif version_url.lower().endswith(".htm"):
    #                 mimetype = "text/html"
    #             bill.add_version_link(version_name, version_url, media_type=mimetype)
