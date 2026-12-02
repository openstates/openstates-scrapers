from types import SimpleNamespace
from unittest.mock import Mock, patch

from ..bills import IABillScraper


def test_scrape_stops_when_all_bills_page_is_for_wrong_ga():
    page = """
    <html><body>
      <ul class="selectionList ga" data-start="91" data-end="80">
        <li class="selected nocsscolor" data-ga="91">
          <span>General Assembly: 91&nbsp;
            <span class="r">(01/13/2025 - 01/10/2027)</span>
          </span>
        </li>
      </ul>
      <table id="sortableTable"><tbody>
        <tr><td></td><td><a>HF 1</a></td></tr>
      </tbody></table>
    </body></html>
    """
    scraper = IABillScraper.__new__(IABillScraper)
    scraper.scrape_prefiles = Mock(return_value=[])
    scraper.get_session_id = Mock(return_value=92)
    scraper.scrape_all_subjects = Mock(return_value={})
    scraper.warning = Mock()

    request_session = Mock()
    request_session.get.return_value = SimpleNamespace(text=page)
    with patch("scrapers.ia.bills.requests.Session", return_value=request_session):
        assert list(scraper.scrape(session="2027")) == []

    scraper.warning.assert_called_once_with(
        "All Bills page returned General Assembly 91 when 92 was requested; "
        "skipping introduced bills."
    )
    scraper.scrape_all_subjects.assert_not_called()
