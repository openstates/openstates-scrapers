"""
Regression check for KY bills with a single sponsor (openstates/issues#1473).

The bill page heads the sponsor row "Sponsors", or "Sponsor" when there is
only one, and the scraper only matched "Sponsors", so every single-sponsor
bill was saved with no sponsors at all.

Both fixtures are real 2026RS bill pages from apps.legislature.ky.gov:
SB 142 has one sponsor, SB 1 has five.
Run directly: `PYTHONPATH=./scrapers python3 -m scrapers.ky.tests.test_sponsor_parsing`
"""

import os
import tempfile

import lxml.html
from openstates.scrape import Bill

from ..bills import KYBillScraper

HERE = os.path.dirname(__file__)


def _sponsors(page_name, bill_id):
    with open(os.path.join(HERE, "testdata", page_name), "rb") as f:
        page = lxml.html.fromstring(f.read())
    with tempfile.TemporaryDirectory() as tmp:
        scraper = KYBillScraper({"name": "Kentucky"}, tmp, strict_validation=False)
        bill = Bill(bill_id, legislative_session="2026RS", chamber="upper", title="t")
        scraper.parse_sponsors(page, bill)
    return [(s["name"], s["primary"]) for s in bill.sponsorships]


def test_single_sponsor_row():
    assert _sponsors("sb142_2026rs.html", "SB 142") == [("B. Smith", True)]


def test_several_sponsors_row():
    names = [name for name, _ in _sponsors("sb1_2026rs.html", "SB 1")]
    assert names == ["D. Givens", "S. West", "D. Douglas", "L. Tichenor", "M. Wilson"]


def demo():
    test_single_sponsor_row()
    test_several_sponsors_row()
    print("OK: KY sponsors are read from both 'Sponsor' and 'Sponsors' rows")


if __name__ == "__main__":
    demo()
