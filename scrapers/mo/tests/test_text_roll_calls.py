import unittest
from unittest import mock

import lxml.etree
from openstates.scrape import Bill

from mo.bills import MOBillScraper


# trimmed from documents.house.mo.gov/xml/261-HC1.xml: the roll calls sit under
# the version, and no action carries a <RollCall>
HC1_XML = b"""<ROOT><BillInformation>
<Action><Description>Third Read and Adopted (H)</Description>
<PubDate>2026-01-22</PubDate></Action>
<BillText><RollCalls>
<RollCall><RollCallPDF>https://example.test/009.002.pdf</RollCallPDF>
<TotalYes>138</TotalYes><TotalNo>8</TotalNo><TotalPresent>2</TotalPresent></RollCall>
<RollCall><RollCallPDF>https://example.test/009.003.pdf</RollCallPDF>
<TotalYes>138</TotalYes><TotalNo>10</TotalNo><TotalPresent>1</TotalPresent></RollCall>
</RollCalls></BillText>
</BillInformation></ROOT>"""

# text of the two roll call PDFs, trimmed
ROLL_CALL_TEXT = {
    "https://example.test/009.002.pdf": """UNOFFICIAL COPY        103rd General Assembly
                 SECOND REGULAR SESSION
     State of Missouri - House of Representatives
Session Day   :   9      HCs FOR THIRD READING       Date   :   1/22/2026
Roll Call     :   2              HC 1
                           ROBERTS (161)
                           ETHICS REPORT
                             6573H.01I
                         PREVIOUS QUESTION
Y   - BROWN                 Y   - DURNELL
""",
    "https://example.test/009.003.pdf": """UNOFFICIAL COPY        103rd General Assembly
Session Day   :   9      HCs FOR THIRD READING       Date   :   1/22/2026
Roll Call     :   3              HC 1
                           ROBERTS (161)
                           ETHICS REPORT
                             6573H.01I
Y   - BROWN                 Y   - DURNELL
""",
}


class TestTextRollCalls(unittest.TestCase):
    def scraper(self):
        scraper = MOBillScraper.__new__(MOBillScraper)
        scraper.urlretrieve = lambda url: (url, None)
        scraper.warning = mock.Mock()
        return scraper

    def parse(self, scraper, votes):
        bill = Bill("HC 1", "2026", "Ethics report", chamber="lower")
        response = lxml.etree.fromstring(HC1_XML)
        with (
            mock.patch(
                "mo.bills.convert_pdf",
                lambda filename, _: ROLL_CALL_TEXT[filename].encode(),
            ),
            mock.patch("mo.bills.os.remove"),
        ):
            return list(scraper.parse_house_text_roll_calls(response, bill, votes, []))

    def test_roll_calls_on_no_action_become_votes(self):
        votes = self.parse(self.scraper(), [])

        self.assertEqual(
            [(v.motion_text, v.motion_classification) for v in votes],
            [
                (
                    "HCs FOR THIRD READING: PREVIOUS QUESTION"
                    " - AYES: 138 NOES: 8 PRESENT: 2",
                    [],
                ),
                ("HCs FOR THIRD READING - AYES: 138 NOES: 10 PRESENT: 1", ["passage"]),
            ],
        )
        for vote in votes:
            vote.validate()
        self.assertEqual(str(votes[0].start_date)[:10], "2026-01-22")
        self.assertEqual(votes[1].sources[0]["url"], "https://example.test/009.003.pdf")

    def test_roll_call_already_on_an_action_is_skipped(self):
        on_action = mock.Mock(
            counts=[
                {"option": "yes", "value": 138},
                {"option": "no", "value": 10},
                {"option": "other", "value": 1},
            ]
        )
        votes = self.parse(self.scraper(), [on_action])

        self.assertEqual(len(votes), 1)
        self.assertIn("PREVIOUS QUESTION", votes[0].motion_text)


if __name__ == "__main__":
    unittest.main()
