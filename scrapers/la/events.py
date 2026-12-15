import re
import pytz
import datetime
import dateutil.parser
import lxml.html
import scrapelib
from openstates.scrape import Scraper, Event
from openstates.exceptions import EmptyScrape, ScrapeError
from utils import LXMLMixin


class LAEventScraper(Scraper, LXMLMixin):
    _tz = pytz.timezone("America/Chicago")

    def scrape(self, chamber=None):
        event_count = 0
        # Meetings scraped from ByCmte, keyed for matching against the House
        # schedule, so a meeting listed on both pages yields a single event.
        seen = {}
        bycmte_events = []

        # ByCmte is the primary copy: during session its agenda pages carry
        # bill-level agenda items. Its events are held back until the House
        # schedule has been read, because a matching House row adds its
        # agenda PDF to the ByCmte event (ByCmte events often have none).
        url = "https://www.legis.la.gov/legis/ByCmte.aspx"

        page = self.get(url).text
        page = lxml.html.fromstring(page)
        page.make_links_absolute(url)

        for link in page.xpath("//a[contains(@href, 'Agenda.aspx')]"):
            for event in self.scrape_meeting(link.attrib["href"]):
                host = event.participants[0]["name"]
                start = event.start_date.date() if event.all_day else event.start_date
                seen[self._meeting_key(host, start)] = event
                bycmte_events.append(event)

        for event in self.scrape_house_weekly_schedule(seen):
            event_count += 1
            yield event

        for event in bycmte_events:
            event_count += 1
            yield event

        # Between sessions there can be weeks with no posted meetings at all.
        # Report that as an empty scrape rather than letting the framework
        # fail the run with "no objects returned".
        if event_count == 0:
            raise EmptyScrape

    @staticmethod
    def _meeting_key(committee_name, start):
        """Key for matching one meeting across sources: the committee name,
        normalised for case, whitespace and curly apostrophes, plus a start
        datetime (or a date, for all-day meetings)."""
        name = " ".join(committee_name.replace("’", "'").lower().split())
        return (name, start)

    def scrape_bills(self, line):
        ret = []
        for blob in [x.strip() for x in line.split(",")]:
            if blob == "":
                continue

            if blob[0] in ["H", "S", "J"] and blob[1] in ["R", "M", "B", "C"]:
                blob = blob.replace("-", "")
                ret.append(blob)
        return ret

    @staticmethod
    def _first_text(page, xpath):
        """First non-blank text node matching ``xpath``, stripped, or None."""
        for text in page.xpath(xpath):
            if text.strip():
                return text.strip()
        return None

    def scrape_meeting(self, url):
        # One broken or unreachable agenda page must not fail the whole run:
        # warn and skip it instead.
        try:
            page = self.get(url).text
        except scrapelib.HTTPError as exc:
            self.warning("Skipping agenda page %s: %s" % (url, exc))
            return
        page = lxml.html.fromstring(page)
        page.make_links_absolute(url)
        title = self._first_text(page, "//a[@id='linkTitle']//text()")
        date = self._first_text(page, "//span[@id='lDate']/text()")
        if not title or not date:
            self.warning("Skipping agenda page %s: no committee title or date" % url)
            return
        # A missing time is treated like "TBA" below; a missing location gets
        # the placeholder used across these scrapers.
        time = self._first_text(page, "//span[@id='lTime']/text()") or ""
        location = (
            self._first_text(page, "//span[@id='lLocation']/text()") or "See Agenda"
        )

        substs = {"AM": ["A.M.", "a.m."], "PM": ["P.M.", "p.m.", "Noon"]}

        for key, values in substs.items():
            for value in values:
                time = time.replace(value, key)

        # Make sure there's a space between the time's minutes and its AM/PM
        if re.search(r"(?i)\d[AP]M$", time):
            time = time[:-2] + " " + time[-2:]

        # manual fix for https://www.legis.la.gov/legis/Agenda.aspx?m=24770
        time = re.sub(r"^130  PM", "1:30 PM", time)

        try:
            if not time or re.search("UPON ADJ|TBA", " ".join(time.split()).upper()):
                all_day = True
                when = datetime.datetime.strptime(date, "%B %d, %Y")
            else:
                all_day = False
                when = dateutil.parser.parse(f"{date} {time}".strip())
        except (ValueError, OverflowError) as exc:
            self.warning(
                "Skipping agenda page %s: can't parse %r %r: %s"
                % (url, date, time, exc)
            )
            return

        # when = self._tz.localize(when)

        description = "Meeting on %s of the %s" % (date, title)

        event = Event(
            name=description,
            start_date=self._tz.localize(when),
            location_name=location,
            all_day=all_day,
        )
        event.add_source(url)

        event.add_participant(title, note="host", type="committee")

        trs = iter(page.xpath("//tr[@valign='top']"))
        # Skip the header row. The default matters: a bare next() on a page
        # with no rows raises StopIteration, which inside a generator becomes
        # a RuntimeError that fails the run.
        next(trs, None)

        for tr in trs:
            try:
                _, _, bill, whom, descr = tr.xpath("./td")
            except ValueError:
                continue

            bill_title = bill.text_content()

            if "S" in bill_title or "H" in bill_title:
                item = event.add_agenda_item(descr.text_content())
                item.add_bill(bill_title)
            else:
                continue

        yield event

    def _infer_upcoming_datetime(self, date_str, time_str):
        """Return a naive datetime for a yearless "Dec 17" / "10:00 AM" pair
        from the House's upcoming-meetings list.

        The list only shows upcoming meetings, so a date that lands well in
        the past with the current year belongs to next year (e.g. "Jan 6"
        scraped in December). The 30-day slack keeps a meeting from earlier
        today, or one left on a stale page, in the current year. "Now" is
        taken in Louisiana time, not the server's. Each candidate year is
        parsed separately so Feb 29 resolves to the next leap year rather
        than failing in a non-leap current year.
        """
        now = datetime.datetime.now(self._tz).replace(tzinfo=None)
        cutoff = now - datetime.timedelta(days=30)
        for year in (now.year, now.year + 1):
            try:
                when = datetime.datetime.strptime(
                    f"{date_str} {year} {time_str}", "%b %d %Y %I:%M %p"
                )
            except ValueError:
                continue
            if when >= cutoff:
                return when
        return None

    def scrape_house_weekly_schedule(self, seen=None):
        """Scrape the Louisiana House of Representatives' weekly committee
        schedule. The page was redesigned in 2024-2025; it now exposes upcoming
        meetings as rows inside the ``#schedule-upcoming`` section using
        ASP.NET ListView-generated spans whose IDs look like
        ``body_ListView3_UpcomingCommitteeNameLabel_<n>`` and
        ``body_ListView3_UpcomingDateTimeLabel_<n>`` (the ``ListView3`` part
        is ASP.NET numbering and is not relied on). The datetime label has
        the form ``"Dec 17, 10:00 AM, HCR-1"`` (date, time, location) but
        location may be omitted. An optional PDF agenda link is rendered as
        ``<a aria-label="Agenda PDF">``.

        ``seen`` maps meeting keys (see ``_meeting_key``) to events already
        scraped from ByCmte. A matching row produces no event of its own; its
        agenda PDF is added to the ByCmte event instead.
        """
        seen = seen or {}
        url = "https://house.louisiana.gov/H_Sched/Hse_MeetingSchedule.aspx"
        page = self.lxmlize(url)

        # A missing section means the page layout changed: fail loudly rather
        # than report an empty week.
        sections = page.xpath("//section[@id='schedule-upcoming']")
        if not sections:
            raise ScrapeError(
                "Upcoming meetings section not found on %s; page layout changed?" % url
            )

        # Each upcoming meeting is keyed off its committee-name span. Match on
        # the meaningful part of the ID, not the ListView number, which
        # ASP.NET can renumber.
        name_spans = sections[0].xpath(
            ".//span[contains(@id, 'UpcomingCommitteeNameLabel_')]"
        )

        if not name_spans:
            self.info("No upcoming House committee meetings listed on %s" % url)
            return

        for name_span in name_spans:
            # The row's other spans share the name span's ID apart from the
            # label name, so derive their IDs from it.
            name_id = name_span.get("id", "")
            dt_id = name_id.replace("CommitteeNameLabel_", "DateTimeLabel_")
            dt_spans = page.xpath(f"//span[@id='{dt_id}']")
            if not dt_spans:
                self.warning("Missing datetime span for committee row %s" % name_id)
                continue

            committee_name = name_span.text_content().strip()
            datetime_text = dt_spans[0].text_content().strip()
            if not committee_name or not datetime_text:
                continue

            # Skip rows carrying a notice in the row's error label (e.g. a
            # cancellation). It is empty for meetings that are going ahead.
            error_id = name_id.replace("CommitteeNameLabel_", "ErrorLabel_")
            error_text = " ".join(
                s.text_content().strip()
                for s in page.xpath(f"//span[@id='{error_id}']")
            ).strip()
            if error_text:
                self.info(
                    "Skipping %s (%s): %s" % (committee_name, datetime_text, error_text)
                )
                continue

            # Only keep meetings with a posted agenda PDF, as the scraper did
            # before the page redesign: an agenda means the meeting has been
            # formally noticed, while rows without one are still tentative.
            # The link is an <a aria-label="Agenda PDF"> inside this meeting's
            # own wrapper (div.border-bottom). Search only within that wrapper:
            # searching any higher reaches the container that holds every
            # meeting and would find another meeting's agenda.
            meeting_rows = name_span.xpath(
                "./ancestor::div[contains(concat(' ', normalize-space(@class), ' '),"
                " ' border-bottom ')][1]"
            )
            if not meeting_rows:
                self.warning("Could not find meeting row for %s" % committee_name)
                continue
            agenda_links = meeting_rows[0].xpath(
                ".//a[@aria-label='Agenda PDF' and @href]"
            )
            if not agenda_links:
                continue  # no agenda posted yet
            agenda_url = agenda_links[0].get("href")

            # Expected format: "Dec 17, 10:00 AM, HCR-1" where the location is
            # optional. The parser for the old table layout skipped entries
            # containing "@" as having no time; what those entries looked like
            # is not recorded. The skip is kept, but logged so the format can
            # be checked if it turns up on the new page.
            if "@" in datetime_text:
                self.info(
                    "Skipping %s: entry %r has no parseable time"
                    % (committee_name, datetime_text)
                )
                continue

            # Date, time, then optional location (which may itself contain
            # commas). The comma between date and time is sometimes missing,
            # e.g. "Dec 17 10:00 AM, HCR-1", so match on the time pattern
            # rather than splitting on commas.
            match = re.match(
                r"(?P<date>[A-Za-z]{3}\w* \d{1,2}),?\s*"
                r"(?P<time>\d{1,2}:\d{2})\s*(?P<ampm>[AP]M)\s*,?\s*(?P<loc>.*)$",
                datetime_text,
                re.IGNORECASE,
            )
            if not match:
                self.warning(
                    "Unparseable schedule entry %r for %s"
                    % (datetime_text, committee_name)
                )
                continue

            date_str = match.group("date")
            time_str = "%s %s" % (match.group("time"), match.group("ampm").upper())
            location = match.group("loc").strip()

            when = self._infer_upcoming_datetime(date_str, time_str)
            if when is None:
                self.warning(
                    "Could not parse '%s %s' for %s"
                    % (date_str, time_str, committee_name)
                )
                continue

            start = self._tz.localize(when)
            # ``seen`` maps meetings already scraped from ByCmte, keyed by
            # start datetime or by date when ByCmte lists it as all-day, to
            # their events. Don't produce a second copy; instead add the House
            # agenda PDF to the ByCmte event, which may not have one.
            existing = seen.get(self._meeting_key(committee_name, start)) or seen.get(
                self._meeting_key(committee_name, start.date())
            )
            if existing is not None:
                if not any(
                    link["url"] == agenda_url
                    for doc in existing.documents
                    for link in doc["links"]
                ):
                    existing.add_document(
                        note="Agenda", url=agenda_url, media_type="application/pdf"
                    )
                self.info(
                    "Merged House agenda for %s on %s into the ByCmte event"
                    % (committee_name, start)
                )
                continue

            description = "Committee Meeting: {}".format(committee_name)

            event = Event(
                name=description,
                start_date=start,
                # The schema requires a non-empty location; "See Agenda" is the
                # placeholder used across these scrapers. Every House event
                # here has an agenda PDF, so it is accurate.
                location_name=location or "See Agenda",
            )
            event.add_source(url)
            event.add_participant(committee_name, type="committee", note="host")

            event.add_document(
                note="Agenda", url=agenda_url, media_type="application/pdf"
            )

            yield event
