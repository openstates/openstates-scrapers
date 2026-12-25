import datetime

from spatula import JsonListPage, SkipItem, URL
from openstates.models import ScrapePerson


class Legislators(JsonListPage):
    source = URL(
        "https://www.legmt.gov/wp-json/legmt/v1/people/legislators", timeout=60
    )

    def process_page(self):
        legislators = self.data["content"]
        # After an election the site drops most outgoing members before the new
        # ones are seated, so only the incoming roster is complete by then.
        self.as_of = max(
            datetime.date.today().isoformat(),
            *(legislator["startDate"] for legislator in legislators),
        )
        yield from self._process_or_skip_loop(legislators)

    def process_item(self, item):
        name = " ".join(
            item[part].strip()
            for part in (
                "namePrefix",
                "firstName",
                "middleName",
                "lastName",
                "nameSuffix",
            )
            if item[part]
        )
        # isActive is false for members who resigned or died mid-term
        if not item["isActive"] or item["endDate"] < self.as_of:
            raise SkipItem(f"{name} left office {item['endDate']}")

        person = ScrapePerson(
            name=name,
            given_name=item["firstName"].strip(),
            family_name=item["lastName"].strip(),
            suffix=item["nameSuffix"] or "",
            state="mt",
            party=item["politicalParty"],
            chamber="upper" if item["chamber"] == "Senate" else "lower",
            district=item["districtAbbreviated"].split()[1],
            email=item["emailAddress"] or "",
            image=item["photo"]["url"] if item["photo"] else "",
        )
        url = item["links"]["profileUrl"]
        person.add_link(url)
        person.add_source(url)

        person.district_office.voice = item["phoneNumber"] or ""
        if item["addressLine"] and item["city"]:
            street = " ".join(
                filter(None, (item["addressLine"], item["optionalAddressLine"]))
            )
            person.district_office.address = (
                f"{street}, {item['city']}, {item['stateProvince']} "
                f"{item['postalCode'] or ''}"
            ).strip()

        return person
