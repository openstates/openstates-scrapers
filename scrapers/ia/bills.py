import re
import datetime
import lxml.html
import requests
import scrapelib
from openstates.scrape import Bill
from .actions import Categorizer
from .utils import IAScraper, is_bot_check

_IA_ORGANIZATION_ENTITY_NAME_KEYWORDS = ["COMMITTEE", "RULES AND ADMINISTRATION"]
_VERSION_HTML_URL_TEMPLATE = (
    "https://www.legis.iowa.gov/docs/publications/LG{}/{}/attachments/{}.html"
)
_VERSION_PDF_URL_TEMPLATE = (
    "https://www.legis.iowa.gov/docs/publications/LG{}/{}/{}.pdf"
)


def version_folder_code(version_abbrev):
    """Map a billVersions <option value> (e.g. "eg", "e", "rm", "r", "i")
    to the publication folder code legis.iowa.gov actually serves docs
    from (LGE, LGR, LGI, ...). The site keys folders off only the first
    letter of the version family, not the full option value."""
    return version_abbrev[0].upper()


# FYI: as of 2025 this should be run with --http-resilience
class IABillScraper(IAScraper):
    categorizer = Categorizer()

    def scrape(self, session=None, chamber=None, prefiles=None):
        self.http_resilience_headers = {"X-Requested-With": "XMLHttpRequest"}
        req_session = requests.Session()
        req_session.headers.update({"X-Requested-With": "XMLHttpRequest"})
        # openstates/issues#252 - IA continues to prefile after session starts
        # so we'll continue scraping both
        yield from self.scrape_prefiles(session)

        if prefiles == "True":
            return

        session_id = self.get_session_id(session)
        url = f"https://www.legis.iowa.gov/legislation/findLegislation/allbills?ga={session_id}"
        page = lxml.html.fromstring(req_session.get(url).text)
        # when prefiling, trying to fetch a GA that has been added to the website but not the allbills endpoint,
        # will return bills from the last active GA.
        # so check for them, and exit if the provided GA doesn't match.
        # Don't remove this code once the session starts, we'll need it for future prefiles.
        selected_ga_text = " ".join(
            page.xpath(
                '//ul[contains(concat(" ", normalize-space(@class), " "), " ga ")]'
                '/li[contains(concat(" ", normalize-space(@class), " "), '
                '" selected ")]//text()'
            )
        )
        selected_ga_match = re.search(r"General Assembly:\s*(\d+)", selected_ga_text)
        selected_ga = selected_ga_match.group(1) if selected_ga_match else None
        if selected_ga != str(session_id):
            self.warning(
                f"All Bills page returned General Assembly {selected_ga or 'unknown'} "
                f"when {session_id} was requested; skipping introduced bills."
            )
            return

        self.subjects = self.scrape_all_subjects(session_id)
        for option in page.xpath("//*[@id='sortableTable']/tbody/tr"):
            bill_id = option.xpath("td[2]/a/text()")[0]
            title = option.xpath("td[3]/text()")[0].split("(")[0]
            chamber = "lower" if bill_id[0] == "H" else "upper"
            sponsors = option.xpath("td[6]/text()")[0]

            bill_url = f"https://www.legis.iowa.gov/legislation/BillBook?ga={session_id}&ba={bill_id.replace(' ', '')}"

            yield self.scrape_bill(
                chamber, session, session_id, bill_id, bill_url, title, sponsors
            )

        # scrapes dropdown options on 'Bill Book' page
        #  to get bill types not found on 'All Bills' page
        bill_book_url = (
            f"https://www.legis.iowa.gov/legislation/BillBook?ga={session_id}"
        )
        bill_book_page = lxml.html.fromstring(self.get(bill_book_url).text)

        other_bill_ids = []
        other_bill_prefixes = {"upper": ["SSB"], "lower": ["HSB"]}

        for chamber, bill_prefixes in other_bill_prefixes.items():
            for prefix in bill_prefixes:
                select = "house" if chamber == "lower" else "senate"
                options = bill_book_page.xpath(
                    f".//select[@id='{select}Select']//option"
                )
                values = [x.get("value") for x in options if prefix in x.get("value")]
                other_bill_ids += values

        for bill_id in other_bill_ids:
            bill_url = (
                "https://www.legis.iowa.gov/"
                f"legislation/BillBook?ga={session_id}&ba={bill_id}"
            )
            chamber = "lower" if bill_id[0] == "H" else "upper"

            # title and sponsors for these will be found during detail page scraping
            yield self.scrape_bill(chamber, session, session_id, bill_id, bill_url)

    # IA does prefiles on a separate page, with no bill numbers,
    # after introduction they'll link bill numbers to the prefile doc id
    def scrape_prefiles(self, session):
        prefile_url = (
            "https://www.legis.iowa.gov/legislation/billTracking/prefiledBills"
        )
        page = lxml.html.fromstring(self.get(prefile_url).content)
        page.make_links_absolute(prefile_url)

        for row in page.xpath('//table[contains(@class, "sortable")]/tr[td]'):
            title = row.xpath("td[2]/a/text()")[0].strip()
            url = row.xpath("td[2]/a/@href")[0]

            bill_id = self.extract_doc_id(title)

            bill = Bill(
                bill_id,
                legislative_session=session,
                chamber="legislature",
                title=title,
                classification="proposed bill",
            )

            if row.xpath("td[3]/a"):
                document_url = row.xpath("td[3]/a/@href")[0]
                if ".docx" in document_url:
                    media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                elif ".pdf" in document_url:
                    media_type = "application/pdf"
                elif ".xlsx" in document_url or ".xls" in document_url:
                    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                else:
                    media_type = None
                    self.logger.warning(
                        f"Failed to ID media type for bill doc url: {document_url}"
                    )
                if media_type:
                    bill.add_document_link(
                        note="Background Statement",
                        url=document_url,
                        media_type=media_type,
                    )

            bill.add_version_link(
                note="Prefiled", url=url, media_type="application/pdf"
            )

            bill.add_source(prefile_url)

            yield bill

    def extract_doc_id(self, title):
        doc_id = re.findall(r"\((\d{4}\w{2})\)", title)
        return doc_id[0]

    def scrape_all_subjects(self, session_id):
        # Site search lists every introduced bill's tagged topics, so a few
        # pages replace one getTaggedTopics request per bill.
        subjects = {}
        start = 0
        while True:
            try:
                resp = self.get(
                    "https://www.legis.iowa.gov/publications/search",
                    params={
                        "q": "*",
                        "fq": [f"ga:{session_id}", "dt:LGI", 'status:"Introduced"'],
                        "rows": 1000,
                        "start": start,
                    },
                )
            except requests.exceptions.RequestException as e:
                # bills missing here fall back to per-bill topic requests
                self.warning(f"Topic search failed at start={start}: {e}")
                return subjects
            page = lxml.html.fromstring(resp.text)
            docs = page.xpath('//div[@class="result-document"]')
            for doc in docs:
                subjects[doc.get("data-name")] = [
                    t.strip() for t in doc.xpath('div[@class="terms"]/a/text()')
                ]
            if len(docs) < 1000:
                self.info(f"Found tagged topics for {len(subjects)} bills in search")
                return subjects
            start += 1000

    def scrape_subjects(self, bill, bill_number, session):

        self.http_resilience_headers = {"X-Requested-With": "XMLHttpRequest"}
        # self.session.headers.update({"X-Requested-With": "XMLHttpRequest"})

        session_id = self.get_session_id(session)
        bill_id = bill_number.replace(" ", "+")
        subject_url = (
            "https://www.legis.iowa.gov/legislation/BillBook?ga={}"
            "&billName={}&billVersion=i&action=getTaggedTopics&bl=false".format(
                session_id, bill_id
            )
        )

        # In HTTP resilience mode, we will have cookies (--http-resilience)
        if hasattr(self, "session"):
            cookies = self.session.cookies
        else:
            cookies = None
        try:
            html = self.get(subject_url, cookies=cookies).text
        except scrapelib.HTTPError as e:
            if not is_bot_check(e.response):
                raise
            self.warning(f"No subjects for {bill_number}: bot check at {subject_url}")
            return
        page = lxml.html.fromstring(html)

        subjects = page.xpath('//div[@class="taggedTopics"]/a/text()')
        for subject in subjects:
            bill.add_subject(subject.strip())

    def scrape_bill(
        self, chamber, session, session_id, bill_id, url, title=None, sponsors=None
    ):
        hist_url = (
            f"https://www.legis.iowa.gov/legislation/billTracking/"
            f"billHistory?billName={bill_id}&ga={session_id}"
        )
        try:
            req = self.get(hist_url)
        except requests.exceptions.ConnectionError:
            self.warning("Connection closed without response, skipping")
            return
        except scrapelib.HTTPError as e:
            if not is_bot_check(e.response):
                raise
            self.warning(f"Skipping {bill_id}: bot check at {hist_url}")
            return
        if req.status_code == 500:
            self.warning("500 error on {}, skipping".format(hist_url))
            return

        page = lxml.html.fromstring(req.text)
        page.make_links_absolute("https://www.legis.iowa.gov")

        # A bill has only its introduced version until it passes a chamber, so
        # only then is the BillBook page's version list needed.
        versions = [("Introduced", "i")]
        # (A second action table is the companion bill's.)
        history = page.xpath(
            "normalize-space(//table[contains(@class, 'billActionTable')][1])"
        )
        if not history or re.search(
            r"passed\s+(house|senate)|reprint|engross|enroll|governor", history, re.I
        ):
            # In HTTP resilience mode, we will have cookies (--http-resilience)
            # check if self has attribute session
            if hasattr(self, "session"):
                cookies = self.session.cookies
            else:
                cookies = None
            try:
                sidebar = lxml.html.fromstring(self.get(url, cookies=cookies).text)
                sidebar.make_links_absolute("https://www.legis.iowa.gov")
            except requests.exceptions.ConnectionError:
                self.warning("Connection closed without response, skipping")
                return
            except scrapelib.HTTPError as e:
                if not is_bot_check(e.response):
                    raise
                self.warning(f"Skipping {bill_id}: bot check at {url}")
                return
            versions = [
                (option.text, option.xpath("string(@value)"))
                for option in sidebar.xpath('//select[@id="billVersions"]/option')
            ]

        # bills that had neither title nor sponsors passed in
        if not title and not sponsors:
            sponsors_elems = page.xpath(
                ".//div[@style='margin-left:10px;']//div[@class='divideVert']"
            )
            if len(sponsors_elems) == 0:
                self.warning(
                    f"Skipping {bill_id}: No sponsors/title info found at {hist_url}"
                )
                return
            sponsors_div = sponsors_elems[0]

            raw_sponsors = sponsors_div.text
            sponsors = re.sub(r"By\s+", "", raw_sponsors).strip()

            raw_title = sponsors_div.getnext().text
            title = re.sub(r"\(Formerly|\(See", "", raw_title).strip()

        if "HR" in bill_id or "SR" in bill_id:
            bill_type = ["resolution"]
        elif "HJR" in bill_id or "SJR" in bill_id:
            bill_type = ["joint resolution"]
        elif "HCR" in bill_id or "SCR" in bill_id:
            bill_type = ["concurrent resolution"]
        elif "HSB" in bill_id or "SSB" in bill_id:
            bill_type = ["proposed bill"]
        else:
            bill_type = ["bill"]

        bill = Bill(
            bill_id,
            legislative_session=session,
            chamber=chamber,
            title=title,
            classification=bill_type,
        )

        bill.add_source(hist_url)

        for version_name, version_abbrev in versions:
            folder_code = version_folder_code(version_abbrev)

            # Get HTML document of bill version.
            version_html_url = _VERSION_HTML_URL_TEMPLATE.format(
                folder_code, session_id, bill_id.replace(" ", "")
            )

            bill.add_version_link(
                note=version_name, url=version_html_url, media_type="text/html"
            )

            # Get PDF document of bill version.
            version_pdf_url = _VERSION_PDF_URL_TEMPLATE.format(
                folder_code, session_id, bill_id.replace(" ", "")
            )

            if "Marked Up" in version_name:
                version_pdf_url = sidebar.xpath("//iframe[@id='bbContextDoc']/@src")[0]

            bill.add_version_link(
                note=version_name, url=version_pdf_url, media_type="application/pdf"
            )

        sponsor_array = sponsors.replace("and", ",").split(",")

        for sponsor in sponsor_array:
            entity_type = "person"
            if any(
                keyword in sponsor for keyword in _IA_ORGANIZATION_ENTITY_NAME_KEYWORDS
            ):
                entity_type = "organization"
            bill.add_sponsorship(
                name=sponsor.strip(),
                classification="primary",
                entity_type=entity_type,
                primary=True,
            )

        for tr in page.xpath(
            "//table[contains(@class, 'billActionTable')][1]/tbody/tr"
        ):
            date = tr.xpath("string(td[contains(text(), ', 20')])").strip()
            if date.startswith("***"):
                continue
            elif "No history is recorded at this time." in date:
                return
            if date == "":
                for anchor in tr.xpath(".//a"):
                    link_text = anchor.text_content()
                    link_url = anchor.xpath("@href")[0]
                    if "signed" in link_text.lower():
                        bill.add_version_link(
                            note=link_text, url=link_url, media_type="application/pdf"
                        )
                    elif "acts" in link_text.lower():
                        bill.add_document_link(
                            note=link_text, url=link_url, media_type="application/pdf"
                        )
                        bill.add_citation(
                            f"IA Acts, {session}",
                            link_text.replace("Acts", ""),
                            citation_type="chapter",
                            url=link_url,
                        )
                continue

            date = datetime.datetime.strptime(date, "%B %d, %Y").date()

            action = tr.xpath("string(td[3])").strip()
            action = re.sub(r"\s+", " ", action)

            # Capture any amendment links.
            links = [link for link in [version["links"] for version in bill.versions]]
            version_urls = [link["url"] for link in [i for sub in links for i in sub]]
            if "amendment" in action.lower():
                for anchor in tr.xpath(".//a[1]"):
                    if "-" in anchor.text:
                        # https://www.legis.iowa.gov/docs/publications/AMDI/88/S3071.pdf
                        amd_pattern = "https://www.legis.iowa.gov/docs/publications/AMDI/{}/{}.pdf"
                        amd_id = anchor.text.replace("-", "").strip()
                        amd_url = amd_pattern.format(session_id, amd_id)
                        amd_name = "Amendment {}".format(anchor.text.strip())

                        if amd_url not in version_urls:
                            bill.add_version_link(
                                note=amd_name,
                                url=amd_url,
                                classification="amendment",
                                media_type="application/pdf",
                            )
                            version_urls.append(amd_url)
                        else:
                            self.info("Already Added {}, skipping".format(amd_url))
            else:
                for anchor in tr.xpath(".//a"):
                    link_text = anchor.text_content()
                    link_url = anchor.xpath("@href")[0]
                    action_date = date.strftime("%m/%d/%Y")
                    if "fiscal" in link_text.lower() or "summary" in link_text.lower():
                        # there can be multiple fiscal notes or summaries, so date them
                        doc_title = f"{link_text} {action_date}"
                        bill.add_document_link(
                            note=doc_title, url=link_url, media_type="application/pdf"
                        )
                    elif "signed" in link_text.lower():
                        bill.add_version_link(
                            note=link_text, url=link_url, media_type="application/pdf"
                        )
                    elif "acts" in link_text.lower():
                        bill.add_document_link(
                            note=link_text, url=link_url, media_type="application/pdf"
                        )
                        bill.add_citation(
                            f"IA Acts, {session}",
                            link_text.replace("Acts", ""),
                            citation_type="chapter",
                            url=link_url,
                        )

            if "S.J." in action or "SCS" in action:
                actor = "upper"
            elif "H.J." in action or "HCS" in action:
                actor = "lower"
            elif action.startswith("Introduced"):
                # Senate study bills have no journal page to tell the chamber from
                actor = chamber
            else:
                actor = "legislature"

            action = re.sub(r"(H|S)\.J\.\s+\d+\.$", "", action).strip()

            action_attr = self.categorizer.categorize(action.lower())
            atype = action_attr["classification"]
            if action.startswith("Resolution filed") and actor not in (
                chamber,
                "legislature",
            ):
                # the other chamber's resolution arriving
                atype = ["receipt"]

            if action.strip() == "":
                continue

            if re.search(r"END OF \d+ ACTIONS", action):
                continue

            if "$history" not in action:
                bill.add_action(
                    description=action, date=date, chamber=actor, classification=atype
                )

        subjects = self.subjects.get(bill_id.replace(" ", ""))
        if subjects is None:
            # not in the search index yet
            self.scrape_subjects(bill, bill_id, session)
        else:
            for subject in subjects:
                bill.add_subject(subject)

        yield bill

    def get_session_id(self, session):
        # https://www.legis.iowa.gov/legislation/BillBook
        # select[@name="gaList"]
        for i in self.jurisdiction.legislative_sessions:
            if i["identifier"] == session:
                if "extras" in i and "ordinal" in i["extras"]:
                    return i["extras"]["ordinal"]

        return {
            "2011-2012": "84",
            "2013-2014": "85",
            "2015-2016": "86",
            "2017-2018": "87",
            "2019-2020": "88",
            "2021-2022": "89",
            "2023-2024": "90",
        }[session]
