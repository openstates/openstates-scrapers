import datetime as dt
import lxml.html
import tempfile
import os
import re
from collections import defaultdict
from openstates.scrape import Scraper, Bill, VoteEvent
from openstates.utils import convert_pdf
from openstates.exceptions import EmptyScrape
from utils import LXMLMixin

# from . import actions
from .actions import Categorizer


class LABillScraper(Scraper, LXMLMixin):
    categorizer = Categorizer()

    _chambers = {"S": "upper", "H": "lower", "J": "legislature"}

    _bill_types = {
        "B": "bill",
        "R": "resolution",
        "CR": "concurrent resolution",
        "SR": "study request",
        "CSR": "concurrent study request",
    }

    _session_ids = {
        "2017 1st Extraordinary Session": "171ES",
        "2017 2nd Extraordinary Session": "172ES",
        "2017": "17RS",
        "2018 1st Extraordinary Session": "181ES",
        "2018": "18RS",
        "2018 2nd Extraordinary Session": "182ES",
        "2018 3rd Extraordinary Session": "183ES",
        "2019": "19RS",
        "2020": "20RS",
        "2020s1": "201ES",
        "2020s2": "202ES",
        "2021": "21RS",
        "2022": "22RS",
        "2022s1": "221ES",
        "2022s2": "222ES",
        "2023": "23RS",
        "2023s1": "231ES",
        "2024": "24RS",
        "2024s1": "241ES",
        "2024s2": "242ES",
        "2024s3": "243ES",  # this is a guess, actual session bills list page not up yet
        "2025": "25RS",
        "2026": "26RS",
    }

    _start_year = ""

    def pdf_to_lxml(self, filename, type="html"):
        text = convert_pdf(filename, type)
        return lxml.html.fromstring(text)

    def _get_bill_abbreviations(self, session_id):
        page = self.lxmlize(
            "https://www.legis.la.gov/legis/BillSearch.aspx?sid={}".format(session_id)
        )

        if page.xpath("//span[contains(@id,'PageContent_labelNoBills')]"):
            raise EmptyScrape
            return

        select_options = page.xpath('//select[contains(@id, "InstTypes")]/option')

        bill_abbreviations = {"upper": [], "lower": []}

        for option in select_options:
            type_text = option.text
            if type_text.startswith("S"):
                bill_abbreviations["upper"].append(type_text)
            elif type_text.startswith("H"):
                bill_abbreviations["lower"].append(type_text)

        return bill_abbreviations

    def do_post_back(self, page, event_target, event_argument):
        form = page.xpath("//form[@id='aspnetForm']")[0]
        block = {
            name: value
            for name, value in [(obj.name, obj.value) for obj in form.xpath(".//input")]
        }
        block["__EVENTTARGET"] = event_target
        block["__EVENTARGUMENT"] = event_argument
        if form.method == "GET":
            ret = lxml.html.fromstring(self.get(form.action, data=block).text)
        elif form.method == "POST":
            ret = lxml.html.fromstring(self.post(form.action, data=block).text)
        else:
            raise AssertionError(
                "Unrecognized request type found: {}".format(form.method)
            )

        ret.make_links_absolute(form.action)
        return ret

    def bill_pages(self, url):
        response = self.get(url, allow_redirects=False)
        page = lxml.html.fromstring(response.text)
        page.make_links_absolute(url)
        yield page

        while True:
            hrefs = page.xpath("//a[text()=' > ']")
            if hrefs == [] or "disabled" in hrefs[0].attrib:
                return

            href = hrefs[0].attrib["href"]
            tokens = re.match(r".*\(\'(?P<token>.*)\',\'.*", href).groupdict()

            page = self.do_post_back(page, tokens["token"], "")
            if page is not None:
                yield page

    def scrape_bare_page(self, url):
        try:
            page = self.lxmlize(url)
            return page.xpath("//a")
        except lxml.etree.ParserError:
            return []

    def scrape(self, chamber=None, session=None):
        session_id = None
        # LA doesn't provide the year in action dates,
        # so assume it's the year of the active session
        for i in self.jurisdiction.legislative_sessions:
            if i["identifier"] == session:
                self.start_year = i["start_date"][0:4]
                if "extras" in i and "session_id" in i["extras"]:
                    session_id = i["extras"]["session_id"]
                # Floor rolls list the presiding officers by title, not by name
                self.presiding_officers = {
                    "Mr. President": i.get("extras", {}).get("senate_president"),
                    "Mr. Speaker": i.get("extras", {}).get("house_speaker"),
                }
                for title, officer in self.presiding_officers.items():
                    if not officer:
                        self.warning(
                            f"No name for {title} in {session} session extras; "
                            "roll calls will list the title"
                        )

        chambers = [chamber] if chamber else ["upper", "lower"]

        if not session_id:
            session_id = self._session_ids[session]
        # Scan bill abbreviation list if necessary.
        self._bill_abbreviations = self._get_bill_abbreviations(session_id)

        # If you want to test scrape a specific bill.
        # yield from self.scrape_bill_page(
        #     "lower", session, "https://www.legis.la.gov/Legis/BillInfo.aspx?i=250628", "HB"
        # )

        # there are duplicates we need to skip
        seen_bill_urls = set()
        for chamber in chambers:
            for bill_abbreviation in self._bill_abbreviations[chamber]:
                bill_list_url = "https://www.legis.la.gov/Legis/BillSearchListQ.aspx?s={}&r={}1*".format(
                    session_id, bill_abbreviation
                )
                bills_found = False
                for bill_page in self.bill_pages(bill_list_url):
                    for bill in bill_page.xpath(
                        "//a[contains(@href, 'BillInfo.aspx') and text()='more...']"
                    ):
                        bill_url = bill.attrib["href"]
                        if bill_url in seen_bill_urls:
                            continue
                        seen_bill_urls.add(bill_url)
                        bills_found = True
                        yield from self.scrape_bill_page(
                            chamber, session, bill_url, bill_abbreviation
                        )
                if not bills_found:
                    # If a session only has one legislative item of a given type
                    # (eg, some special sessions only have one `HB`), the bill list
                    # will redirect to its single bill's page
                    yield from self.scrape_bill_page(
                        chamber, session, bill_list_url, bill_abbreviation
                    )

    def get_one_xpath(self, page, xpath):
        ret = page.xpath(xpath)
        if len(ret) != 1:
            raise Exception
        return ret[0]

    def scrape_votes(self, bill, url):
        text = self.get(url).text
        page = lxml.html.fromstring(text)
        page.make_links_absolute(url)

        for a in page.xpath("//a[contains(@href, 'ViewDocument.aspx')]"):
            yield from self.scrape_vote(bill, a.text, a.attrib["href"])

    def scrape_vote(self, bill, name, url):
        match = re.match("^(Senate|House) Vote on [^,]*,(.*)$", name)

        if not match:
            return

        chamber = {"Senate": "upper", "House": "lower"}[match.group(1)]
        motion = match.group(2).strip()

        if motion.startswith("FINAL PASSAGE"):
            type = "passage"
        elif motion.startswith("AMENDMENT"):
            type = "amendment"
        elif "ON 3RD READING" in motion:
            type = "reading-3"
        else:
            type = []

        fd, temp_path = tempfile.mkstemp()
        self.urlretrieve(url, temp_path)

        html = self.pdf_to_lxml(temp_path)
        os.close(fd)
        os.remove(temp_path)

        vote_type = None
        body = html.xpath("string(/html/body)")

        date_match = re.search(r"Date: (\d{1,2}/\d{1,2}/\d{4})", body)
        try:
            date = date_match.group(1)
        except AttributeError:
            self.warning("BAD VOTE: date error")
            return

        start_date = dt.datetime.strptime(date, "%m/%d/%Y")
        d = defaultdict(list)
        for line in body.replace("\xa0", "\n").split("\n"):
            line = line.replace("&nbsp;", "").strip()
            # Skip blank lines and "Total --"
            if not line or "Total --" in line:
                continue

            if line in ("YEAS", "NAYS", "ABSENT"):
                vote_type = {"YEAS": "yes", "NAYS": "no", "ABSENT": "absent"}[line]
            elif line in ("Total", "--"):
                vote_type = None
            elif vote_type:
                line = self.presiding_officers.get(line) or line
                if vote_type == "yes":
                    d["yes"].append(line)
                elif vote_type == "no":
                    d["no"].append(line)
                elif vote_type == "absent":
                    d["absent"].append(line)

        yes_count = len(d["yes"])
        no_count = len(d["no"])
        absent_count = len(d["absent"])
        # The PDFs oddly don't say whether a vote passed or failed.
        # Hopefully passage just requires yes_votes > not_yes_votes
        if yes_count > (no_count + absent_count):
            passed = True
        else:
            passed = False

        vote = VoteEvent(
            chamber=chamber,
            start_date=start_date.strftime("%Y-%m-%d"),
            motion_text=motion,
            result="pass" if passed else "fail",
            classification=type,
            bill=bill,
        )
        vote.set_count("yes", yes_count)
        vote.set_count("no", no_count)
        vote.set_count("absent", absent_count)
        for key, values in d.items():
            for item in values:
                vote.vote(key, item)
        vote.add_source(url)
        yield vote

    def scrape_bill_page(self, chamber, session, bill_url, bill_abbreviation):
        page = self.lxmlize(bill_url)
        author = self.get_one_xpath(page, "//a[@id='ctl00_PageBody_LinkAuthor']/text()")

        def sbp(x):
            return self.scrape_bare_page(
                page.xpath("//a[contains(text(), '%s')]" % (x))[0].attrib["href"]
            )

        def menu_links(label):
            # The bill page's documents menu has the same links as the
            # BillDocs.aspx subpages, but at most 20 per category (then a link
            # to the subpage), and with commas stripped from document names
            # (author names keep theirs).
            for td in page.xpath(
                "//td[starts-with(@id, 'ctl00_PageBody_MenuDocumentsn')]"
            ):
                if td.text_content().strip() == label:
                    return page.xpath("//div[@id='%sItems']//a" % td.get("id"))
            return []

        author_links = menu_links("Authors")
        if any("BillDocs.aspx" in a.get("href", "") for a in author_links):
            author_links = sbp("Authors")
        authors = [re.sub(r" \(primary\)$", "", x.text) for x in author_links]

        # Most digest and text version names come from fixed sets with no
        # commas, so the menu has them as the subpages do; anything else (e.g.
        # "Digest of CCRHB1 1 2, Proposed") falls back to the subpage
        digests = menu_links("Digests")
        if not digests or not all(
            re.match(
                r"(Digest of [A-Z]+\d+ (Original|Engrossed|Reengrossed"
                r"|Re-Reengrossed|Enrolled|Act ?\d*)"
                r"|(Resume|Senate Green Sheet) Digest for [A-Z]+\d+"
                r"|Summary of (Senate|House) Amendments to [A-Z]+\d+"
                r"|House Committee Redigest of [A-Z]+\d+)( \[\d+\])?$",
                a.text or "",
            )
            for a in digests
        ):
            try:
                digests = sbp("Digests")
            except IndexError:
                digests = []

        versions = menu_links("Text")
        if not versions or not all(
            re.match(
                r"[A-Z]+\d+ (Original|Engrossed|Reengrossed|Re-Reengrossed"
                r"|Enrolled|Act ?\d*)$",
                a.text or "",
            )
            for a in versions
        ):
            try:
                versions = sbp("Text")
            except IndexError:
                versions = []

        try:
            amendments = sbp("Amendments")
        except IndexError:
            amendments = []

        title = page.xpath("//span[@id='ctl00_PageBody_LabelShortTitle']/text()")[0]
        title = title.replace("\u00a0\u00a0", " ")

        bill_id = page.xpath("//span[@id='ctl00_PageBody_LabelBillID']/text()")[0]

        bill_type = self._bill_types[bill_abbreviation[1:]]
        bill = Bill(
            bill_id,
            legislative_session=session,
            chamber=chamber,
            title=title,
            classification=bill_type,
        )
        bill.add_source(bill_url)

        authors.remove(author)
        bill.add_sponsorship(
            author, classification="primary", entity_type="person", primary=True
        )
        for author in authors:
            bill.add_sponsorship(
                author, classification="cosponsor", entity_type="person", primary=False
            )

        for digest in digests:
            bill.add_document_link(
                note=digest.text,
                url=digest.attrib["href"],
                media_type="application/pdf",
            )

        for version in versions:
            bill.add_version_link(
                note=version.text,
                url=version.attrib["href"],
                media_type="application/pdf",
            )

        for amendment in amendments:
            if "href" in amendment.attrib:
                bill.add_version_link(
                    note=amendment.text,
                    classification="amendment",
                    url=amendment.attrib["href"],
                    media_type="application/pdf",
                )

        # Vote names keep their commas only on the votes subpage, so fetch it,
        # but only when the menu lists floor votes (or more than it shows)
        if any(
            re.search("ViewDocument|BillDocs", a.get("href", ""))
            for a in menu_links("Votes")
        ):
            votes_link = page.xpath("//a[text() = 'Votes']")[0]
            yield from self.scrape_votes(bill, votes_link.attrib["href"])

        for action in page.xpath("//table[.//th[contains(text(),'Journal')]]//tr")[1:]:
            date, chamber, page, text, *_ = [x.text for x in action.xpath(".//td")]
            # Session is April -> June. Prefiles look like they're in
            # January at earliest.
            date += "/{}".format(self.start_year)
            date = dt.datetime.strptime(date, "%m/%d/%Y")
            chamber = self._chambers[chamber]

            attrs = self.categorizer.categorize(text)

            bill.add_action(
                description=text,
                date=date.strftime("%Y-%m-%d"),
                chamber=chamber,
                classification=attrs["classification"],
            )

        # House instruments are read for the first time upon introduction (House
        # Rule 8.10), but the page only says "Read by title". It lists the newest
        # action first, so the last such row is the introduction.
        if bill_abbreviation[0] == "H":
            for action in reversed(bill.actions):
                if action["description"].startswith("Read by title"):
                    action["classification"].append("introduction")
                    break

        yield bill
