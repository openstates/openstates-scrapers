import pytz
import datetime
import json
import re
from urllib.parse import urljoin

import lxml.html

from openstates.scrape import Scraper, Bill, VoteEvent
from .actions import Categorizer
import scrapelib

from utils import LXMLMixin


TIMEZONE = pytz.timezone("US/Mountain")
LSO_RE = re.compile(r"\b\d{2}LSO-\d{4,5}\b", re.IGNORECASE)
PREFILE_RE = re.compile(
    r"^(?P<identifier>\d{2}LSO-\d{4,5})\s+"
    r"v(?P<version>\d+(?:\.\d+)*)\s+(?P<title>.+?)\s*$",
    re.IGNORECASE,
)
_COMMITTEE_NAME_MAPPING = {
    "Agriculture": "Agriculture, State and Public Lands and Water Resources",
    "BlockChain/Technology": "Blockchain, Financial Technology and Digital Innovation Technology Select",
    "Cap Fin & Inv": " Capital Financing and Investments Select",
    "Corporations": "Corporations, Elections and Political Subdivisions",
    "Fed Nat Res": "Federal Natural Resource Management Select",
    "Labor": "Labor, Health and Social Services",
    "Mgt Audit": "Management Audit",
    "Mgt Council": "Management Council",
    "Minerals": "Minerals, Business and Economic Development",
    "Nat Res Fund": "Natural Resource Funding Select",
    "Sel Sch Fac": "School Facilities Select",
    "Transportation": "Transportation, Highways and Military Affairs",
    "Travel": "Travel, Recreation, Wildlife and Cultural Resource",
    "Tribal Relations": "Select Committee on Tribal Relations",
    "Water": " Water Select",
}


def extract_lso(bill_text_html):
    """Extract an LSO number from the HTML version of a bill's text."""
    if not bill_text_html:
        return None

    page = lxml.html.fromstring(bill_text_html)
    candidates = page.xpath("//title/text()")
    candidates.extend(
        span.text_content()
        for span in page.xpath("//span[@style]")
        if re.search(r"font-weight\s*:\s*bold", span.get("style"), re.IGNORECASE)
    )
    for candidate in candidates:
        match = LSO_RE.search(candidate)
        if match:
            return match.group(0).upper()
    return None


def add_lso_relationship(bill, lso, legislative_session):
    """Add an LSO relationship without applying bill ID normalization."""
    bill.related_bills.append(
        {
            "identifier": lso,
            "legislative_session": legislative_session,
            "relation_type": "replaces",
        }
    )


