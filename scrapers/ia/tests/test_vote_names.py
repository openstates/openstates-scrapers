import unittest

import lxml.html

from ..votes import IAVoteScraper, classify_motion, selected_journal_session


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


def journals_page(ga, session):
    # Trimmed from legis.iowa.gov/legislation/journals/senate
    return lxml.html.fromstring(
        f"""<html><body>
        <ul><li class=" selected"><a href="/legislation">Legislation</a></li></ul>
        <ul class="ga">
          <li class="selected nocsscolor" data-ga="{ga}" data-session="{session}">
            <span>General Assembly: {ga} Session: {session}</span>
          </li>
        </ul>
        </body></html>"""
    )


class TestSelectedJournalSession(unittest.TestCase):
    def test_returns_rendered_ga_and_session(self):
        self.assertEqual(selected_journal_session(journals_page(91, 1)), ("91", "1"))

    def test_unconvened_ga_falls_back_to_latest(self):
        # ?ga=92&session=1 in Dec 2026 renders GA 91 session 2
        served = selected_journal_session(journals_page(91, 2))
        self.assertNotEqual(served, ("92", "1"))

    def test_missing_selector(self):
        doc = lxml.html.fromstring("<html><body><p>nope</p></body></html>")
        self.assertEqual(selected_journal_session(doc), (None, None))
