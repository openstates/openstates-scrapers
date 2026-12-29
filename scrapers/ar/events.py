import re
import datetime
import dateutil.parser
import lxml
import pytz
from openstates.scrape import Scraper, Event
from openstates.exceptions import EmptyScrape
from utils.events import match_coordinates
from spatula import PdfPage, URL


# usage:
#  PYTHONPATH=scrapers uv run os-update va events --scrape start=YYYY-mm-dd end=YYYY-mm-dd
class AREventScraper(Scraper):
    _tz = pytz.timezone("America/Chicago")
    date_format = "%Y-%m-%d"

    def scrape(self, start=None, end=None):
        start_date = start or datetime.datetime.now().strftime(self.date_format)

        # default to 90 days if no end
        end_date = end or (
            datetime.datetime.now() + datetime.timedelta(days=90)
        ).strftime(self.date_format)

        url = f"https://www.arkleg.state.ar.us/Calendars/Meetings?tbType=&meetingStartDate={start_date}&meetingEndDate={end_date}"

        page = self.get(url).content
        page = lxml.html.fromstring(page)
        page.make_links_absolute(url)

        event_count = 0

        for row in page.xpath(
            "//div[@id='meetingBodyWrapper']/div[contains(@class,'row')]"
        ):
            row_class = row.xpath("@class")[0]
            if "tableSectionHeader" in row_class:
                day = row.xpath("div/text()")[0].strip()
                continue

            time = row.xpath("div[contains(@class,'timeRow')]/b/text()")[0].strip()
            if "no meeting" in time.lower() or "cancelled" in time.lower():
                continue

            if "upon adjournment" in time.lower():
                time = "1:00 PM"

            title = row.xpath("div[2]/b")[0].text_content().strip()

            if "call of the chair" in time.lower():
                time = ""
            elif re.findall(r"\d+:\d+\s*[A|P]M", time):
                times = re.findall(r"\d+:\d+\s*[A|P]M", time)
                time = times[0]
            else:
                self.warning(f"Unable to determine time for {time}, skipping")
                continue

            when = dateutil.parser.parse(f"{day} {time}")
            when = self._tz.localize(when)

            location = row.xpath("div[2]/text()")[1].strip()

            if location == "":
                self.warning(f"Skipping {title} due to no location")
                continue

            if re.match(r"(.*)MAC\s*$", location):
                location = re.sub(
                    "MAC",
                    "Arkansas Multi-Agency Complex, 1 Capitol Mall, Little Rock, AR 72201",
                    location,
                )
            elif re.match(r"^Room\s.*$", location, flags=re.IGNORECASE) or re.match(
                "^(House|Senate) Chamber", location, flags=re.IGNORECASE
            ):
                location = f"{location}, Arkansas State Capitol, 500 Woodlane St, Little Rock, AR 72201"

            event = Event(
                name=title,
                start_date=when,
                location_name=location,
                description="",
            )
            event.add_source("https://www.arkleg.state.ar.us/Calendars/Meetings")

            if row.xpath(".//a[starts-with(@aria-label,'Agenda PDF')]"):
                agenda_url = row.xpath(
                    ".//a[starts-with(@aria-label,'Agenda PDF')]/@href"
                )[0]
                event.add_document("Agenda", agenda_url, media_type="application/pdf")

                # Scrape bill ids from agenda pdf
                for bill in Agenda(source=URL(agenda_url)).do_scrape(scraper=self):
                    event.add_bill(bill)

            if row.xpath(".//a[starts-with(@aria-label,'Play Video')]"):
                video_url = row.xpath(
                    ".//a[starts-with(@aria-label,'Play Video')]/@href"
                )[0]
                event.add_media_link(
                    "Video of Hearing", video_url, media_type="text/html"
                )

            if row.xpath("div[2]/b/a"):
                event.add_committee(title, note="host")

            match_coordinates(
                event,
                {
                    "1 capitol mall": ("34.74710754332397", "-92.290421823471"),
                    "500 woodlane": ("34.74640441284063", "-92.2895327976071"),
                },
            )

            event_count += 1
            yield event
            
        if event_count == 0:
            raise EmptyScrape


class Agenda(PdfPage):
    def process_page(self):
        # Search for bill ids in text
        matches = re.findall(
            r"((SB|HB|SR|HR)\d+)",
            self.text,
        )

        # Remove duplicates
        matches = list(set(matches))

        # Yield results, ignoring an a duplicate part of the regex
        for m, _ in matches:
            # Add in space between letters and numbers
            yield f"{m[:2]} {m[2:]}"