class WYBillScraper(Scraper, LXMLMixin):
    categorizer = Categorizer()
    chamber_abbrev_map = {"H": "lower", "S": "upper"}
    is_special = False

    def scrape(self, chamber=None, session=None, prefiles=True):
        if isinstance(prefiles, str):
            prefiles = prefiles.lower() not in {"0", "false", "no"}
        session_details = next(
            each
            for each in self.jurisdiction.legislative_sessions
            if each["identifier"] == session
        )
        if prefiles:
            session_year = session_details["start_date"][:4]
            yield from self.scrape_prefiles(session, session_year)

        chambers = [chamber] if chamber is not None else ["upper", "lower"]
        for chamber in chambers:
            yield from self.scrape_chamber(chamber, session)

    @staticmethod
    def _draft_documents(committee_data):
        for meeting in committee_data.get("meetingDraftBills", []):
            for agenda in meeting.get("meetingAgendas", []):
                documents = list(agenda.get("meetingDocuments", []))
                for sub_agenda in agenda.get("subAgendaItems", []):
                    documents.extend(sub_agenda.get("meetingDocuments", []))
                for document in documents:
                    if document.get("isCommitteeBillDraft"):
                        yield document

    def scrape_prefiles(self, session, session_year):
        source_url = f"https://wyoleg.gov/Legislation/committeeBills/{session_year}"
        data_url = (
            "https://api.wyoleg.gov/v1/BillInformation/"
            f"GetCommitteeBills/{session_year}"
        )
        response = self.get(data_url)
        committee_groups = json.loads(response.content.decode("utf-8"))
        prefiles = {}

        for committee_data in committee_groups:
            sponsor = committee_data["committeeDetail"]["fullName"].strip()
            for document in self._draft_documents(committee_data):
                match = PREFILE_RE.match(document.get("title", "").strip())
                if not match:
                    self.warning(
                        "Skipping unrecognized Wyoming prefile title: %s",
                        document.get("title"),
                    )
                    continue

                values = match.groupdict()
                identifier = values["identifier"].upper()
                version = values["version"]
                version_order = tuple(int(part) for part in version.split("."))
                title = values["title"].strip()

                if identifier not in prefiles:
                    bill = Bill(
                        identifier=identifier,
                        legislative_session=session,
                        title=title,
                        chamber="legislature",
                        classification="proposed bill",
                    )
                    bill.add_source(source_url)
                    prefiles[identifier] = {
                        "bill": bill,
                        "sponsors": set(),
                        "latest_version": version_order,
                    }

                prefile = prefiles[identifier]
                bill = prefile["bill"]
                if version_order > prefile["latest_version"]:
                    bill.title = title
                    prefile["latest_version"] = version_order

                if sponsor not in prefile["sponsors"]:
                    bill.add_sponsorship(
                        name=sponsor,
                        classification="sponsor",
                        entity_type="organization",
                        primary=True,
                    )
                    prefile["sponsors"].add(sponsor)

                bill.add_version_link(
                    note=f"LSO v{version}",
                    url=urljoin("https://wyoleg.gov/", document["documentUrl"]),
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )

        for prefile in prefiles.values():
            yield prefile["bill"]

    def scrape_chamber(self, chamber, session):
        chamber_abbrev = {"upper": "S", "lower": "H"}[chamber]

        # pull the current session's details to tell if it's a special
        session_details = next(
            each
            for each in self.jurisdiction.legislative_sessions
            if each["identifier"] == session
        )

        if session_details["classification"] == "special":
            self.is_special = True
            bill_json_url = (
                "https://lsoservice.wyoleg.gov/api/BillInformation?"
                "$filter=Year%20eq%20{}%20and%20SpecialSessionValue%20ne%20null&$orderby=BillNum".format(
                    session[0:4]
                )
            )
        else:
            bill_json_url = (
                "https://lsoservice.wyoleg.gov/api/BillInformation?"
                "$filter=Year%20eq%20{}&$orderby=BillNum".format(session)
            )

        response = self.get(bill_json_url)
        bill_list = json.loads(response.content.decode("utf-8"))

        for bill_json in bill_list:
            if bill_json["billType"][0] == chamber_abbrev:
                yield from self.scrape_bill(bill_json["billNum"], session)

    def scrape_bill(self, bill_num, session):
        chamber_map = {"House": "lower", "Senate": "upper", "LSO": "executive"}
        # Sample with all keys: https://gist.github.com/showerst/d6cd03eff3e8b12ab01dbb219876db45
        bill_json_url = (
            "https://lsoservice.wyoleg.gov/api/BillInformation/{}/"
            "{}?calendarDate=".format(session, bill_num)
        )

        if self.is_special:
            bill_json_url = (
                "https://lsoservice.wyoleg.gov/api/BillInformation/{}/"
                "{}?specialSessionValue=1&calendarDate=".format(session[0:4], bill_num)
            )

        try:
            response = self.get(bill_json_url)
            bill_json = json.loads(response.content.decode("utf-8"))
        except scrapelib.HTTPError:
            return None

        chamber = self.chamber_abbrev_map[bill_json["bill"][0]]

        bill = Bill(
            identifier=bill_json["bill"],
            legislative_session=session,
            title=bill_json["catchTitle"],
            chamber=chamber,
            classification="bill",
        )

        bill.add_title(bill_json["billTitle"])

        source_url = "https://wyoleg.gov/Legislation/{}/{}".format(
            session, bill_json["bill"]
        )

        if self.is_special:
            source_url = (
                "https://wyoleg.gov/Legislation/{}/{}?specialSessionValue=1".format(
                    session[0:4], bill_json["bill"]
                )
            )

        bill.add_source(source_url)

        lso = extract_lso(bill_json.get("currentBillHTML"))
        if lso:
            bill.extras["LSO"] = lso
            add_lso_relationship(bill, lso, session)

        for action_json in bill_json["billActions"]:
            utc_action_date = self.parse_local_date(action_json["statusDate"])

            actor = None
            if action_json["location"] and action_json["location"] in chamber_map:
                actor = chamber_map[action_json["location"]]

            attrs = self.categorizer.categorize(action_json["statusMessage"].lower())
            action_type = attrs["classification"]

            action = bill.add_action(
                chamber=actor,
                description=action_json["statusMessage"],
                date=utc_action_date,
                classification=action_type,
            )

            action.extras = {"billInformationID": action_json["billInformationID"]}

        if bill_json["introduced"]:
            url = "https://wyoleg.gov/{}".format(bill_json["introduced"])

            bill.add_version_link(
                note="Introduced",
                url=url,
                media_type="application/pdf",  # optional but useful!
            )

        if bill_json["enrolledAct"]:
            url = "https://wyoleg.gov/{}".format(bill_json["enrolledAct"])

            bill.add_version_link(
                note="Enrolled",
                url=url,
                media_type="application/pdf",  # optional but useful!
            )

        if bill_json["fiscalNote"]:
            url = "https://wyoleg.gov/{}".format(bill_json["fiscalNote"])

            bill.add_document_link(
                note="Fiscal Note",
                url=url,
                media_type="application/pdf",  # optional but useful!
            )

        if bill_json["digest"]:
            url = "https://wyoleg.gov/{}".format(bill_json["digest"])

            bill.add_document_link(
                note="Bill Digest",
                url=url,
                media_type="application/pdf",  # optional but useful!
            )

        if bill_json["vetoes"]:
            for veto in bill_json["vetoes"]:
                url = "https://wyoleg.gov/{}".format(veto["vetoLinkPath"])
                bill.add_version_link(
                    note=veto["vetoLinkText"],
                    url=url,
                    media_type="application/pdf",  # optional but useful!
                )

        for amendment in bill_json["amendments"]:
            # http://wyoleg.gov/2018/Amends/SF0050H2001.pdf
            # TODO: There are no special session amendments yet,
            # but check this url format for specials
            if self.is_special:
                url = "https://wyoleg.gov/{}/Amends/{}.pdf".format(
                    session[0:4] + "Sp1", amendment["amendmentNumber"]
                )
            else:
                url = "https://wyoleg.gov/{}/Amends/{}.pdf".format(
                    session[0:4], amendment["amendmentNumber"]
                )

            if amendment["sponsor"] and amendment["status"]:
                title = "Amendment {} ({}) - {} ({})".format(
                    amendment["amendmentNumber"],
                    amendment["order"],
                    amendment["sponsor"],
                    amendment["status"],
                )
            else:
                title = "Amendment {} ({})".format(
                    amendment["amendmentNumber"], amendment["order"]
                )
            # add versions of the bill text
            version = bill.add_version_link(
                note=title,
                url=url,
                classification="amendment",
                media_type="application/pdf",
            )
            version["extras"] = {
                "amendmentNumber": amendment["amendmentNumber"],
                "sponsor": amendment["sponsor"],
            }

        for sponsor in bill_json["sponsors"]:
            status = "primary" if sponsor["primarySponsor"] else "cosponsor"
            sponsor_type = "person" if sponsor["sponsorTitle"] else "organization"
            sp_chamber = (
                "lower"
                if sponsor["house"] == "H"
                else ("upper" if sponsor["house"] == "S" else None)
            )
            sponsor_name = sponsor["name"]
            if sponsor_type == "organization":
                sponsor_name = _COMMITTEE_NAME_MAPPING.get(sponsor_name, sponsor_name)
            bill.add_sponsorship(
                name=sponsor_name,
                classification=status,
                entity_type=sponsor_type,
                primary=sponsor["primarySponsor"],
                chamber=sp_chamber,
            )

        # The API's "summary"/"digest" fields are only PDF paths (e.g.
        # "2026/Summaries/HB0002.pdf"), not usable text. The actual text of
        # each is served as HTML in the "digestHTML"/"summaryHTML" fields, so
        # we extract the abstract text from those instead.
        #
        # The digest contains the "AN ACT ..." (or "A JOINT RESOLUTION ...")
        # clause -- a concise description of the bill -- which we use as the
        # primary abstract. The summary is a longer plain-language explanation
        # that we add as a secondary abstract when available.
        digest_abstract = self.extract_digest(bill_json.get("digestHTML"))
        if digest_abstract:
            bill.add_abstract(note="digest", abstract=digest_abstract)

        summary_abstract = self.extract_summary(bill_json.get("summaryHTML"))
        if summary_abstract:
            bill.add_abstract(note="summary", abstract=summary_abstract)

        if bill_json["enrolledNumber"]:
            bill.extras["wy_enrolled_number"] = bill_json["enrolledNumber"]

        if bill_json["chapter"]:
            bill.extras["chapter"] = bill_json["chapter"]

        if bill_json["effectiveDate"]:
            eff = datetime.datetime.strptime(bill_json["effectiveDate"], "%m/%d/%Y")
            bill.extras["effective_date"] = eff.strftime("%Y-%m-%d")

        bill.extras["wy_bill_id"] = bill_json["id"]

        for vote_json in bill_json["rollCalls"]:
            yield from self.scrape_vote(bill, vote_json, session)

        yield bill

    @staticmethod
    def _split_voter_names(raw):
        """Split WY's comma-joined voter list, re-merging a bare initial
        (e.g. "Brown, G, Brown, L, Campbell, E") back onto the preceding
        surname instead of treating it as its own voter."""
        names = []
        for token in (raw or "").split(","):
            token = token.strip()
            if not token:
                continue
            if names and re.match(r"^[A-Z]\.?$", token):
                names[-1] = "{}, {}".format(names[-1], token)
            else:
                names.append(token)
        return names

    _FAILED_ACTION_RE = re.compile(
        r"\b(failed|did not override|did not pass|did not adopt|did not concur|did not consider|rejected|defeated)\b",
        re.IGNORECASE,
    )

    @classmethod
    def _determine_vote_result(cls, vote_json):
        """Determine vote pass/fail from the action text when it explicitly
        records failure (e.g. supermajority veto overrides or budget-session
        introductions where yes > no still fails), falling back to tally."""
        action = vote_json.get("action") or ""
        if cls._FAILED_ACTION_RE.search(action):
            return "fail"
        return (
            "pass" if vote_json["yesVotesCount"] > vote_json["noVotesCount"] else "fail"
        )

    def scrape_vote(self, bill, vote_json, session):

        if vote_json["amendmentNumber"]:
            motion = "{}: {}".format(vote_json["amendmentNumber"], vote_json["action"])
        else:
            motion = vote_json["action"]

        result = self._determine_vote_result(vote_json)

        v = VoteEvent(
            chamber=self.chamber_abbrev_map[vote_json["chamber"]],
            start_date=self.parse_local_date(vote_json["voteDate"]),
            motion_text=motion,
            result=result,
            legislative_session=session,
            bill=bill,
            classification=[],
        )

        v.set_count(option="yes", value=vote_json["yesVotesCount"])
        v.set_count("no", vote_json["noVotesCount"])
        v.set_count("absent", vote_json["absentVotesCount"])
        v.set_count("excused", vote_json["excusedVotesCount"])
        v.set_count("other", vote_json["conflictVotesCount"])

        for name in self._split_voter_names(vote_json["yesVotes"]):
            v.yes(name)

        for name in self._split_voter_names(vote_json["noVotes"]):
            v.no(name)

        # add votes with other classifications
        # option can be 'yes', 'no', 'absent',
        # 'abstain', 'not voting', 'paired', 'excused'
        for name in self._split_voter_names(vote_json["absentVotes"]):
            v.vote(option="absent", voter=name)

        for name in self._split_voter_names(vote_json["excusedVotes"]):
            v.vote(option="excused", voter=name)

        for name in self._split_voter_names(vote_json["conflictVotes"]):
            v.vote(option="other", voter=name)

        # the bill page lists its roll calls; lso.wyoleg.gov no longer resolves
        v.add_source(bill.sources[0]["url"])

        yield v

    @staticmethod
    def _html_to_text(raw_html):
        """Strip tags from an API HTML field and collapse whitespace."""
        if not raw_html:
            return ""
        text = lxml.html.fromstring(raw_html).text_content()
        return " ".join(text.split())

    def extract_digest(self, digest_html):
        """Pull the "AN ACT ..." clause out of the digest HTML.

        The digest HTML contains the bill number, sponsors, the enacting
        clause, and then the action history. We only want the enacting clause,
        which starts with "AN ACT" (bills) or "A JOINT RESOLUTION"
        (resolutions) and runs up to the first date in the action history.
        """
        text = self._html_to_text(digest_html)
        if not text:
            return None

        match = re.search(
            r"((?:AN ACT|A JOINT RESOLUTION).*?)(?=\s+\d{1,2}/\d{1,2}/\d{4})",
            text,
        )
        if not match:
            # No trailing action-history date to bound the clause; fall back to
            # everything from the enacting clause onward.
            match = re.search(r"(?:AN ACT|A JOINT RESOLUTION).*", text)
            return match.group(0).strip() if match else None

        return match.group(1).strip()

    def extract_summary(self, summary_html):
        """Pull the plain-language summary out of the summary HTML.

        The summary HTML is a form with several labeled fields; the descriptive
        text lives under the "Summary/Major Elements:" label. We also drop the
        boilerplate disclaimer that the Legislative Service Office appends.
        """
        text = self._html_to_text(summary_html)
        if not text:
            return None

        match = re.search(r"Summary/Major Elements:\s*(.*)", text)
        if not match:
            return None

        summary = match.group(1).strip()
        # Remove the trailing LSO disclaimer if present.
        summary = re.split(
            r"\s*The above summary is not an official publication",
            summary,
        )[0].strip()
        return summary or None

    def parse_local_date(self, date_str):
        # provided dates are ISO 8601, but in mountain time
        # and occasionally have fractional time at the end
        if "." not in date_str:
            date_str = date_str + ".0"

        date_obj = datetime.datetime.strptime(date_str, "%Y-%m-%dT%H:%M:%S.%f")
        # Truncate microseconds; schema limits action date to 25 characters
        date_obj = date_obj.replace(microsecond=0)
        local_date = TIMEZONE.localize(date_obj)
        utc_action_date = local_date.astimezone(pytz.utc)
        return utc_action_date
