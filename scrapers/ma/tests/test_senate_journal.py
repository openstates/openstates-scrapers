import unittest
from unittest import mock

from spatula import URL

from ma.votes import SenateJournal

JOURNAL = "https://malegislature.gov/Journal/Senate/194/1/sj05192026_1000AM.pdf"
FILLER = "Lorem ipsum dolor sit amet.\n" * 40


def roll_call(number, motion, tally="(yeas 1 - nays 2)", vote_id="No. "):
    return (
        f"{FILLER}After remarks, the question on {motion} was determined by a "
        f"call of the yeas and nays, as follows, to wit {tally} "
        f"[Yeas and Nays {vote_id}{number}]:\nYEAS.\nSmith, Ann\n1.\n"
        "NAYS.\nJones, Bob\nDoe, Cal\n2.\n"
    )


# The House budget, then three amendment roll calls titled with its Senate
# redraft S.4. The second follows amendment text naming another bill, the third
# another bill taken up mid-debate.
TEXT = (
    "The House Bill making appropriations (House, No. 5501),-- was considered.\n"
    + roll_call(1, "adoption of the amendment")
    + "Mr. Tarr moved to insert “as described in House, No. 4233”.\n"
    + roll_call(2, "adoption of the amendment", tally="(yeas 1 nays 2)")
    + "The House Bill (House, No. 4234),-- was read.\n"
    + roll_call(3, "adoption of the amendment", vote_id="")
    + "The bill (Senate, No. 2529),-- was read.\n"
    + roll_call(4, "passing it to be enacted")
    + roll_call(5, "passing the bill to be engrossed")
)

TITLES = {
    "1": ("S 4", "adoption of the amendment 423"),
    "2": ("S 4", "adoption of the amendment 179"),
    "3": ("S 4", "adoption of the amendment 426"),
    "4": ("H 4227", "passing the bill to be enacted"),
}


def title(url):
    return TITLES.get(url.rsplit("SenateRollCall", 1)[1][:-4])


class SenateJournalTest(unittest.TestCase):
    def test_bill_and_motion_per_roll_call(self):
        page = SenateJournal(source=URL(JOURNAL), votes_list=[], session="194th")
        page.text = TEXT
        with mock.patch.object(page, "get_roll_call_title", side_effect=title):
            votes = list(page.process_page())

        self.assertEqual(
            [(v.identifier, v.bill_identifier, v.motion_text) for v in votes],
            [
                ("1", "H 5501", "Adoption of the amendment 423"),
                ("2", "H 5501", "Adoption of the amendment 179"),
                ("3", "H 5501", "Adoption of the amendment 426"),
                ("4", "H 4227", "Passing the bill to be enacted"),
                ("5", "S 2529", "Passing the bill to be engrossed"),
            ],
        )
        self.assertEqual(
            [v.motion_classification for v in votes],
            [["amendment"]] * 3 + [["passage"]] * 2,
        )
        self.assertEqual(votes[0].bill, votes[2].bill)


if __name__ == "__main__":
    unittest.main()
