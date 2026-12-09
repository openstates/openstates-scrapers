from openstates.scrape import Scraper

# legis.iowa.gov sometimes answers 200 with a JS bot-check page and no data.
# It's transient, so a plain retry gets the real page.
_BOT_CHECK_MARKER = b"eval(function(p,a,c,k,e,d)"


def is_bot_check(response):
    return _BOT_CHECK_MARKER in response.content[:500]


class IAScraper(Scraper):
    # scrapelib retries a rejected response with backoff, then raises HTTPError
    def accept_response(self, response, **kwargs):
        return super().accept_response(response) and not is_bot_check(response)

    def should_cache_response(self, response):
        return super().should_cache_response(response) and not is_bot_check(response)

    def get_session_id(self, session):
        # https://www.legis.iowa.gov/legislation/BillBook
        # select[@name="gaList"]
        for i in self.jurisdiction.legislative_sessions:
            if i["identifier"] == session:
                if "extras" in i and "ordinal" in i["extras"]:
                    return i["extras"]["ordinal"]

        return {
            "2011-2012": "84",
            "2013-2014": "85",
            "2015-2016": "86",
            "2017-2018": "87",
            "2019-2020": "88",
            "2021-2022": "89",
            "2023-2024": "90",
        }[session]
