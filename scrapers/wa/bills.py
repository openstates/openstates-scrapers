import re
import datetime
import scrapelib
import requests
import pytz
from collections import defaultdict

from .actions import Categorizer
from .utils import xpath
from openstates.scrape import Scraper, Bill, VoteEvent as Vote
from utils import LXMLMixin

import lxml.etree
import lxml.html


class WABillScraper(Scraper, LXMLMixin):
    # TODO:
    # - only on passed bills
    # https://wslwebservices.leg.wa.gov/legislationservice.asmx/GetSessionLawChapter
    # https://wslwebservices.leg.wa.gov/legislationservice.asmx?op=GetRcwCitesAffected
    # https://app.leg.wa.gov/RCW/default.aspx?cite=4.48
    # API Docs: http://wslwebservices.leg.wa.gov/legislationservice.asmx

    _base_url = "https://wslwebservices.leg.wa.gov/legislationservice.asmx"
    categorizer = Categorizer()
    _subjects = defaultdict(list)

    _chamber_map = {"House": "lower", "Senate": "upper", "Joint": "joint"}

    _bill_id_list = []
    versions = {}
    _legislation_by_year = {}
    _legislation = None
    _status_changes = None

    _TZ = pytz.timezone("US/Eastern")

    vers_groups_re = re.compile(
        r"""(?x)
        ^(\d+)  # Bill number
        (-S(\d)?)?  # Substitution indicator
        (\.E(\d)?)?  # Engrossment indicator
        \s?(?:.*?)  # Document name, only for some types
        \.htm$"""
    )
    doc_groups_re = re.compile(
        r"""(?x)
        (?:[[A-Z]+]){0,1} # Occasional doc doesnt start with number
        (\d+)  # Bill number
        (-S(\d)?)?  # Substitution indicator
        (\.E(\d)?)?  # Engrossment indicator
        \s?(.*?)  # Document name
        \.htm$"""
    )
    norm_bill_id_re = re.compile(r"(?:S|H)(?:B|CR|JM|JR|R) \d+")
    action_year_re = re.compile(r"\d{4}")
    subjects_re = re.compile(r"\w\w \d{4}")

    ORDINALS = {
        "2": "Second",
        "3": "Third",
        "4": "Fourth",
        "5": "Fifth",
        "6": "Sixth",
        "7": "Seventh",
        "8": "Eighth",
        "9": "Ninth",
        "": "",
    }

    def build_subject_mapping(self, year):
        # no need to run this more than once
        if len(self._subjects) > 0:
            return

        url = "http://apps.leg.wa.gov/billsbytopic/Results.aspx?year=%s" % year
        html = self.get(url).text
        doc = lxml.html.fromstring(html)
        doc.make_links_absolute("http://apps.leg.wa.gov/billsbytopic/")

        subject = ""

        for row in doc.xpath("//table[@style='width: 100%']/tr"):
            if row.xpath("td[@colspan='2']/a/b"):
                subject = row.xpath("td[@colspan='2']/a/b/text()")[0].strip()
                self.info(subject)
                continue
            if row.xpath("td[2]/a[contains(@href,'billsummary')]"):
                link_text = row.xpath("td[2]/a[contains(@href,'billsummary')]/text()")[
                    0
                ].strip()
                subjects_match = self.subjects_re.match(link_text)
                if subjects_match:
                    self._subjects[subjects_match.group()].append(subject)

    def _load_versions(self, chamber):
        base_url = "http://lawfilesext.leg.wa.gov/Biennium/{}/Htm/Bills/".format(
            self.biennium
        )
        bill_types = {
            "Bills": "B",
            "Resolutions": "R",
            "Concurrent Resolutions": "CR",
            "Joint Memorials": "JM",
            "Joint Resolutions": "JR",
            "Passed Legislature": "B",
        }
        chamber = {"lower": "House", "upper": "Senate"}[chamber]

        for bill_type in bill_types:
            try:
                doc = self.lxmlize(base_url + chamber + " " + bill_type)
            except scrapelib.HTTPError:
                return
            documents = doc.xpath("//a")[1:]
            for document in documents:
                (link,) = document.xpath("@href")
                (text,) = document.xpath("text()")
                (
                    bill_num,
                    is_substitute,
                    substitute_num,
                    is_engrossed,
                    engrossed_num,
                ) = self.vers_groups_re.search(text).groups()

                bill_id = chamber[0] + bill_types[bill_type] + " " + bill_num

                if bill_type == "Passed Legislature":
                    name = "Passed Legislature"
                else:
                    name = bill_type[:-1]

                if is_substitute:
                    name = f"Substitute {name}"
                    if substitute_num:
                        name = " ".join([self.ORDINALS[substitute_num], name])
                if is_engrossed:
                    name = f"Engrossed {name}"
                    if engrossed_num:
                        name = " ".join([self.ORDINALS[engrossed_num], name])

                if not self.versions.get(bill_id):
                    self.versions[bill_id] = []

                self.versions[bill_id].append(
                    {"note": name, "url": link, "media_type": "text/html"}
                )
                pdf_url = link.replace("/Htm/", "/Pdf/").replace(".htm", ".pdf")
                self.versions[bill_id].append(
                    {"note": name, "url": pdf_url, "media_type": "application/pdf"}
                )

    def _load_documents(self, chamber):
        chamber = {"lower": "House", "upper": "Senate"}[chamber]

        document_types = ["Amendments", "Bill Reports", "Digests"]
        for doctype in document_types:
            url = "http://lawfilesext.leg.wa.gov/Biennium/{0}/Htm/{1}/{2}/".format(
                self.biennium, doctype, chamber
            )

            try:
                doc = self.lxmlize(url)
            except scrapelib.HTTPError:
                return

            documents = doc.xpath("//a")[1:]
            for document in documents:
                (link,) = document.xpath("@href")
                (text,) = document.xpath("text()")

                (
                    bill_number,
                    is_substitute,
                    substitute_num,
                    is_engrossed,
                    engrossed_num,
                    document_title,
                ) = self.doc_groups_re.search(text).groups()

                if doctype == "Amendments":
                    name = "Amendment {}".format(document_title[4:])

                elif doctype == "Bill Reports":
                    name = " ".join(
                        [
                            x
                            for x in [
                                "Report",
                                "for" if (is_substitute or is_engrossed) else "",
                                self.ORDINALS[engrossed_num] if engrossed_num else "",
                                "Engrossed" if is_engrossed else "",
                                self.ORDINALS[substitute_num] if substitute_num else "",
                                "Substitute" if is_substitute else "",
                            ]
                            if x.strip()
                        ]
                    )

                elif doctype == "Digests":
                    name = "Digest"
                    if is_substitute:
                        name = "Digest for Substitute"
                        if substitute_num:
                            name = "Digest for {} Substitute".format(
                                self.ORDINALS[substitute_num]
                            )

                if not self.documents.get(bill_number):
                    self.documents[bill_number] = []
                self.documents[bill_number].append(
                    {"note": name, "url": link, "media_type": "text/html"}
                )

    def get_prefiles(self, chamber, session, year):
        # The prefiled.aspx page is now rendered client-side, so use the API.
        # GetPreFiledLegislationInfo takes no year and returns whatever is
        # currently prefiled, so keep only bills from this session's biennium.
        try:
            url = "%s/GetPreFiledLegislationInfo" % self._base_url
            page = lxml.etree.fromstring(self.get(url).content)

            for leg_info in xpath(page, "//wa:LegislationInfo"):
                if xpath(leg_info, "string(wa:Biennium)") != self.biennium:
                    continue
                # Skip gubernatorial appointments
                if xpath(leg_info, "number(wa:BillNumber)") >= 9000:
                    continue

                bill_id = xpath(leg_info, "string(wa:BillId)")
                bill_id_norm = self.norm_bill_id_re.findall(bill_id)
                if not bill_id_norm:
                    self.warning("illegal prefiled bill_id %s" % bill_id)
                    continue
                self._bill_id_list.append(bill_id_norm[0])
        except (scrapelib.HTTPError, Exception) as e:
            self.warning(
                "Unable to scrape prefiled bills for session {}, error {}".format(
                    session, e
                )
            )

        return self._bill_id_list

    def scrape(self, chamber=None, session=None):
        chambers = [chamber] if chamber else ["upper", "lower"]

        year = int(session[0:4])

        self.biennium = "%s-%s" % (session[0:4], session[7:9])
        self._bill_id_list = self.get_prefiles(chamber, session, year)

        self.documents = {}
        for chamber in chambers:
            self.scrape_chamber(chamber, session)

        # uncomment the line below to scrape a single bill
        # self._bill_id_list = ["HB 1146"]

        # de-dup bill_id
        for bill_id in list(set(self._bill_id_list)):
            yield from self.scrape_bill(chamber, session, bill_id, year)

    def scrape_chamber(self, chamber, session):

        self._load_versions(chamber)
        self._load_documents(chamber)

        # to test a specific bill...
        # yield from self.scrape_bill('lower', '2019-2020', 'HB 2217')

        year = int(session[0:4])

        # first go through API response and get bill list
        current = int(datetime.date.today().year)
        max_year = year if current < year + 1 else year + 1
        for y in (year, max_year):
            # self.build_subject_mapping(y)
            if y not in self._legislation_by_year:
                url = "%s/GetLegislationByYear?year=%s" % (self._base_url, y)
                try:
                    page = self.get(url)
                except scrapelib.HTTPError:
                    continue  # future years.
                self._legislation_by_year[y] = lxml.etree.fromstring(page.content)

            page = self._legislation_by_year[y]
            for leg_info in xpath(page, "//wa:LegislationInfo"):
                bill_id = xpath(leg_info, "string(wa:BillId)")
                bill_num = xpath(leg_info, "number(wa:BillNumber)")
                bill_chamber = xpath(leg_info, "string(wa:OriginalAgency)")
                bill_chamber = self._chamber_map[bill_chamber]

                # Skip gubernatorial appointments
                if bill_num >= 9000:
                    continue
                # skip ballot initiatives
                if bill_id.startswith("SI") or bill_id.startswith("HI"):
                    continue

                if not bill_chamber == chamber:
                    continue

                # normalize bill_id
                bill_id_norm = self.norm_bill_id_re.findall(bill_id)
                if not bill_id_norm:
                    self.warning("illegal bill_id %s" % bill_id)
                    continue

                self._bill_id_list.append(bill_id_norm[0])

    def _legislation_fields(self, leg):
        return [
            xpath(leg, "string(wa:OriginalAgency)"),
            xpath(leg, "string(wa:LongDescription)"),
            xpath(leg, "string(wa:ShortLegislationType/wa:LongLegislationType)"),
        ]

    def scrape_bill(self, chamber, session, bill_id, year):
        bill_num = bill_id.split()[1]
        prefile_year = year - 1
        second_year = year + 1

        if self._legislation is None:
            # the bulk and per-bill endpoints order a bill's versions differently,
            # so only use the bulk record when all versions agree
            self._legislation = {}
            mixed = set()
            url = "%s/GetLegislationIntroducedSince?sinceDate=%s-11-01" % (
                self._base_url,
                prefile_year,
            )
            page = lxml.etree.fromstring(self.get(url).content)
            for leg in xpath(page, "//wa:Legislation"):
                if xpath(leg, "string(wa:Biennium)") != self.biennium:
                    continue
                num = xpath(leg, "string(wa:BillNumber)")
                first = self._legislation.setdefault(num, leg)
                if self._legislation_fields(first) != self._legislation_fields(leg):
                    mixed.add(num)
            for num in mixed:
                del self._legislation[num]

        page = self._legislation.get(bill_num)
        if page is None:
            # resolutions are not in the bulk list
            url = "%s/GetLegislation?biennium=%s&billNumber=%s" % (
                self._base_url,
                self.biennium,
                bill_num,
            )

            page = self.get(url)
            page = lxml.etree.fromstring(page.content)
            page = xpath(page, "//wa:Legislation")[0]

        xml_chamber = xpath(page, "string(wa:OriginalAgency)")
        chamber = self._chamber_map[xml_chamber]

        title = xpath(page, "string(wa:LongDescription)")

        if "TEST BILL FOR" in title.upper():
            self.info("Skipping test bill.")
            return

        bill_type = xpath(
            page, "string(wa:ShortLegislationType/wa:LongLegislationType)"
        )
        bill_type = bill_type.lower()

        if bill_type == "gubernatorial appointment":
            return

        bill = Bill(
            bill_id,
            legislative_session=session,
            chamber=chamber,
            title=title,
            classification=[bill_type],
        )
        fake_source = (
            "https://app.leg.wa.gov/billsummary/"
            f"?BillNumber={bill_num}&Year={session[0:4]}&Initiative=false"
        )

        bill.add_source(fake_source)

        try:
            for version in self.versions[bill_id]:
                bill.add_version_link(
                    note=version["note"],
                    url=version["url"],
                    media_type=version["media_type"],
                )
        except KeyError:
            self.warning("No versions were found for {}".format(bill_id))

        try:
            for document in self.documents[bill_num]:
                bill.add_document_link(
                    note=document["note"],
                    url=document["url"],
                    media_type=document["media_type"],
                )
        except KeyError:
            pass

        self.scrape_sponsors(bill)
        # self.scrape_hearings(bill, bill_num)
        self.scrape_actions(bill, chamber, fake_source, prefile_year, second_year)
        yield from self.scrape_votes(bill)
        bill.subject = list(set(self._subjects[bill_id]))
        yield bill

    def scrape_sponsors(self, bill):
        bill_id = bill.identifier.replace(" ", "%20")

        url = "%s/GetSponsors?biennium=%s&billId=%s" % (
            self._base_url,
            self.biennium,
            bill_id,
        )

        page = self.get(url)
        page = lxml.etree.fromstring(page.content)

        first = True
        for sponsor in xpath(page, "//wa:Sponsor/wa:Name"):
            name = sponsor.text
            spon_type = "primary" if first else "cosponsor"
            bill.add_sponsorship(
                name,
                classification=spon_type,
                entity_type="person",
                primary=spon_type == "primary",
            )
            first = False

    def scrape_hearings(self, bill, bill_num):
        # This is not used at present because it seems to duplicate
        # bill actions found on the bill page itself
        # and is not trivial to deduplicate because of subtle text diffs

        # http://wslwebservices.leg.wa.gov/LegislationService.asmx?op=GetHearings&
        # biennium=2019-20&billNumber=5000
        url = (
            "https://wslwebservices.leg.wa.gov/LegislationService.asmx/GetHearings"
            "?biennium={}&billNumber={}".format(self.biennium, bill_num)
        )
        try:
            page = self.get(url)
        except scrapelib.HTTPError as e:
            self.warning(e)
            return

        page = lxml.etree.fromstring(page.content)
        for hearing in xpath(page, "//wa:Hearing"):
            action_date = xpath(hearing, "string(wa:CommitteeMeeting/wa:Date)")
            action_date = datetime.datetime.strptime(action_date, "%Y-%m-%dT%H:%M:%S")

            # build the time before we convert to utc
            action_time = action_date.strftime("%I:%M %p")

            action_date = self._TZ.localize(action_date)
            action_actor_str = xpath(hearing, "string(wa:CommitteeMeeting/wa:Agency)")
            action_actor = "upper" if action_actor_str == "Senate" else "lower"

            committee_name = xpath(
                hearing,
                "string(wa:CommitteeMeeting/wa:Committees/wa:Committee/wa:Name)",
            )

            # Scheduled for public hearing in the Senate Committee on Law & Justice
            # at 10:00 AM (Subject to change). (Committee Materials)
            action_name = (
                "Scheduled for public hearing in the {} Committee on {} at {}".format(
                    action_actor_str, committee_name, action_time
                )
            )
            bill.add_action(action_name, action_date, chamber=action_actor)

    def scrape_actions(self, bill, chamber, bill_url, prefile_year, second_year):
        # we previously used the API endpoint at
        # http://wslwebservices.leg.wa.gov/legislationservice.asmx/GetLegislativeStatusChangesByBillNumber
        # for this, but it does not provide the actor chamber.

        # prefiled actions have the wrong year on the website some of the time,
        # but correct info in the api
        api_actions = self.scrape_api_actions(bill, prefile_year, second_year)

        page = lxml.html.fromstring(self.get(bill_url).content)
        # there are two "headers" we expect, that should be like
        # 2019 REGULAR SESSION
        # IN THE SENATE
        # ["IN THE SENATE/HOUSE"] is followed by a table of actions
        action_lists = page.xpath("//div[@class='historytable']")

        # first actions table is from chamber of origin
        actor = chamber

        action_year = 0

        became_law = False
        introduced = False

        for action_list in action_lists:
            session_headers = action_list.xpath("preceding-sibling::h3")
            for header in session_headers:
                header_text = header.text_content().lower()

                # handle the session year header
                # action years are in a header YYYY Regular|Special session
                # for a bill with actions that span years, see
                # see https://apps.leg.wa.gov/billsummary?BillNumber=5315&Initiative=false&Year=2019
                if "session" in header_text:
                    action_year = self.action_year_re.search(header_text).group()
                    if action_year is None:
                        self.logger.error(
                            f"Encountered unexpected session header text {header.text_content()} at {bill_url}"
                        )
                    # we continue here to go to the next header
                    # bill actions table is always after a chamber header, not session header
                    continue

            chamber_headers = action_list.xpath("preceding-sibling::h4")
            for header in chamber_headers:
                header_text = header.text_content().lower()
                # Handle the Chamber header
                if "house" in header_text:
                    actor = "lower"
                elif "senate" in header_text:
                    actor = "upper"
                elif "other than legislative" in header_text:
                    actor = "executive"

            # get items in only the FIRST following sibling DIV of class historytable
            rows = action_list.xpath("div")
            action_day_text = ""
            for row in rows:
                # div[1] is the date
                if row.xpath("div[1]")[0].text_content().strip():
                    action_day_text = row.xpath("div[1]")[0].text_content().strip()

                # div[2] is the action description
                raw_action = row.xpath("div[2]")[0]
                for link in raw_action.xpath(".//a"):
                    link.drop_tree()
                raw_action_text = raw_action.text_content()
                action_text = " ".join(
                    [x.strip() for x in raw_action_text.split("\r\n")]
                ).strip()

                action_date = self._TZ.localize(
                    datetime.datetime.strptime(
                        f"{action_day_text} {action_year}", "%b %d %Y"
                    )
                )

                # some actions have the wrong year on the website, but right day
                if action_text in api_actions:
                    api_date = api_actions[action_text]
                    # there might be multiple actions with the same name, but diff dates
                    # we can ignore those, because that won't happen with the prefiles
                    # that we need to correct the date info on
                    if (
                        action_date.month == api_date.month
                        and action_date.day == api_date.day
                    ):
                        action_date = api_date
                    else:
                        action_date = action_date.date()
                else:
                    action_date = action_date.date()

                temp = self.categorizer.categorize(action_text)
                classification = temp["classification"]
                # first reading in the chamber of origin is the introduction. Senate
                # floor resolutions list only their adoption.
                if (
                    not introduced
                    and actor == chamber
                    and (
                        re.match(r"(first reading|read first time)", action_text, re.I)
                        or (not bill.actions and action_text == "Adopted.")
                    )
                ):
                    classification.append("introduction")
                    introduced = True
                action = bill.add_action(
                    description=action_text,
                    date=action_date,
                    chamber=actor,
                    classification=classification,
                )
                for committee in temp.get("committees", []):
                    action.add_related_entity(committee, "organization")

                if "chapter" in action_text.lower():
                    became_law = True
                    self.scrape_chapter(bill)

        self.scrape_cites(bill, became_law)

    def scrape_api_actions(self, bill, prefile_year, second_year):
        api_actions = {}
        bill_num = bill.identifier.split()[1]

        if self._status_changes is None:
            api_url = (
                "https://wslwebservices.leg.wa.gov/legislationservice.asmx/"
                f"GetLegislativeStatusChangesByDateRange?biennium={self.biennium}"
                f"&beginDate={prefile_year}-11-01"
                f"&endDate={second_year}-12-31"
            )
            page = lxml.etree.fromstring(self.get(api_url).content)
            self._status_changes = defaultdict(list)
            for row in xpath(page, "//wa:LegislativeStatus"):
                number = xpath(row, "string(wa:BillId)").split()[-1]
                self._status_changes[number].append(row)

        # the per-bill call lists rows grouped by bill id (HB, SHB, ...) in order
        # of first appearance, then by date; keep that order, since later
        # duplicate action texts overwrite earlier ones below
        rows = self._status_changes.get(bill_num, [])
        bill_ids = list(dict.fromkeys(xpath(r, "string(wa:BillId)") for r in rows))
        rows = sorted(
            rows,
            key=lambda r: (
                bill_ids.index(xpath(r, "string(wa:BillId)")),
                xpath(r, "string(wa:ActionDate)"),
            ),
        )

        for row in rows:
            action_text = xpath(row, "string(wa:HistoryLine)")
            action_date = xpath(row, "string(wa:ActionDate)")
            action_date = datetime.datetime.strptime(
                action_date, "%Y-%m-%dT%H:%M:%S"
            ).date()
            api_actions[action_text] = action_date

        return api_actions

    def scrape_votes(self, bill):
        bill_num = bill.identifier.split()[1]

        url = (
            "https://wslwebservices.leg.wa.gov/legislationservice.asmx/"
            "GetRollCalls?billNumber=%s&biennium=%s" % (bill_num, self.biennium)
        )
        page = self.get(url)
        page = lxml.etree.fromstring(page.content)

        for rc in xpath(page, "//wa:RollCall"):
            motion = xpath(rc, "string(wa:Motion)")
            seq_no = xpath(rc, "string(wa:SequenceNumber)")

            date = xpath(rc, "string(wa:VoteDate)").split("T")[0]
            date = datetime.datetime.strptime(date, "%Y-%m-%d").date()

            yes_count = int(xpath(rc, "string(wa:YeaVotes/wa:Count)"))
            no_count = int(xpath(rc, "string(wa:NayVotes/wa:Count)"))
            abs_count = int(xpath(rc, "string(wa:AbsentVotes/wa:Count)"))
            ex_count = int(xpath(rc, "string(wa:ExcusedVotes/wa:Count)"))

            other_count = abs_count + ex_count

            non_yes_count = no_count + other_count

            agency = xpath(rc, "string(wa:Agency)")
            chamber = {"House": "lower", "Senate": "upper"}[agency]

            vote = Vote(
                chamber=chamber,
                start_date=date,
                motion_text="{} (#{})".format(motion, seq_no),
                result="pass" if yes_count > non_yes_count else "fail",
                bill=bill,
                classification=[],
            )
            vote.set_count("yes", yes_count)
            vote.set_count("no", no_count)
            vote.set_count("other", other_count)
            vote.add_source(
                "https://app.leg.wa.gov/bi/RollCallsOnABill/RollCall"
                f"?biennium={self.biennium}&billNumber={bill_num}&initiative=False"
            )
            vote.add_source(url)
            for sv in xpath(rc, "wa:Votes/wa:Vote"):
                name = xpath(sv, "string(wa:Name)")
                vtype = xpath(sv, "string(wa:VOte)")

                if vtype == "Yea":
                    vote.yes(name)
                elif vtype == "Nay":
                    vote.no(name)
                else:
                    vote.vote("other", name)

            yield vote

    def _get_xml_once(self, url, expected_error=None):
        # a 500 containing expected_error means no data
        try:
            resp = requests.get(url, timeout=self.timeout)
            if expected_error and expected_error in resp.text:
                return None
            resp.raise_for_status()
            return lxml.etree.fromstring(resp.content)
        except (requests.exceptions.RequestException, lxml.etree.XMLSyntaxError):
            pass
        try:
            return lxml.etree.fromstring(self.get(url).content)
        except (scrapelib.HTTPError, lxml.etree.XMLSyntaxError) as e:
            self.warning(f"Skipping {url}: {e}")
            return None

    def scrape_chapter(self, bill):
        # https://wslwebservices.leg.wa.gov/legislationservice.asmx/GetSessionLawChapter
        # session laws are filed under the version that passed (e.g. ESSB 5167),
        # which is the bill id on the "Chapter ..." status row
        bill_ids = [
            xpath(r, "string(wa:BillId)")
            for r in self._status_changes.get(bill.identifier.split()[1], [])
            if xpath(r, "string(wa:HistoryLine)").startswith("Chapter ")
        ]
        bill_id = (bill_ids[-1] if bill_ids else bill.identifier).replace(" ", "%20")
        url = (
            "https://wslwebservices.leg.wa.gov/legislationservice.asmx/"
            "GetSessionLawChapter?billId=%s&biennium=%s" % (bill_id, self.biennium)
        )
        # WA fires a 500 error if there's no sessions laws for a bill
        self.info(url)
        page = self._get_xml_once(url, "No session law data found")
        if page is None:
            return

        year = xpath(page, "string(wa:Year)").strip()
        chapter = xpath(page, "string(wa:ChapterNumber)").strip()
        effective = xpath(page, "string(wa:EffectiveDate)").strip()
        effective = effective.split("T")[
            0
        ]  # ignore the always zero time component of date
        bill.add_citation(
            f"WA {year} Laws",
            f"Chapter {chapter}",
            citation_type="chapter",
            url="https://leg.wa.gov/CodeReviser/Pages/SessionLaw/"
            f"{year}%20Session%20Laws.aspx",
            effective=effective,
        )

    def scrape_cites(self, bill, became_law=False):
        # https://wslwebservices.leg.wa.gov/legislationservice.asmx/GetRcwCitesAffected
        bill_id = bill.identifier.replace(" ", "%20")

        url = (
            "https://wslwebservices.leg.wa.gov/legislationservice.asmx/"
            "GetRcwCitesAffected?billId=%s&biennium=%s" % (bill_id, self.biennium)
        )

        self.info(url)
        page = self._get_xml_once(url)
        if page is None:
            return
        for row in xpath(page, "//wa:RcwCiteAffected"):
            cite = xpath(row, "string(wa:RcwCite)").strip()

            if became_law:
                bill.add_citation(
                    "Revised Code of Washington",
                    cite,
                    citation_type="final",
                    url=f"https://app.leg.wa.gov/RCW/default.aspx?cite={cite}",
                )
            else:
                bill.add_citation(
                    "Revised Code of Washington",
                    cite,
                    citation_type="proposed",
                    url=f"https://app.leg.wa.gov/RCW/default.aspx?cite={cite}",
                )
