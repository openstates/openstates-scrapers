import unittest
from unittest import mock

import lxml.html
import scrapelib
from openstates.scrape import Bill

from mi.bills import MIBillScraper


SEARCH_RESULTS_WITH_DUPLICATE_BILL = """
<html><body>
  <div class="tableScrollWrapper">
    <table><tbody>
      <tr><td><a href="/Home/GetObject?objectName=2025-HB-4841">HB 4841 of 2025</a></td></tr>
      <tr><td><a href="/Home/GetObject?objectName=2025-HB-4842">HB 4842 of 2025</a></td></tr>
      <tr><td><a href="/Home/GetObject?objectName=2025-HB-4841">HB 4841 of 2025</a></td></tr>
    </tbody></table>
  </div>
</body></html>
"""


SB_78_HISTORY = """<div id="History"><table><tbody><tr>
<td>5/21/2025</td>
<td><a href="/Home/GetObject?objectName=2025-SJ-05-21-046">SJ 46</a> Pg. 589</td>
<td>PASSED ROLL CALL # 139 YEAS 23 NAYS 11 EXCUSED 3 NOT VOTING 0</td>
</tr></tbody></table></div>"""


class TestMIBillScraper(unittest.TestCase):
    def test_scrape_skips_duplicate_bill_urls_from_search_results(self):
        scraper = MIBillScraper.__new__(MIBillScraper)
        scraper.get = mock.Mock(
            return_value=mock.Mock(content=SEARCH_RESULTS_WITH_DUPLICATE_BILL)
        )
        scraper.scrape_bill = mock.Mock(return_value=[])

        list(scraper.scrape("2025-2026"))

        self.assertEqual(scraper.scrape_bill.call_count, 2)
        self.assertEqual(
            [call.args[2] for call in scraper.scrape_bill.call_args_list],
            [
                "https://legislature.mi.gov/Bills/Bill?ObjectName=2025-HB-4841",
                "https://legislature.mi.gov/Bills/Bill?ObjectName=2025-HB-4842",
            ],
        )

    def test_scrape_votes_counts_excused_and_not_voting_from_action(self):
        scraper = MIBillScraper.__new__(MIBillScraper)
        scraper.get_journal = mock.Mock(return_value=b"")
        scraper.parse_roll_call = mock.Mock(
            return_value={"yes": ["Aiyash", "Alexander"], "no": [], "other": []}
        )
        page = lxml.html.fromstring(
            """<div id="History"><table><tbody><tr>
            <td>4/15/2026</td>
            <td><a href="?objectname=2026-HJ-04-15-027">HJ 27</a></td>
            <td>passed; given immediate effect Roll Call #112 Yeas 2 Nays 0
            Excused 1 Not Voting 4</td>
            </tr></tbody></table></div>"""
        )
        bill = Bill("HB 5577", "2025-2026", "A bill", chamber="lower")

        (vote,) = scraper.scrape_votes(bill, page)

        counts = {c["option"]: c["value"] for c in vote.counts}
        self.assertEqual(
            counts, {"yes": 2, "no": 0, "other": 0, "excused": 1, "not voting": 4}
        )
        self.assertEqual(len(vote.votes), 2)

    def test_scrape_votes_uses_previous_day_journal_when_linked_one_is_missing(self):
        # 2025 SB 78: the bill page links 2025-SJ-05-21-046, but roll call 139
        # is in 2025-SJ-05-20-046
        scraper = MIBillScraper.__new__(MIBillScraper)

        def get_journal(url):
            if "05-21" in url:
                raise scrapelib.HTTPError(mock.Mock(status_code=404, url=url))
            return b""

        scraper.get_journal = get_journal
        scraper.warning = mock.Mock()
        scraper.parse_roll_call = mock.Mock(
            return_value={"yes": ["Anthony"], "no": ["Albert"], "other": []}
        )
        page = lxml.html.fromstring(SB_78_HISTORY)
        bill = Bill("SB 78", "2025-2026", "A bill", chamber="upper")

        (vote,) = scraper.scrape_votes(bill, page)

        url = scraper.parse_roll_call.call_args.args[0]
        self.assertTrue(url.endswith("/2025-SJ-05-20-046.htm"), url)
        self.assertEqual(vote.sources[0]["url"], url)

    def test_scrape_votes_keeps_action_counts_when_no_journal_found(self):
        scraper = MIBillScraper.__new__(MIBillScraper)

        def get_journal(url):
            raise scrapelib.HTTPError(mock.Mock(status_code=404, url=url))

        scraper.get_journal = get_journal
        scraper.warning = mock.Mock()
        scraper.parse_roll_call = mock.Mock()
        page = lxml.html.fromstring(SB_78_HISTORY)
        bill = Bill("SB 78", "2025-2026", "A bill", chamber="upper")
        bill.add_source("https://legislature.mi.gov/Bills/Bill?ObjectName=2025-SB-0078")

        (vote,) = scraper.scrape_votes(bill, page)

        scraper.parse_roll_call.assert_not_called()
        counts = {c["option"]: c["value"] for c in vote.counts}
        self.assertEqual(counts, {"yes": 23, "no": 11, "excused": 3, "not voting": 0})
        self.assertEqual(vote.result, "pass")
        self.assertEqual(vote.sources[0]["url"], bill.sources[0]["url"])


if __name__ == "__main__":
    unittest.main()
