import re
from utils.actions import Rule, BaseCategorizer

# a bill, not an amendment: HB 5, SCR 20, SS 1 for SB 33
BILL_ID = r"[HS](?!A )[A-Z]* \d"
# "Reason Taken:" naming anything but the bill ("Motion to Suspend Rules on
# HB 245") means the roll call was on a motion
ON_BILL = rf"(?!.*Reason Taken: (?!{BILL_ID}))"

rules = (
    Rule([r"Amendment (?P<bills>.+?) -\s+Laid On Table"], ["amendment-deferral"]),
    Rule([r"(?<!un)favorable"], ["committee-passage-favorable"]),
    Rule(["Amendment (?P<bills>.+?) defeated"], ["amendment-failure"]),
    Rule(["introduced and adopted in lieu of (?P<bills>.+)"], ["introduction"]),
    Rule(["^Adopted in lieu of the original bill"], ["introduction"]),
    Rule(["assigned to (?P<committees>.+?) Committee in"], ["referral-committee"]),
    Rule(["Signed by Governor"], ["executive-signature"]),
    Rule([r"Amendment (?P<bills>[\w\s]+?) Introduced"], ["amendment-introduction"]),
    Rule(["Amendment (?P<bills>.+?) -  Passed"], ["amendment-passage"]),
    # flexible whitespace would let "Taken:\s{,10}" stop short of the bill id
    Rule([f"^Passed by{ON_BILL}"], ["passage"], flexible_whitespace=False),
    Rule([f"^Defeated{ON_BILL}"], ["failure"], flexible_whitespace=False),
    Rule(["unfavorable"], ["committee-passage-unfavorable"]),
    Rule([r"Reported Out of Committee \((?P<committees>.+?)\)"], ["committee-passage"]),
    Rule(["Vetoed by Governor"], ["executive-veto"]),
    Rule(["^Veto Override Passed"], ["veto-override-passage"]),
    Rule(
        ["^Veto Override Failed", "motion to Repass .+ Defeated"],
        ["veto-override-failure"],
    ),
    Rule(["^Line-Item Veto"], ["executive-veto-line-item"]),
    Rule(["Enacted into Law", "Enact w/o Sign by Governor"], ["became-law"]),
    Rule([r"Amendment (?P<bills>.+?)\s+-\s+Introduced"], ["amendment-introduction"]),
    Rule([r"Amendment (?P<bills>[\w\s]+?) Passed"], ["amendment-passage"]),
    Rule(
        [r"Amendment (?P<bills>.+?) -  Defeated by House of .+?\. Votes: Defeated"],
        ["amendment-failure"],
    ),
    Rule(["^Introduced"], ["introduction"]),
    Rule(["Amendment (?P<bills>.+?) -  Defeated in House"], ["amendment-failure"]),
    Rule(["^Passed in House"], ["passage"]),
)


class Categorizer(BaseCategorizer):
    rules = rules

    def post_categorize(self, attrs):
        res = set()
        if "legislators" in attrs:
            for text in attrs["legislators"]:
                rgx = r"(,\s+(?![a-z]\.)|\s+and\s+)"
                legs = re.split(rgx, text)
                legs = filter(lambda x: x not in [", ", " and "], legs)
                res |= set(legs)
        attrs["legislators"] = list(res)

        res = set()
        if "committees" in attrs:
            for text in attrs["committees"]:
                text = text.strip()
                res.add(text)
        attrs["committees"] = list(res)
        return attrs


def get_actor(
    action_text,
    chamber,
    rgxs=(
        (re.compile(r"(in|by) senate", re.IGNORECASE), "upper"),
        (re.compile(r"(in|by) house", re.IGNORECASE), "lower"),
        (re.compile(r"by governor", re.IGNORECASE), "governor"),
    ),
):
    """Guess the actor for a particular action."""
    for r, actor in rgxs:
        m = r.search(action_text)
        if m:
            return actor
    return chamber
