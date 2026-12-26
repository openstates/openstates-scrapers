import re
from openstates.scrape import Scraper, VoteEvent
from openstates.exceptions import EmptyScrape

_hosts = {
    "upper": "senado.evotepr.com",
    "lower": "camara.evotepr.com",
}

_measure_types = {
    "P. del S.": "PS",
    "P. de la C.": "PC",
    "R. del S.": "RS",
    "R. de la C.": "RC",
    "R. C. del S.": "RCS",
    "R. C. de la C.": "RCC",
    "R. Conc. del S.": "RKS",
    "R. Conc. de la C.": "RKC",
    "Nombramiento": "NM",
}

_vote_types = {
    "infavor": "yes",
    "against": "no",
    "abstention": "abstain",
    "absent": "absent",
}


class PRVoteScraper(Scraper):
    # roll calls from each chamber's e-vote reports app,
    # https://votaciones.senado.evotepr.com/measures and
    # https://votaciones.camara.evotepr.com/measures
    def scrape(self, chamber=None, session=None):
        # the House has none before 2013
        if session < "2013":
            if chamber == "lower":
                raise EmptyScrape
            chamber = "upper"
        for chamber in [chamber] if chamber else _hosts:
            yield from self.scrape_chamber(session, chamber)

    def scrape_chamber(self, session, chamber):
        api = f"https://public.{_hosts[chamber]}/api"
        assemblies = self.get(f"{api}/assemblies").json()
        # ids differ between the chambers
        assembly = next(
            a["idAssembly"] for a in assemblies if a["startDate"][:4] == session[:4]
        )
        measures = self.post(
            f"{api}/reports/measures", json={"filter": {"assemblyId": assembly}}
        ).json()
        ids = [m["id"] for m in measures]
        # the API times out returning a whole session's votes at once
        for i in range(0, len(ids), 200):
            batch = self.post(
                f"{api}/reports/measures?loadVotes=true",
                json={"filter": {"measureIds": ids[i : i + 200]}},
            ).json()
            for measure in batch:
                yield from self.scrape_vote(session, chamber, measure)

    def scrape_vote(self, session, chamber, measure):
        code = _measure_types.get(measure["measureType"])
        # measureName can name measures voted together, e.g. "1173 y 1183"
        name = measure["measureName"].strip()
        if not code or not re.fullmatch(r"\d+( y \d+)*", name):
            self.warning(
                "Skipping vote on %s %s",
                measure["measureType"],
                measure["measureName"],
            )
            return

        motion = " ".join(
            x.strip()
            for x in (
                measure["measureType"],
                measure["measureName"],
                measure["measureReference"],
                measure["measureAmendment"],
            )
            if x.strip()
        )
        # "Informe Parcial" and "Informe Final" votes receive a committee's
        # investigation report on an already adopted resolution
        is_report = code in ("RS", "RC", "RKS", "RKC") and re.search(
            r"Parcial|Final", measure["measureReference"]
        )
        for number in name.split(" y "):
            vote = VoteEvent(
                chamber=chamber,
                # every vote is timestamped 12:xx UTC; only the date is real
                start_date=measure["date"][:10],
                motion_text=motion,
                result="pass" if measure["measureStatus"] == "approved" else "fail",
                classification=[] if is_report else "passage",
                legislative_session=session,
                bill=f"{code}{int(number):04d}",
                bill_chamber="lower" if code.endswith("C") else "upper",
            )
            vote.dedupe_key = f"https://public.{_hosts[chamber]}/api/reports/measures#{measure['id']}-{number}"
            vote.set_count("yes", measure["inFavor"])
            vote.set_count("no", measure["against"])
            vote.set_count("abstain", measure["abstention"])
            vote.set_count("absent", measure["absent"])
            for v in measure["votes"]:
                # names are "Last,  First"
                last, _, first = v["name"].partition(",")
                vote.vote(_vote_types[v["vote"]], f"{first.strip()} {last.strip()}")
            vote.add_source(f"https://votaciones.{_hosts[chamber]}/measures")
            yield vote
