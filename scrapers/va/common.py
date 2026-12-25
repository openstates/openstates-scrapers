import datetime
import re

import dateutil.parser

# found at https://lis.virginia.gov/lis.htm
# in the OTHER SESSIONS select box
SESSION_SITE_IDS = {
    "2010": "101",
    "2011": "111",
    "2011specialI": "112",
    "2012": "121",
    "2012specialI": "122",
    "2013": "131",
    "2013specialI": "132",
    "2014": "141",
    "2014specialI": "142",
    "2015": "151",
    "2015specialI": "152",
    "2016": "161",
    "2017": "171",
    "2018": "181",
    "2018specialI": "182",
    "2018specialII": "183",
    "2019": "191",
    "2019specialI": "192",
    "2020": "201",
    "2020specialI": "202",
    "2021": "211",
    "2021s1": "212",
    "2021S2": "213",
    "2022": "221",
    "2022S1": "222",
    "2023": "231",
    "2023S1": "232",
    "2024": "241",
    "2024S1": "242",
    "2025": "20251",
    "2026": "20261",
    "2026S1": "20262",
    "2027": "20271",
}

COMBINED_SESSIONS = {"221": ["222", "231", "232", "241", "242"]}


def tag_introduction(bill):
    """
    A prefiled bill isn't introduced until it is offered in its chamber. LIS only
    gives that date inside the prefiling action, e.g. "Prefiled and ordered
    printed; Offered 01-14-2026 26101997D", so the prefiling is the introduction
    only when the bill was offered by the day it was filed.
    """
    for prefiled in bill.actions:
        match = re.match(
            r"Prefiled.*?; Offered ([\d/-]+)", prefiled["description"], re.IGNORECASE
        )
        if not match:
            continue
        offered = dateutil.parser.parse(match.group(1)).date()
        # The 2025 House opened on January 13, not January 8 as planned. The
        # printed bills have the right date but the actions weren't updated.
        if bill.identifier.startswith("H") and offered == datetime.date(2025, 1, 8):
            offered = datetime.date(2025, 1, 13)
        if offered <= prefiled["date"]:
            prefiled["classification"].append("introduction")
        return
