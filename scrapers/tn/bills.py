import datetime
import lxml.html
import re

from openstates.scrape import Bill, Scraper, VoteEvent
from .actions import categorize_action


def actions_from_table(bill, actions_table):
    """"""
    action_rows = actions_table.cssselect("tr")

    # skip the header row, e.g. "SB0001 Date"
    for ar in action_rows[1:]:
        tds = ar.xpath("td")
        # each row's class says which chamber took the action; rows with no
        # class are governor and chapter actions ("Signed by Governor.",
        # "Comp. became Pub. Ch. 123", "Effective date(s) 7/1/2025"), which
        # don't belong to either chamber
        chamber = {"house": "lower", "senate": "upper"}.get(
            ar.get("class"), "legislature"
        )

        action_taken = tds[0].text

        # sometimes there's an empty action ex:
        # https://wapp.capitol.tn.gov/apps/BillInfo/Default.aspx?BillNumber=HB0243&GA=113
        if action_taken is None or action_taken.strip() == "":
            continue
        strptime = datetime.datetime.strptime
        action_date = strptime(tds[1].text.strip(), "%m/%d/%Y").date()
        action_types, attrs = categorize_action(action_taken)
        # Overwrite any presumtive fields that are inaccurate, usually chamber.
        action = dict(
            action=action_taken,
            date=action_date,
            classification=action_types,
            chamber=chamber,
        )
        action.update(**attrs)

        # Finally, if a vote tally is given, switch the chamber.
        if set(["yes_votes", "no_votes"]) & set(attrs):
            total_votes = int(attrs["yes_votes"]) + int(attrs["no_votes"])
            # TODO: Should this be 33, or does it include other entities in the vote?
            if total_votes > 35:
                action["chamber"] = "lower"
            if total_votes <= 35:
                action["chamber"] = "upper"

        # TODO: Add `committees` scraped from the action using related_entities
        # Can we also make use of `version`?
        bill.add_action(
            action["action"],
            action["date"],
            chamber=action["chamber"],
            classification=action["classification"],
        )


def tag_resolution_introduction(bill, chamber):
    """
    Some resolutions have no separate introduction action. "R/S Intro., adopted"
    is both in one step. Otherwise tag the first referral only if it was made the
    day the resolution was filed, since the introduction can't have been any
    other day. Resolutions that go straight to the floor get their first floor
    action.
    """
    origin = [a for a in bill.actions if f'"{chamber}"' in a["organization_id"]]
    if any("introduction" in a["classification"] for a in origin):
        return
    filed = [a["date"] for a in origin if a["description"].startswith("Filed for")]
    for a in origin:
        if a["description"].startswith("R/S Intro.") or (
            a["date"] in filed
            and a["description"].startswith("Refer to Senate Calendar")
        ):
            a["classification"].append("introduction")
            return
    for a in origin:
        if re.match(
            r"(Rules Suspended, |R/S )?Adopted|Placed on Senate Consent Calendar",
            a["description"],
        ):
            a["classification"].append("introduction")
            return


# Map the OpenStates chamber identifier to TN bill prefixes for that chamber
CHAMBER_TO_PREFIXES = {
    # Senate Bill, Senate Joint Resolution, Senate Resolution
    "upper": ["SB", "SJR", "SR"],
    "lower": ["HB", "HJR", "HR"],
}

# Set of all prefixes so we can make sure we're not missing any
PREFIXES = {p for prefixes in CHAMBER_TO_PREFIXES.values() for p in prefixes}

# Bill listing is something like "BillIndex.aspx?StartNum=HB0001&EndNum=HB0100"
# This is meant to always return only one result, the prefix for this bill listing
BILL_LISTING_PREFIX_RE = re.compile(r"startNum=([A-Z]{2,3})")


