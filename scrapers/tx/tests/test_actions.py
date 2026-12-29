import unittest

from tx.actions import Categorizer


class TestActions(unittest.TestCase):
    def test_governor_actions(self):
        for text, expected in (
            # notice of a newly filed special district bill, e.g. 89R HB 1525
            ("Transmitted to the Governor", []),
            ("Sent to the Governor", ["executive-receipt"]),
            ("Signed by the Governor", ["executive-signature"]),
        ):
            with self.subTest(text):
                attrs = Categorizer().categorize(text)
                self.assertEqual(sorted(attrs["classification"]), expected)
