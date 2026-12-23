import re


def test_wy_determine_vote_result_supermajority_failures():
    from scrapers.wy.bills import WYBillScraper

    # Veto override failed despite yes > no (requires 2/3 of elected members)
    assert (
        WYBillScraper._determine_vote_result(
            {
                "action": "Did Not Override Veto 36-21-5-0-0",
                "yesVotesCount": 36,
                "noVotesCount": 21,
            }
        )
        == "fail"
    )
    # Budget-session introduction failed despite yes > no (requires 2/3)
    assert (
        WYBillScraper._determine_vote_result(
            {
                "action": "H Failed Introduction 37-25-0-0-0",
                "yesVotesCount": 37,
                "noVotesCount": 25,
            }
        )
        == "fail"
    )
    # Line item veto override failed despite yes > no
    assert (
        WYBillScraper._determine_vote_result(
            {
                "action": "Did Not Override Line Item Veto 41-19-1-1-0",
                "yesVotesCount": 41,
                "noVotesCount": 19,
            }
        )
        == "fail"
    )
    # Normal passing vote
    assert (
        WYBillScraper._determine_vote_result(
            {
                "action": "H Introduced and Referred to H06 - Travel 44-17-1-0-0",
                "yesVotesCount": 44,
                "noVotesCount": 17,
            }
        )
        == "pass"
    )
    # Normal failing vote
    assert (
        WYBillScraper._determine_vote_result(
            {
                "action": "Amendment failed 12-48-2-0-0",
                "yesVotesCount": 12,
                "noVotesCount": 48,
            }
        )
        == "fail"
    )
