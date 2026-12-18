import unittest
from unittest import mock

from .. import votes
from ..votes import IAVoteScraper, classify_motion


class TestClassifyMotion(unittest.TestCase):
    def test_classify_motion(self):
        cases = {
            "Shall the bill pass?": ["passage"],
            "Shall the joint resolution be adopted and agreed to?": ["passage"],
            "Shall amendment H-8439, as amended, be adopted?": ["amendment"],
            "Shall the House concur in the Senate amendment H-8459?": ["amendment"],
            "Shall the motion to concur be adopted?": ["amendment"],
            "Shall the resolution be adopted?": ["passage"],
            "Shall the bill be moved to the Unfinished Business Calendar?": [],
            "Shall the rules be suspended to consider amendment H-8454?": [],
            "Shall the bill pass, the objections of the Governor notwithstanding?": [
                "veto-override"
            ],
        }
        for motion, expected in cases.items():
            self.assertEqual(classify_motion(motion), expected, motion)


class TestSplitNames(unittest.TestCase):
    def split(self, text):
        return IAVoteScraper.split_names(None, text)

    def test_multi_word_names_stay_whole(self):
        self.assertEqual(
            self.split("Jones                Judge   Kaufmann       Kniff McCulla"),
            ["Jones", "Judge", "Kaufmann", "Kniff McCulla"],
        )
        self.assertEqual(
            self.split("Dawson           De Witt          Dickey"),
            ["Dawson", "De Witt", "Dickey"],
        )
        self.assertEqual(
            self.split("Townsend         Trone Garriott   Weiner"),
            ["Townsend", "Trone Garriott", "Weiner"],
        )
        self.assertEqual(
            self.split("Amos Jr.             Gaines"), ["Amos Jr.", "Gaines"]
        )

    def test_presiding_markers_dropped(self):
        self.assertEqual(
            self.split("Grassley, Spkr.      Gustoff"), ["Grassley", "Gustoff"]
        )
        self.assertEqual(self.split("Wills,"), ["Wills"])
        self.assertEqual(self.split("Presiding"), [])
        self.assertEqual(self.split("Wulf    Young     Speaker"), ["Wulf", "Young"])


class TestJournalPageSource(unittest.TestCase):
    journal = (
        "   Senator Reichman moved that the bill be read the last time.\n"
        "\f1046                    JOURNAL OF THE SENATE                     1st Day\n"
        "\n"
        '   On the question "Shall the bill pass?" (H.F. 2801), the vote was:\n'
        "Yeas, 2:\n"
        "\n"
        "Alons            Bousselot\n"
        "\f1st Day                  FRIDAY, OCTOBER 2, 2026                  1047\n"
        "\n"
        "Nays, 1:\n"
        "\n"
        "Bennett\n"
        "\n"
        "  The bill, having received a constitutional majority, was declared to\n"
        "have passed the Senate and the title was agreed to.\n"
    )

    def test_source_links_to_page_where_vote_starts(self):
        url = "https://www.legis.iowa.gov/docs/publications/SJNL/20261002_SJNL.pdf"
        scraper = IAVoteScraper.__new__(IAVoteScraper)
        scraper.urlretrieve = mock.Mock(return_value=("journal.pdf", None))
        scraper.logger = mock.Mock()
        with mock.patch.object(
            votes, "convert_pdf", return_value=self.journal.encode("utf-8")
        ):
            (vote,) = scraper.scrape_journal(url, "upper", "2025-2026", None)
        self.assertEqual(vote.sources[0]["url"], url + "#page=2")
