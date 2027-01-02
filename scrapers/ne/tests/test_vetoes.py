from unittest import mock

import lxml.html
import pytest

from ne.bills import NEBillScraper

# history of LB319 (2025), vetoed with a failed override, newest first as on the site
# https://nebraskalegislature.gov/bills/view_bill.php?DocumentID=59057
LB319 = """
<html><body>
<div class="main-content"><h2>LB319 - Change provisions relating to SNAP</h2></div>
<div></div>
<div><div></div><div><div></div><div><div><div></div><div></div><div>
  <div><ul><li>Introduced By: <a>Rountree</a></li></ul></div>
</div></div></div></div></div>
<table class="table history"><tbody>
<tr><td>May 19, 2025</td>
  <td>Failed to become law notwithstanding the objections of the Governor 24-24-1</td>
  <td><a href="https://nebraskalegislature.gov/bills/view_votes.php?KeyID=5900">Vote</a></td></tr>
<tr><td>May 15, 2025</td>
  <td>Rountree MO259 That the bill becomes law notwithstanding the objections of the Governor filed</td></tr>
<tr><td>May 15, 2025</td>
  <td>Returned by Governor without approval on May 14, 2025</td></tr>
<tr><td>May 14, 2025</td><td>Presented to Governor on May 14, 2025</td></tr>
<tr><td>May 14, 2025</td>
  <td>Passed on Final Reading 32-17*-0</td>
  <td><a href="https://nebraskalegislature.gov/bills/view_votes.php?KeyID=5800">Vote</a></td></tr>
</tbody></table>
</body></html>
"""


def scraper():
    return NEBillScraper(mock.Mock(), "/tmp")


@pytest.mark.parametrize(
    "action, expected",
    [
        ("Returned by Governor without approval on May 20, 2025", "executive-veto"),
        (
            "Approved by Governor with line-item veto on April 4, 2022",
            ["executive-signature", "executive-veto-line-item"],
        ),
        ("Approved by Governor on May 21, 2025", "executive-signature"),
        (
            "Passed notwithstanding objections of Governor 30-19-0",
            "veto-override-passage",
        ),
        (
            "Passed notwithstanding objections of the Governor 32-15-2",
            "veto-override-passage",
        ),
        (
            "Failed to become law notwithstanding the objections of the Governor 24-24-1",
            "veto-override-failure",
        ),
        ("Passed on Final Reading 32-17*-0", "passage"),
    ],
)
def test_action_types(action, expected):
    assert scraper().action_types(action) == expected


def test_vetoed_bill():
    pages = [lxml.html.fromstring(LB319)] + [lxml.html.fromstring("<html/>")] * 2
    with mock.patch.object(NEBillScraper, "lxmlize", side_effect=pages):
        bill, override, passage = scraper().bill_info("bill", "109", "index")

    assert [(a["classification"], a["organization_id"]) for a in bill.actions] == [
        (["veto-override-failure"], '~{"classification": "legislature"}'),
        (["filing"], '~{"classification": "legislature"}'),
        (["executive-veto"], '~{"classification": "executive"}'),
        (["executive-receipt"], '~{"classification": "executive"}'),
        (["passage"], '~{"classification": "legislature"}'),
    ]
    assert (override.motion_classification, override.result) == (
        ["veto-override"],
        "fail",
    )
    assert passage.motion_classification == ["passage"]
