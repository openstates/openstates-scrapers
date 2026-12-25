import datetime as dt

import lxml.etree
import lxml.html
import re
from openstates.scrape import Bill, Scraper, VoteEvent
import pytz
from collections import defaultdict


eastern = pytz.timezone("US/Eastern")


class NCBillScraper(Scraper):
    archived_votes = defaultdict(lambda: defaultdict(list))

    _action_classifiers = {
        "Vetoed": "executive-veto",
        "Signed By Gov": "executive-signature",
        "Signed by Gov": "executive-signature",
        "Pres. To Gov.": "executive-receipt",
        "Withdrawn from ": "withdrawal",
        "Ref ": "referral-committee",
        "Re-ref ": "referral-committee",
        "Reptd Fav": "committee-passage-favorable",
        "Reptd Unfav": "committee-passage-unfavorable",
        "Passed 1st Reading": "reading-1",
        "Passed 2nd Reading": "reading-2",
        "Passed 3rd Reading": ["passage", "reading-3"],
        "Passed 2nd & 3rd Reading": ["passage", "reading-2", "reading-3"],
        "Failed 3rd Reading": ["failure", "reading-3"],
        "Filed": "introduction",
        "Adopted": "passage",  # resolutions
        "Concurred In": "amendment-passage",
        "Com Amend Adopted": "amendment-passage",
        "Assigned To": "referral-committee",
        "Amendment Withdrawn": "amendment-withdrawal",
        "Amendment Offered": "amendment-introduction",
        "Amend Failed": "amendment-failure",
        "Amend Adopted": "amendment-passage",
        "Became Law W/o Signature": "became-law",
        "Ch.": "became-law",
        "Veto Overridden": "veto-override-passage",
    }

    def scrape_bill(self, chamber, session, bill_id, bill_type, bill_title):
        # there will be a space in bill_id if we're doing a one-off bill scrape
        # convert HB 102 into H102
        if " " in bill_id:
            bill_id = bill_id[0] + bill_id.split(" ")[-1]

        # if chamber comes in as House/Senate convert to lower/upper
        if chamber == "Senate":
            chamber = "upper"
        elif chamber == "House":
            chamber = "lower"

        bill_detail_url = f"https://www.ncleg.gov/BillLookUp/{session}/{bill_id}"

        # parse the bill data page, finding the latest html text
        data = self.get(bill_detail_url).text
        doc = lxml.html.fromstring(data)
        doc.make_links_absolute(bill_detail_url)

        if "JR" in bill_type:
            bill_type = "joint resolution"
            bill_id = bill_id[0] + "JR " + bill_id[1:]
        elif "R" in bill_type:
            bill_type = "resolution"
            bill_id = bill_id[0] + "R " + bill_id[1:]
        elif "B" in bill_type:
            bill_type = "bill"
            bill_id = bill_id[0] + "B " + bill_id[1:]

        # For special cases where bill title is blank, a new title is created using Bill ID
        if not bill_title:
            bill_title = bill_id.replace(" ", "")

        bill = Bill(
            bill_id,
            legislative_session=session,
            title=bill_title,
            chamber=chamber,
            classification=bill_type,
        )
        bill.add_source(bill_detail_url)

        # skip first PDF link (duplicate link to cur version)
        if chamber == "lower":
            link_xpath = '//a[contains(@href, "/Bills/House/PDF/")]'
        else:
            link_xpath = '//a[contains(@href, "/Bills/Senate/PDF/")]'
        for vlink in doc.xpath(link_xpath)[1:]:
            # get the name from the PDF link...
            version_name = vlink.text.replace("\xa0", " ")
            version_url = vlink.attrib["href"]

            media_type = "text/html"
            if version_url.lower().endswith(".pdf"):
                media_type = "application/pdf"

            bill.add_version_link(
                version_name, version_url, media_type=media_type, on_duplicate="ignore"
            )

        self.add_version_documents(bill, doc)

        # sponsors
        try:
            spon_row = doc.xpath("//main/div[3]/div[2]/div/div[4]")[0]
            spon_lines = spon_row.text_content().replace("\r\n", ";").replace("\n", ";")
            # first sponsors are primary, until we see (Primary)
            spon_type = "primary"
            for leg in spon_lines.split(";"):
                name = leg.replace("\xa0", " ").strip()
                if name.startswith("(Primary)") or name.endswith("(Primary)"):
                    name = name.replace("(Primary)", "").strip()
                    spon_type = "cosponsor"
                if not name:
                    continue
                entity_type = "person"
                if "rules, calendar, and operations of the house" in name.lower():
                    name = name.replace(")", "")
                    entity_type = "organization"
                bill.add_sponsorship(
                    name,
                    classification=spon_type,
                    entity_type=entity_type,
                    primary=(spon_type == "primary"),
                )
        except IndexError:
            self.warning("No sponsors")
            pass

        # keywords
        try:
            kw_row = doc.xpath(
                '//div[contains(text(), "Keywords:")]/following-sibling::div'
            )[0]
            for subject in kw_row.text_content().split(", "):
                bill.add_subject(subject)
        except IndexError:
            self.warning("No subjects")
            pass

        # actions
        action_tr_xpath = (
            '//h6[contains(text(), "History")]'
            '/ancestor::div[contains(@class, "gray-card")]'
            '//div[@class ="card-body"]'
            '/div[contains(@class, "row")]'
        )

        for row in doc.xpath(action_tr_xpath):
            cols = row.xpath("div")
            act_date = cols[1].text
            actor = cols[3].text or ""
            # if text is blank, try diving in
            action = (cols[5].text or "").strip() or cols[5].text_content().strip()

            if act_date is None:
                search_action_date = action.split()
                for act in search_action_date:
                    try:
                        if "/" in act:
                            # try:
                            act_date = dt.datetime.strptime(act, "%m/%d/%Y").strftime(
                                "%Y-%m-%d"
                            )
                    except KeyError:
                        raise Exception("No Action Date Provided")
            else:
                act_date = dt.datetime.strptime(act_date, "%m/%d/%Y").strftime(
                    "%Y-%m-%d"
                )

            if actor == "Senate":
                actor = "upper"
            elif actor == "House":
                actor = "lower"
            else:
                actor = "executive"

            for pattern, atype in self._action_classifiers.items():
                if action.startswith(pattern):
                    break
            else:
                atype = None
            # filing introduces a House bill (House Rule 31), but a Senate bill is
            # introduced at its first reading (Senate Rule 40)
            if chamber == "upper" and actor == "upper":
                if action == "Filed":
                    atype = "filing"
                elif action == "Passed 1st Reading":
                    atype = ["introduction", "reading-1"]
            if act_date is not None:
                bill.add_action(action, act_date, chamber=actor, classification=atype)

            self.add_action_documents(bill, row, action)

        # Senate bills in these years list no first reading, only the referral made at
        # it (Senate Rules 40 and 43). The page lists the newest action first.
        if chamber == "upper" and "2003" <= session[:4] <= "2010":
            for a in reversed(bill.actions):
                if '"upper"' in a["organization_id"] and a["description"].startswith(
                    ("Ref ", "Passed 1st Reading")
                ):
                    if "introduction" not in a["classification"]:
                        a["classification"].append("introduction")
                    break

        # TODO: Fix vote scraper
        for row in doc.xpath("//h6[@id='vote-header']"):
            yield from self.scrape_votes(bill, doc)

        # For archived votes
        if session in ["1997", "1999"]:
            yield from self.add_archived_votes(bill, bill_id)

        yield bill

    def add_version_documents(self, bill, doc):
        """Add the supporting documents displayed beside each bill version."""
        version_rows = doc.xpath(
            '//div[contains(@class, "card-body")]'
            '/div[contains(@class, "row")]'
            '[div[1]//a[contains(@href, "/Bills/")]]'
        )
        for row in version_rows:
            columns = row.xpath("./div")
            if len(columns) < 2:
                continue

            version_links = columns[0].xpath(
                ".//a[@href and not(contains("
                'concat(" ", normalize-space(@class), " "), " sr-only "))]'
            )
            if not version_links:
                continue
            version_name = " ".join(version_links[0].text_content().split())

            for link in columns[1].xpath(".//a[@href]"):
                document_name = " ".join(link.text_content().split())
                url = link.get("href")
                media_type = (
                    "application/pdf" if url.lower().endswith(".pdf") else "text/html"
                )
                bill.add_document_link(
                    f"{version_name} {document_name}",
                    url,
                    media_type=media_type,
                    on_duplicate="ignore",
                )

    def add_action_documents(self, bill, row, action):
        """Add documents associated with an action and adopted amendments."""
        document_links = row.xpath(
            './div[normalize-space(.)="Documents:"]/following-sibling::div[1]//a[@href]'
        )
        for link in document_links:
            # The bold text is a document-type code (for example, "FD:").
            # The remaining visible text is the document's name.
            document_code = " ".join(link.xpath("string(.//b)").split()).upper()
            document_name = " ".join(
                " ".join(link.xpath(".//text()[not(ancestor::b)]")).split()
            )
            if not document_name:
                document_name = document_code.rstrip(":")
            if not document_name:
                document_name = link.get("title") or "Document"

            classification = ""
            if document_code.startswith("FD:"):
                classification = "fiscal-note"
            elif document_code.startswith("CR"):
                classification = "committee-report"

            url = link.get("href")
            bill.add_document_link(
                f"{action} {document_name}",
                url,
                classification=classification,
                media_type="application/pdf",
                on_duplicate="ignore",
            )

            adopted_amendment = re.search(
                r"\b(?:amend(?:ment)?\s+adopted|adopted\s+amend(?:ment)?)\b",
                action,
                re.I,
            )
            if adopted_amendment and link.get("title") == "Amendment":
                amendment_id = re.search(r"\bA\d+\b", action)
                if amendment_id and document_name == "Amendment":
                    amendment_name = amendment_id.group(0)
                elif amendment_id and document_name != amendment_id.group(0):
                    amendment_name = f"{amendment_id.group(0)}: {document_name}"
                else:
                    amendment_name = document_name
                bill.add_version_link(
                    f"Adopted Amendment {amendment_name}",
                    url,
                    classification="amendment",
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )

    def scrape_votes(self, bill, doc):
        vote_tr_path = (
            '//h6[@id="vote-header"]'
            '/ancestor::div[contains(@class, "gray-card")]'
            '//div[contains(@class, "card-body")]'
            '//div[@class="row"]'
        )

        for vote_row in doc.xpath(vote_tr_path):
            entries = [each.text_content() for each in vote_row.xpath("div")[1:-1:2]]
            date, subject, rcs, aye, no, nv, abs, exc, total = entries
            result = vote_row.xpath("div/a")[0]
            result_text = result.text
            result_link = result.get("href")

            if "H" in rcs:
                chamber = "lower"
            elif "S" in rcs:
                chamber = "upper"

            date = eastern.localize(
                dt.datetime.strptime(date.replace(".", ""), "%m/%d/%Y %I:%M %p")
            )
            date = date.isoformat()

            ve = VoteEvent(
                chamber=chamber,
                start_date=date,
                motion_text=subject,
                result="pass" if "PASS" in result_text else "fail",
                bill=bill,
                classification="passage",  # TODO: classify votes
            )
            ve.dedupe_key = result_link
            ve.set_count("yes", int(aye))
            ve.set_count("no", int(no))
            ve.set_count("not voting", int(nv))
            ve.set_count("absent", int(abs))
            ve.set_count("excused", int(exc))
            ve.add_source(result_link)

            data = self.get(result_link).text
            vdoc = lxml.html.fromstring(data)

            # only one table that looks like this
            vote_table = vdoc.xpath("//div[@class='row ncga-row-no-gutters']")

            # Grabs names for how people voted
            for row in vote_table:
                votes_names = []
                row = row.text_content()
                if "None" in row:
                    vote_type = "Nope"
                elif "Ayes (" in row:
                    row = row.replace("\n", ";")
                    votes_names = row.strip().split(";")[2:-1]
                    vote_type = "yes"
                elif "Noes (" in row:
                    row = row.replace("\n", ";")
                    votes_names = row.strip().split(";")[2:-1]
                    vote_type = "no"
                elif "Excused Absence (" in row:
                    row = row.replace("\n", ";")
                    votes_names = row.strip().split(";")[2:-1]
                    vote_type = "absent"
                elif "Not Voting (" in row:
                    row = row.replace("\n", ";")
                    votes_names = row.strip().split(";")[2:-1]
                    vote_type = "not voting"
                elif "Excused Vote (" in row:
                    row = row.replace("\n", ";")
                    votes_names = row.strip().split(";")[2:-1]
                    vote_type = "excused"
                else:
                    vote_type = "Not a vote"
                if votes_names:
                    for name in votes_names:
                        # Resolves names that have '(Chair)' in them
                        name = name.split("(")[0].strip()
                        # Adds a space to names inbetween initial and last name
                        # eg: L.Johnson -> L. Johnson
                        if name[1] == "." and name[2] != " ":
                            name = name[:2] + " " + name[2:]
                        ve.vote(vote_type, name)

            yield ve

    # Adds archived votes
    def add_archived_votes(self, bill, bill_id):
        bill_id = bill_id.split()
        bill_id[0] = bill_id[0][0]
        if len(bill_id[-1]) == 2:
            bill_id[-1] = "00" + bill_id[-1]
        if len(bill_id[-1]) == 3:
            bill_id[-1] = "0" + bill_id[-1]
        bill_id = "".join(bill_id)

        if bill_id in self.archived_votes:
            for vote_key, legislator_votes in self.archived_votes[bill_id].items():
                (
                    vote_date,
                    r_number,
                    action_number,
                    action_vote_result,
                    archive_url,
                    cod,
                    _,
                ) = vote_key

                if archive_url[-1] == "S":
                    chamber = "upper"
                else:
                    chamber = "lower"

                vote_date = eastern.localize(vote_date)
                vote_date = vote_date.isoformat()

                motion_text = (
                    action_number + r_number + cod + action_vote_result
                ).replace(" ", "_")

                ve = VoteEvent(
                    chamber=chamber,  # TODO: check this
                    start_date=vote_date,
                    motion_text=motion_text,
                    bill=bill,
                    result=action_vote_result,
                    # No indication on classification for archived votes
                )
                ve.add_source(archive_url)

                for lv in legislator_votes:
                    ve.vote(lv["how_voted"], lv["leg"])

                yield ve

    # Specifically meant for scraping 1997 and 1999 sessions
    def scrape_archived_votes(self, chamber, session):
        chamber_abbr = "S" if chamber == "upper" else "H"
        archive_url = f"https://www.ncleg.gov/Legislation/Votes/MemberVoteHistory/{session}/{chamber_abbr}"
        data = self.get(archive_url).text
        doc = lxml.html.fromstring(data)
        doc.make_links_absolute(archive_url)

        rep_links = doc.xpath("//option/@value")[1:]
        for rep_link in rep_links:
            rep_url = f"https://www.ncleg.gov/Legislation/Votes/MemberVoteHistory/{session}/{chamber_abbr}/{rep_link}"

            # Special case as page has had some issues
            if rep_link == "boyd-mcintyre-348":
                continue

            # Scrapping detailed vote pages for archived representatives
            rep_data = self.get(rep_url).text
            rep_doc = lxml.html.fromstring(rep_data)
            rep_doc.make_links_absolute(rep_url)

            rep_name = rep_doc.xpath("//div[@class='section-title']")[0].text.split()[
                1:-2
            ]
            rep_name = " ".join(rep_name)

            # Designates where the X is placed to indicate a vote
            yes_location = 59
            no_location = 64
            noVt_location = 69
            exAb_location = 74
            # exVt_location = 79

            vote_text = rep_doc.xpath("//pre")[0].text.splitlines()
            for x in range(len(vote_text)):
                line = vote_text[x].split()
                if line and re.match(r"[H, S]\d\d\d\d", line[0]):
                    bill_id = line[0]

                    # Counting by 2 to find each line. 50 is an arbitrary number that is
                    # high enough to find all votes for a bill
                    for y in range(1, 50, 2):
                        if not re.match(r"[H, S]\d\d\d\d", vote_text[x + y]) and (
                            (x + y + 2) < len(vote_text)
                        ):
                            vote_details_line = vote_text[x + y]
                            vote_date = vote_details_line[2:20]
                            vote_date = dt.datetime.strptime(
                                vote_date, "%b %d, %Y %H:%M"
                            )
                            r_number = vote_details_line[21:23]
                            action_number = vote_details_line[25:28]
                            cod = vote_details_line[29:33]

                            # Determining how the bill was voted
                            vote_numbers = vote_details_line.split()
                            yes_votes = int(vote_numbers[-5])
                            no_votes = int(vote_numbers[-4])
                            noVt_votes = int(vote_numbers[-3])
                            exAb_votes = int(vote_numbers[-2])
                            exVt_votes = int(vote_numbers[-1])
                            if yes_votes > (
                                no_votes + noVt_votes + exAb_votes + exVt_votes
                            ):
                                action_vote_result = "pass"
                            else:
                                action_vote_result = "fail"

                            rep_vote = vote_text[x + y + 1]
                            vote_location = rep_vote.rfind("X")

                            if vote_location == yes_location:
                                how_voted = "yes"
                            elif vote_location == no_location:
                                how_voted = "no"
                            elif vote_location == noVt_location:
                                how_voted = "other"
                            elif vote_location == exAb_location:
                                how_voted = "absent"
                            else:
                                how_voted = "excused"

                            self.archived_votes[bill_id][
                                (
                                    vote_date,
                                    r_number,
                                    action_number,
                                    action_vote_result,
                                    archive_url,
                                    cod,
                                    chamber,
                                )
                            ].append({"leg": rep_name, "how_voted": how_voted})
                        else:
                            break

    def scrape(self, session=None, chamber=None):
        chambers = [chamber] if chamber else ["upper", "lower"]

        if session in ["1997", "1999"]:
            self.scrape_archived_votes("upper", session)
            self.scrape_archived_votes("lower", session)

        for chamber in chambers:
            yield from self.scrape_chamber(chamber, session)

    def scrape_chamber(self, chamber, session):
        chamber = {"lower": "House", "upper": "Senate"}[chamber]
        chamber_abbr = "S" if chamber == "Senate" else "H"
        url = f"https://www.ncleg.gov/Legislation/Bills/FiledBillsFeed/{session}/{chamber_abbr}"

        page = self.get(url).content
        data = lxml.etree.fromstring(page)

        for item in data[0][4:]:
            bill_id = item[1].text
            bill_type = item[7].text
            bill_title = item[4].text

            # Special cases for a page that 404s
            if session == "2009" and bill_id == "H234":
                continue
            if session == "2003E3" and bill_id == "S2":
                continue
            yield from self.scrape_bill(
                chamber, session, bill_id, bill_type, bill_title
            )


def vote_list_to_names(names):
    title, rest = names.split(": ", 1)
    if "None" in rest:
        return []
    return rest.split("; ")
