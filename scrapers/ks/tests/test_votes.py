from types import SimpleNamespace

from openstates.metadata import lookup

from ..votes import KSVoteScraper

# trimmed from SB 179, 2025-03-27
VOTE_PAGE = """
<span class="list-kicker">Senate Vote</span>
<p class="list-hero-sub">Withdraw</p>
<span class="vote-hero-meta-item">event March 27, 2025</span>
<li class="vote-member" data-status="nay"><span class="vote-member-name">
  <a href="/b2025_26/legislators/sen_claeys_joseph_1/">Sen. J. Claeys</a></span></li>
<li class="vote-member" data-status="absent"><span class="vote-member-name">
  <a href="/b2025_26/legislators/sen_claeys_jr_1/">Sen. J. Claeys</a></span></li>
<li class="vote-member" data-status="nay"><span class="vote-member-name">
  <a href="/b2025_26/legislators/sen_clifford_william_1/">Sen. Clifford</a></span></li>
"""
PAGES = {
    "https://www.kslegislature.gov/vote": VOTE_PAGE,
    "https://www.kslegislature.gov/b2025_26/legislators/sen_claeys_joseph_1/": (
        '<h2 class="leg-hero-title">Joseph Claeys</h2>'
    ),
    "https://www.kslegislature.gov/b2025_26/legislators/sen_claeys_jr_1/": (
        '<h2 class="leg-hero-title">J.R. Claeys</h2>'
    ),
}


def test_members_sharing_a_name_get_their_full_names(tmp_path):
    scraper = KSVoteScraper(lookup(abbr="ks"), str(tmp_path))
    fetched = []

    def get(url, **kwargs):
        fetched.append(url)
        return SimpleNamespace(text=PAGES[url])

    scraper.get = get
    for _ in range(2):
        (vote,) = scraper.parse_vote("SB 179", next(iter(PAGES)), "2025-2026")
        assert [(v["option"], v["voter_name"]) for v in vote.votes] == [
            ("no", "Joseph Claeys"),
            ("absent", "J.R. Claeys"),
            ("no", "Clifford"),
        ]
    # two vote pages, and each shared name's member page once
    assert len(fetched) == 4
