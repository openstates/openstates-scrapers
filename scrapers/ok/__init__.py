from openstates.scrape import State
from .bills import OKBillScraper
from .events import OKEventScraper


class Oklahoma(State):
    scrapers = {
        "events": OKEventScraper,
        "bills": OKBillScraper,
    }
    # Sessions are named on OK's website as "{odd year} regular session" until the even year,
    # when all data rolls over. For example, even year sessions include all odd-year-session bills.
    # We have opted to name sessions {odd-even} Regular Session and treat them as such.
    # - If adding a new odd-year session, add a new entry and copy the biennium pattern as above
    # - If adding an even-year session, all you'll need to do is:
    #   - update the `_scraped_name`
    #   - update the session slug in the Bill scraper
    #   - ignore the odd-year session
    legislative_sessions = [
        {
            "_scraped_name": "2012 Regular Session",
            "identifier": "2011-2012",
            "name": "2011-2012 Regular Session",
            "start_date": "2011-02-07",
            "end_date": "2012-05-25",
        },
        {
            "_scraped_name": "2012 Special Session",
            "identifier": "2012SS1",
            "name": "2012 Special Session",
            "start_date": "2012-06-01",
            "end_date": "2012-06-02",
        },
        {
            "_scraped_name": "2014 Regular Session",
            "identifier": "2013-2014",
            "name": "2013-2014 Regular Session",
            "start_date": "2013-02-04",
            "end_date": "2014-05-24",
        },
        {
            "_scraped_name": "2013 Special Session",
            "identifier": "2013SS1",
            "name": "2013 Special Session",
            "start_date": "2013-09-02",
            "end_date": "2013-09-09",
        },
        {
            "_scraped_name": "2016 Regular Session",
            "identifier": "2015-2016",
            "name": "2015-2016 Regular Session",
            "start_date": "2015-02-02",
            "end_date": "2016-05-27",
        },
        {
            "_scraped_name": "2017 First Special Session",
            "identifier": "2017SS1",
            "name": "2017 First Special Session",
            "start_date": "2017-09-25",
            "end_date": "2017-11-17",
        },
        {
            "_scraped_name": "2017 Second Special Session",
            "identifier": "2017SS2",
            "name": "2017 Second Special Session",
            "start_date": "2017-12-18",
            "end_date": "2018-04-19",
        },
        {
            "_scraped_name": "2018 Regular Session",
            "identifier": "2017-2018",
            "name": "2017-2018 Regular Session",
            "start_date": "2017-02-06",
            "end_date": "2018-05-31",
        },
        {
            "_scraped_name": "2019 Regular Session",
            "identifier": "2019-2020",
            "name": "2019-2020 Regular Session",
            "start_date": "2019-01-08",
            "end_date": "2019-05-22",
        },
        {
            "_scraped_name": "2020 First Special Session",
            "identifier": "2020SS1",
            "name": "2020 First Special Session",
            "start_date": "2020-04-06",
            "end_date": "2020-05-22",
        },
        {
            "_scraped_name": "2020 Regular Session",
            "identifier": "2020",
            "name": "2020 Regular Session",
            "start_date": "2019-02-03",
            "end_date": "2020-05-22",
        },
        {
            "_scraped_name": "2021 Regular Session",
            "identifier": "2021",
            "name": "2021 Regular Session",
            "start_date": "2021-02-01",
            "end_date": "2021-05-27",
        },
        {
            "_scraped_name": "2022 Regular Session",
            "identifier": "2022",
            "name": "2022 Regular Session",
            "start_date": "2022-02-07",
            "end_date": "2022-05-27",
            "active": False,
        },
        {
            "_scraped_name": "2021 First Special Session",
            "identifier": "2021SS1",
            "name": "2021 First Special Session",
            "start_date": "2021-11-15",
            "end_date": "2021-11-26",
            "active": False,
        },
        {
            "_scraped_name": "2022 Second Special Session",
            "identifier": "2022SS2",
            "name": "2022 Second Special Session",
            "start_date": "2022-05-18",
            "end_date": "2022-05-29",
            "active": False,
        },
        {
            "_scraped_name": "2022 Third Special Session",
            "identifier": "2022SS3",
            "name": "2022 Third Special Session",
            "start_date": "2022-06-13",
            "end_date": "2022-06-16",
            "active": False,
        },
        {
            "_scraped_name": "2023 Regular Session",
            "identifier": "2023",
            "name": "2023 Regular Session",
            "start_date": "2023-02-06",
            "end_date": "2023-05-26",
            "active": False,
        },
        {
            "_scraped_name": "2023 First Special Session",
            "identifier": "2023S1",
            "name": "2023 First Special Session",
            "start_date": "2023-05-17",
            "end_date": "2023-07-31",
            "active": False,
        },
        {
            "_scraped_name": "2023 Second Special Session",
            "identifier": "2023S2",
            "name": "2023 Second Special Session",
            "start_date": "2023-10-03",
            "end_date": "2023-10-04",
            "active": False,
        },
        {
            "_scraped_name": "2024 Regular Session",
            "identifier": "2024",
            "name": "2024 Regular Session",
            "start_date": "2024-02-05",
            "end_date": "2024-05-31",
            "active": False,
        },
        {
            "_scraped_name": "2024 Third Special Session",
            "identifier": "2024S3",
            "name": "2024 Third Special Session",
            "start_date": "2024-01-29",
            "end_date": "2024-01-30",
            "active": False,
        },
        {
            "_scraped_name": "2024 Fourth Special Session",
            "identifier": "2024S4",
            "name": "2024 Fourth Special Session",
            "start_date": "2024-06-12",
            # TODO: update end date
            "end_date": "2024-06-21",
            "active": False,
        },
        {
            "_scraped_name": "2025 Regular Session",
            "identifier": "2025",
            "name": "2025 Regular Session",
            "start_date": "2025-02-03",
            "end_date": "2025-05-30",
            "active": False,
            "extras": {"house_speaker": "Hilbert"},
        },
        {
            "_scraped_name": "2026 Regular Session",
            "identifier": "2026",
            "name": "2026 Regular Session",
            "start_date": "2026-02-02",
            "end_date": "2026-05-29",
            "active": False,
            "extras": {"house_speaker": "Hilbert"},
        },
        {
            "_scraped_name": "2027 Regular Session",
            "identifier": "2027",
            "name": "2027 Regular Session",
            # TODO real dates
            "start_date": "2027-02-01",
            "end_date": "2027-05-28",
            "active": True,
        },
    ]
    ignored_scraped_sessions = [
        "2021 Regular Session - Web",
        "2020 Second Special Session",
        "2020 Regular Session (web)",
        "2017 Regular Session",
        "2015 Regular Session",
        "2013 Regular Session",
        "2011 Regular Session",
        "2010 Regular Session",
        "2009 Regular Session",
        "2008 Regular Session",
        "2007 Regular Session",
        "2006 Second Special Session",
        "2006 Regular Session",
        "2005 Special Session",
        "2005 Regular Session",
        "2004 Special Session",
        "2004 Regular Session",
        "2003 Regular Session",
        "2002 Regular Session",
        "2001 Special Session",
        "2001 Regular Session",
        "2000 Regular Session",
        "1999 Special Session",
        "1999 Regular Session",
        "1998 Regular Session (WEB)",
        "1998 Regular Session",
        "1997 Regular Session",
        "1996 Regular Session",
        "1995 Regular Session (web)",
        "1995 Regular Session",
        "1994 Second Special Session",
        "1994 First Special Session",
        "1994 Regular Session",
        "1993 Regular Session",
    ]

    def get_session_list(self):
        from utils import url_xpath

        sessions = url_xpath(
            "https://webapps.oklegislature.gov/WebApplication3/WebForm1.aspx",
            "//select[@name='cbxSessionId']/option/text()",
            verify=False,
        )
        # OK Sometimes appends (Mainsys) to their session listings
        sessions = [
            s.replace("(Mainsys)", "").replace("(PROD)", "").strip() for s in sessions
        ]
        return sessions
