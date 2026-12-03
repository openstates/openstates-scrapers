import datetime
import dateutil.parser
import json
import re

from utils import LXMLMixin
from utils.events import match_coordinates
from utils.media import get_media_type
from openstates.exceptions import EmptyScrape
from openstates.scrape import Scraper, Event

# ---------------------------------------------------------------------------
# NOTE (2026-12-02): Alabama migrated their legislature website from
#   https://alison.legislature.state.al.us
# to:
#   https://alaleg.gov


class ALEventScraper(Scraper, LXMLMixin):
    def scrape(self, start=None):
        gql_url = "https://alaleg.gov/graphql"

        headers = {
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Content-Type": "application/json",
            "Origin": "https://alaleg.gov",
            "Referer": "https://alaleg.gov/",
            # Required: the new backend 403s any request missing this header.
            "X-Requested-With": "XMLHttpRequest",
        }

        if start is None:
            # start from the first of the current month
            start = datetime.datetime.today().replace(day=1).strftime("%Y-%m-%d")

        query = (
            'query meetings($body: OrganizationBody, $autoScroll: Boolean!) {\n  meetings(\n    where: {body: {eq: $body}, startDate: {gte: "'
            + start
            + '"}}\n  ) {\n    data {\n      id\n      startDate\n      startTime\n      locationName\n      title\n      description\n      body\n      hasPublicHearing\n      hasLivestream\n      livestream {\n        embedHtml\n      }\n      committeeName\n      agendaUrl\n      agendaItems @skip(if: $autoScroll) {\n        id\n        instrumentNbr\n        shortTitle\n        matter\n        recommendation\n        hasPublicHearing\n        sponsor {\n          fullName\n        }\n        __typename\n      }\n      __typename\n    }\n    count\n    __typename\n  }\n}'
        )

        json_data = {
            "query": query,
            "operationName": "meetings",
            "variables": {
                "autoScroll": False,
            },
        }

        page = self.post(gql_url, headers=headers, json=json_data, verify=False)
        page = json.loads(page.content)

        if len(page["data"]["meetings"]["data"]) == 0:
            raise EmptyScrape

        event_keys = set()

        for row in page["data"]["meetings"]["data"]:
            event_date = dateutil.parser.parse(row["startDate"])
            event_title = row["title"]
            event_location = row["locationName"]

            if event_location.startswith("Room"):
                event_location = (
                    f"11 South Union St, Montgomery, AL 36130. {event_location}"
                )
            event_desc = row["description"] or ""

            event_key = f"{event_title}#{event_location}#{event_date}"

            if event_key in event_keys:
                continue

            event_keys.add(event_key)

            status = "tentative"

            if "cancelled" in event_title.lower():
                status = "cancelled"

            event = Event(
                start_date=event_date,
                name=event_title,
                location_name=event_location,
                description=event_desc,
                status=status,
            )
            event.dedupe_key = event_key

            match_coordinates(
                event, {"11 south union": (32.37707594063977, -86.29919861850152)}
            )

            for agenda in row["agendaItems"]:
                event.add_bill(agenda["instrumentNbr"])

            if row["agendaUrl"]:
                mime = get_media_type(row["agendaUrl"], default="text/html")
                event.add_document(
                    "Agenda", row["agendaUrl"], media_type=mime, on_duplicate="ignore"
                )

            com = row["committeeName"]
            if com:
                com = f"{row['body']} {com}"
                com = (
                    com.replace("- House", "")
                    .replace("- Senate", "")
                    .replace("(House)", "")
                    .replace("(Senate)", "")
                )
                event.add_committee(com)

            # Live meetings expose an `embedHtml` field containing a Vimeo
            # iframe embed, e.g.:
            #   <iframe src="https://vimeo.com/event/47069/embed" ...>
            # Extract the iframe `src` URL for add_source() rather than
            # constructing a URL by hand (the old `/live-stream?...` URL
            # pattern no longer exists on the new domain).
            if row["hasLivestream"] and row.get("livestream"):
                embed_html = row["livestream"].get("embedHtml") or ""
                match = re.search(r'src="([^"]+)"', embed_html)
                if match:
                    event.add_source(match.group(1))

            event.add_source("https://alaleg.gov/schedule/meetings")
            yield event
