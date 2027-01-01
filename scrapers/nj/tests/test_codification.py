import pytest

from ..bills import NJBillScraper

split = NJBillScraper.split_codification


# Codification texts as MAINBILL.TXT gives them (2026-2027 session).
@pytest.mark.parametrize(
    "text, cites",
    [
        ("43:21-19", ["43:21-19"]),
        ("19:4A-1 to 19:4A-22", ["19:4A-1 to 19:4A-22"]),
        (
            "27:25-27, 27:25-26, 27:25-28, 27:25-29 et al",
            ["27:25-27", "27:25-26", "27:25-28", "27:25-29"],
        ),
        (
            "18A:73-25.11 and Note to 34:1A-53",
            ["18A:73-25.11", "Note to 34:1A-53"],
        ),
        (
            "45:9-37.68a, 45:9-37.53 to 45:9-37.55 et al",
            ["45:9-37.68a", "45:9-37.53 to 45:9-37.55"],
        ),
        (
            "2C:35-10f, 24:6I-48.6 and 2C:35-10g",
            ["2C:35-10f", "24:6I-48.6", "2C:35-10g"],
        ),
        ("40:48E-7 & 40:48E-8", ["40:48E-7", "40:48E-8"]),
    ],
)
def test_sections_become_citations(text, cites):
    assert split(text) == cites


@pytest.mark.parametrize(
    "text",
    ["APPROPRIATION", "Appropriation", "TEMPORARY & EXECUTED", "Temporary & Executed"],
)
def test_words_without_a_section_give_no_citation(text):
    assert split(text) == []
