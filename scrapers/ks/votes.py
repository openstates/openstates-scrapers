import datetime
import re
import time
from collections import Counter

import lxml.html
import requests
import scrapelib

from openstates.scrape import Scraper, VoteEvent


class KSVoteScraper(Scraper):
    BASE_URL = "https://www.kslegislature.gov"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.full_names = {}

    def get_full_name(self, member_path):
        """Name from a member's own page, e.g. "J.R. Claeys", or None."""
        if member_path not in self.full_names:
            url = f"{self.BASE_URL}{member_path}"
            try:
                page = lxml.html.fromstring(self.get(url, timeout=60).text)
            except (scrapelib.HTTPError, requests.exceptions.RequestException) as e:
                self.warning(f"No member page at {url}: {e}")
                return None
            self.full_names[member_path] = page.xpath(
                "string(//h2[contains(@class,'leg-hero-title')])"
            ).strip()
        return self.full_names[member_path]

    def scrape(self, session=None):
        meta = next(
            each
            for each in self.jurisdiction.legislative_sessions
            if each["identifier"] == session
        )

        # Kansas' redesigned site stores votes under biennium-specific
        # URLs such as:
        #   /b2025_26/votes/
        #   /b2023_24/votes/
        #
        # Convert the OpenStates session identifier (2025-2026)
        # into the site biennium format (b2025_26).
        years = meta["identifier"].split("-")
        biennium = f"b{years[0]}_{years[1][-2:]}"

        page = 1

        while True:
            # Vote listings are loaded via the HTMX fragment endpoint.
            # Paginate until no vote rows are returned.
            list_url = (
                f"{self.BASE_URL}/{biennium}/votes/fragment/?page={page}&per_page=20"
            )

            response = self.get(list_url)

            doc = lxml.html.fromstring(response.text)

            vote_rows = doc.xpath("//tr[@data-href]")

            if not vote_rows:
                break

            for row in vote_rows:
                bill = row.xpath(".//td[@data-label='Measure']//a/text()")
                bill = bill[0].strip() if bill else None

                vote_url = row.attrib["data-href"]

                if not vote_url.startswith("http"):
                    vote_url = f"{self.BASE_URL}{vote_url}"

                yield from self.parse_vote(
                    bill,
                    vote_url,
                    session,
                )

            # Past the last page the site keeps returning the last page's
            # rows, so stop when there is no link to the next page.
            if not doc.xpath(f'//a[contains(@hx-get, "?page={page + 1}&")]'):
                break

            page += 1

    def parse_vote(self, bill, link, session):
        response = None

        # Kansas occasionally resets SSL connections while processing
        # large numbers of requests. Retry before skipping a vote.
        for attempt in range(10):
            try:
                response = self.get(
                    link,
                    timeout=60,
                )
                break

            except scrapelib.HTTPError as e:
                # a 404 or a 5xx scrapelib already retried won't come good
                self.warning(f"Skipping vote: {e}")
                return
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
            ) as e:
                self.warning(f"Attempt {attempt + 1}/10 failed for {link}: {e}")
                time.sleep(10)

        if response is None:
            self.warning(f"Skipping vote after repeated failures: {link}")
            return

        text = response.text

        if "Page Not Found" in text or "Page Unavailable" in text:
            self.warning(f"Missing vote page: {link}")
            return

        if "502: Bad gateway" in text:
            self.warning(f"Bad gateway error, skipping {bill} at {link}")
            return

        doc = lxml.html.fromstring(text)

        # The motion ("Motion to advance to Emergency Final Action failed;")
        # is the hero's "list-hero-sub" paragraph; the short-title span holds
        # the bill's title.
        motion_text = (
            doc.xpath("string(//p[contains(@class,'list-hero-sub')])")
            .strip()
            .rstrip(";")
        )

        if not motion_text:
            motion_text = doc.xpath(
                "string(//span[contains(@class,'vote-hero-shorttitle')])"
            ).strip()

        # Fall back to the roll call heading so votes are never emitted with
        # an empty motion_text.
        if not motion_text:
            motion_text = doc.xpath(
                "string(//h1[contains(@class,'list-hero-title')])"
            ).strip()

        chamber_text = doc.xpath(
            "string(//span[contains(@class,'list-kicker')])"
        ).strip()

        vote_date = None

        # Vote metadata contains both icon text and actual date text,
        # e.g. "event April 10, 2026". Extract only the date portion.
        for item in doc.xpath("//span[contains(@class,'vote-hero-meta-item')]"):
            item_text = " ".join(item.xpath(".//text()")).strip()

            match = re.search(
                r"([A-Za-z]+ \d{1,2}, \d{4})",
                item_text,
            )

            if match:
                vote_date = datetime.datetime.strptime(
                    match.group(1),
                    "%B %d, %Y",
                )
                break

        if vote_date is None:
            self.warning(f"No date found for {link}")
            return

        chamber = "upper" if "Senate" in chamber_text else "lower"

        yes_count = 0
        no_count = 0
        absent_count = 0

        # Kansas displays tally counts as:
        #   Yea
        #   Nay
        #   Other
        #
        # The "Other" bucket currently corresponds to absent members.
        for box in doc.xpath("//div[contains(@class,'vote-tally-num')]"):
            label = (
                box.xpath("string(.//span[contains(@class,'vote-tally-num-label')])")
                .strip()
                .lower()
            )

            value_text = box.xpath(
                "string(.//span[contains(@class,'vote-tally-num-value')])"
            ).strip()

            try:
                count = int(value_text)
            except ValueError:
                continue

            if label == "yea":
                yes_count = count
            elif label == "nay":
                no_count = count
            elif label == "other":
                absent_count = count

        members = doc.xpath("//li[contains(@class,'vote-member')]")

        if not members:
            self.warning(f"No votes found for {link}")
            return

        vote = VoteEvent(
            bill=bill,
            # without it the bill pseudo id's chamber is "legislature", which
            # matches no KS bill, so the import rejects the vote
            bill_chamber="upper" if bill and bill.startswith("S") else "lower",
            start_date=vote_date.strftime("%Y-%m-%d"),
            chamber=chamber,
            motion_text=motion_text,
            legislative_session=session,
            result=(
                "fail"
                if re.search(r"\bfailed\b", motion_text, re.IGNORECASE)
                or yes_count <= no_count
                else "pass"
            ),
            classification="passage",
        )

        vote.dedupe_key = link

        vote.set_count("yes", yes_count)
        vote.set_count("no", no_count)
        vote.set_count("absent", absent_count)

        vote.add_source(link)

        # Members are listed by surname, plus an initial if two share it. Joe and
        # J.R. Claeys were both "Sen. J. Claeys" in 2025, so when two members on
        # a roll share a name, only the links to their pages tell them apart.
        name_link = ".//span[contains(@class,'vote-member-name')]//a"
        names = [member.xpath(f"string({name_link})").strip() for member in members]
        name_counts = Counter(names)

        # Individual member votes are stored as:
        #   data-status="yea"
        #   data-status="nay"
        #   data-status="absent"
        for member, name in zip(members, names):
            status = member.attrib.get(
                "data-status",
                "",
            ).lower()

            if name_counts[name] > 1:
                member_path = member.xpath(f"string({name_link}/@href)")
                name = self.get_full_name(member_path) or name

            # Remove chamber prefix to match legislator names
            # already present in OpenStates.
            name = re.sub(
                r"^(Rep\.|Sen\.)\s*",
                "",
                name,
            )

            if status == "yea":
                vote.vote("yes", name)
            elif status == "nay":
                vote.vote("no", name)
            elif status == "absent":
                vote.vote("absent", name)
            else:
                vote.vote("other", name)

        yield vote