def listing_matches_chamber(listing, chamber):
    """Returns True if the listing url matches the passed chamber

    This parses the URL to pull out the bill prefix (e.g. HB, SB, etc.), and uses some knowledge
    encoded in the constants above to say if it is a valid prefix for the chamber.

    This takes a conservative approach and raises an exception if
    * The match anything other than a single prefix in the URL
    * The matched prefix isn't in our list of known prefixes
    In these cases either the regex is broken or our list of prefixes is incomplete. An exception
    highlights either case for a quick fix.
    """
    (prefix,) = BILL_LISTING_PREFIX_RE.findall(listing)
    if prefix not in CHAMBER_TO_PREFIXES[chamber]:
        if prefix not in PREFIXES:
            raise Exception("Unknown bill prefix: {}".format(prefix))

        return False

    return True


class TNBillScraper(Scraper):
    def scrape(self, session=None, chamber=None):
        chambers = [chamber] if chamber else ["upper", "lower"]

        # If you need to test an individual bill:
        # yield from self.scrape_bill(session, "https://wapp.capitol.tn.gov/apps/BillInfo/Default?BillNumber=SB2624&ga=114")
        # return
        session_details = self.jurisdiction.sessions_by_id[session]
        if session_details["classification"] == "special":
            yield from self.scrape_special(session)
        else:
            index_page = (
                f"https://wapp.capitol.tn.gov/apps/indexes/BillsByIndex/?ga={session}"
            )
            index_list_page = lxml.html.fromstring(self.get(index_page).text)
            index_list_page.make_links_absolute(index_page)
            for chamber in chambers:
                yield from self.scrape_chamber(chamber, session, index_list_page)

    def scrape_special(self, session):
        index_page = f"https://wapp.capitol.tn.gov/apps/Indexes/SpecialSessionBillIndex?ga={session[0:3]}&specsessNum={session[4]}"
        page = self.get(index_page, verify=False).content
        page = lxml.html.fromstring(page)

        for bill_link in page.xpath("//a[contains(@href, '/BillInfo/Default')]"):
            yield from self.scrape_bill(session, bill_link.xpath("@href")[0])

    def scrape_chamber(self, chamber, session, index_list_page):
        print(f"SCRAPE CHAMBER {chamber} {session}")
        # The index page gives us links to the paginated bill pages
        xpath = '//td[contains(@class,"webindex")]/a'

        for bill_listing in index_list_page.xpath(xpath):
            bill_listing = bill_listing.attrib["href"]

            # This check was failing for the latest specials as they are just links to full
            # list of special legislation pages. The links themselves do not follow the prefix
            # pattern.
            if not listing_matches_chamber(bill_listing, chamber):
                self.logger.info(
                    "Skipping bill listing '{bill_listing}' "
                    "Does not match chamber '{chamber}'".format(
                        bill_listing=bill_listing, chamber=chamber
                    )
                )
                continue

            bill_list_page = self.get(bill_listing).text

            bill_list_page = lxml.html.fromstring(bill_list_page)
            bill_list_page.make_links_absolute(bill_listing)

            bill_link_xpath = '//span[@id="content"]//a/@href'
            for bill_link in set(bill_list_page.xpath(bill_link_xpath)):
                bill = self.scrape_bill(session, bill_link)
                if bill:
                    yield bill

    def scrape_bill(self, session, bill_url):
        page = self.get(bill_url).text
        page = lxml.html.fromstring(page)
        page.make_links_absolute(bill_url)

        try:
            bill_id = page.cssselect("div#udpBillInfo h2 a")[1].text
        except IndexError:
            self.logger.warning("Something is wrong with bill page, skipping.")
            return
        # secondary_bill_id = page.cssselect("div#udpBillInfo h3 a")
        secondary_bill_id = False

        # checking if there is a matching bill
        if secondary_bill_id:
            secondary_bill_id = secondary_bill_id[0].text
            # swap ids if * is in secondary_bill_id
            if "*" in secondary_bill_id:
                bill_id, secondary_bill_id = secondary_bill_id, bill_id
                secondary_bill_id = secondary_bill_id.strip()
            secondary_bill_id = secondary_bill_id.replace("  ", " ")

        bill_id = bill_id.replace("*", "").replace("  ", " ").strip()

        if "B" in bill_id:
            bill_type = "bill"
        elif "JR" in bill_id:
            bill_type = "joint resolution"
        elif "R" in bill_id:
            bill_type = "resolution"

        primary_chamber = "lower" if "H" in bill_id else "upper"
        # secondary_chamber = 'upper' if primary_chamber == 'lower' else 'lower'

        title = page.cssselect("div.abstract-container")[0].text.strip()
        if title is None or len(title) < 1:
            title = "[No title given by state]"
            subjects = []
            msg = "%s detail page was missing title info."
            self.logger.warning(msg % bill_id)
        else:
            # bill subject
            subject_pos = title.find("-")
            subjects = [s.strip() for s in title[: subject_pos - 1].split(",")]
            subjects = filter(None, subjects)

        bill = Bill(
            bill_id,
            legislative_session=session,
            chamber=primary_chamber,
            title=title,
            classification=bill_type,
        )
        for subject in subjects:
            bill.add_subject(subject)

        if secondary_bill_id:
            bill.add_identifier(secondary_bill_id)

        if page.cssselect("div#udpBillInfo h3 a"):
            companion_id = (
                page.cssselect("div#udpBillInfo h3 a")[0].text_content().strip()
            )
            bill.add_related_bill(
                identifier=companion_id,
                legislative_session=session,
                relation_type="companion",
            )

        bill.add_source(bill_url)

        # Primary Sponsor
        # sponsor = (
        #     page.xpath("//span[@id='lblBillPrimeSponsor']")[0]
        #     .text_content()
        #     .split("by")[-1]
        # )

        # "by *Lamberth" in the first div; co-prime sponsors follow in #divCoPrimeSponsors
        sponsor = page.cssselect("div#udpBillInfo h2 small div")[0].text_content()
        sponsor = re.sub(r"^by\s+", "", sponsor.strip()).replace("*", "").strip()
        if sponsor:
            bill.add_sponsorship(
                sponsor, classification="primary", entity_type="person", primary=True
            )

        # bill text
        btext = page.cssselect("div#udpBillInfo h2 a")[1]
        url = btext.get("href").replace("http:", "https:")
        bill.add_version_link("Current Version", url, media_type="application/pdf")

        # documents
        summary = page.xpath('//a[contains(@href, "BillSummaryArchive")]')
        if summary:
            bill.add_document_link("Summary", summary[0].get("href"))
        fiscal = page.xpath('//li[@id="tabpanel-fiscal-note"]//a')
        if fiscal:
            bill.add_document_link("Fiscal Note", fiscal[0].get("href"))
        # alternate fiscal note markup
        # alt_fiscal = page.xpath('//span[@id="lblFiscalNoteLink"]//a')
        # if alt_fiscal:
        #     bill.add_document_link("Fiscal Note", alt_fiscal[0].get("href"))
        amendments = page.xpath('//a[contains(@href, "/Amend/")]')
        for amendment in amendments:
            amd_url = amendment.get("href").replace("http:", "https:")
            bill.add_version_link(
                "Amendment " + amendment.text,
                amd_url,
                classification="amendment",
                media_type="application/pdf",
            )
        # amendment notes in image with alt text describing doc inside <a>
        amend_fns = page.xpath('//img[contains(@alt, "Fiscal Memo")]')
        for afn in amend_fns:
            bill.add_document_link(
                afn.get("alt"), afn.getparent().get("href"), on_duplicate="ignore"
            )

        # actions
        atable = page.cssselect("table.action-table")[0]
        actions_from_table(bill, atable)

        # votes
        yield from self.scrape_vote_events(bill, page, bill_url)

        bill.actions.sort(key=lambda a: a["date"])
        if "resolution" in bill_type:
            tag_resolution_introduction(bill, primary_chamber)
        yield bill

    def scrape_vote_events(self, bill, page, link):
        chamber_labels = (("lower", "pnlHouseVotes"), ("upper", "pnlSenateVotes"))
        # Motions only need to be unique within a bill (the importer matches
        # vote events by bill, motion, date and chamber). Tracking them across
        # the whole run made the "(n)" suffix depend on bill scrape order,
        # which varies between runs (bill links come from a set), so the same
        # roll call got a different motion_text from one scrape to the next.
        seen_motions = set()
        for chamber, element_id in chamber_labels:
            raw_vote_data = page.xpath(f"//*[@id='{element_id}']")[0].text_content()
            votes = self.scrape_votes_for_chamber(
                chamber, raw_vote_data, bill, link, seen_motions
            )
            for vote in votes:
                yield vote

    def scrape_votes_for_chamber(self, chamber, vote_data, bill, link, seen_motions):
        raw_vote_data = re.split(r"(\w+?) by [\w ]+?\s+-", vote_data.strip())[1:]
        bill_to_motion = zip(raw_vote_data[::2], raw_vote_data[1::2])

        motion_count = 1

        for bill_name, raw_vote in bill_to_motion:
            bill_parts = re.match(
                r"(?P<prefix>[A-Z]+)(?P<number>\d+)", bill_name
            ).groupdict()
            bill_id = f"{bill_parts['prefix']} {bill_parts['number']}"
            if bill_id == bill.identifier:
                raw_vote = raw_vote.split("\xa0\xa0\xa0\xa0\xa0\xa0\xa0\xa0\xa0\xa0")
                motion = raw_vote[0]

                if len(raw_vote) < 2:
                    continue

                vote_date = re.search(r"(\d+/\d+/\d+)", motion)
                if vote_date:
                    vote_date = datetime.datetime.strptime(
                        vote_date.group(), "%m/%d/%Y"
                    )

                passed = (
                    "Passed" in motion
                    or "Recommended for passage" in motion
                    or "Rec. for pass" in motion
                    or "Adopted" in raw_vote[1]
                )
                vote_regex = re.compile(r"\d+$")
                aye_regex = re.compile(r"^.+voting aye were: (.+) -", re.IGNORECASE)
                no_regex = re.compile(r"^.+voting no were: (.+) -", re.IGNORECASE)
                not_voting_regex = re.compile(
                    r"^.+present and not voting were: (.+) -", re.IGNORECASE
                )
                yes_count = 0
                no_count = 0
                not_voting_count = 0
                ayes = []
                nos = []
                not_voting = []

                for v in raw_vote[1:]:
                    v = v.strip()
                    if v.startswith("Ayes...") and vote_regex.search(v):
                        yes_count = int(vote_regex.search(v).group())
                    elif v.startswith("Noes...") and vote_regex.search(v):
                        no_count = int(vote_regex.search(v).group())
                    elif v.startswith(
                        "Present and not voting..."
                    ) and vote_regex.search(v):
                        not_voting_count += int(vote_regex.search(v).group())
                    elif aye_regex.search(v):
                        ayes = aye_regex.search(v).groups()[0].split(", ")
                    elif no_regex.search(v):
                        nos = no_regex.search(v).groups()[0].split(", ")
                    elif not_voting_regex.search(v):
                        not_voting += not_voting_regex.search(v).groups()[0].split(", ")

                motion = motion.strip()
                motion = motion.replace("&AMP;", "&")  # un-escape ampersands
                if motion in seen_motions:
                    motion = "{} ({})".format(motion, motion_count)
                    motion_count += 1
                seen_motions.add(motion)

                vote = VoteEvent(
                    motion_text=motion,
                    start_date=vote_date.strftime("%Y-%m-%d") if vote_date else None,
                    classification="passage",
                    result="pass" if passed else "fail",
                    chamber=chamber,
                    bill=bill,
                )
                vote.set_count("yes", yes_count)
                vote.set_count("no", no_count)
                vote.set_count("not voting", not_voting_count)
                vote.add_source(link)

                seen = set()
                for a in ayes:
                    if a in seen:
                        continue
                    vote.yes(a)
                    seen.add(a)
                for n in nos:
                    if n in seen:
                        continue
                    vote.no(n)
                    seen.add(n)
                for n in not_voting:
                    if n in seen:
                        continue
                    vote.vote("not voting", n)
                    seen.add(n)

                yield vote
