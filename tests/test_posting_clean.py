import json
import time
from pathlib import Path

import pytest

from scraper.posting_clean import clean_posting_text

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "posting_clean.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_shared_case(case):
    assert clean_posting_text(case["input"]) == case["expected"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_cleaning_twice_changes_nothing(case):
    once = clean_posting_text(case["input"])
    assert clean_posting_text(once) == once


def test_clean_text_is_returned_as_it_is():
    text = "A plain line.\n\n- and a bullet"
    assert clean_posting_text(text) is text


@pytest.mark.parametrize(
    "nasty",
    ["<p" * 20000, "<!--" * 5000, "a.b " * 5000 + "{", " " * 50000 + "x", "\n" * 50000 + "x"],
)
def test_hostile_input_stays_fast(nasty):
    start = time.monotonic()
    clean_posting_text(nasty)
    assert time.monotonic() - start < 5
