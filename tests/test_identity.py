"""Every request to a job site says who we are, and a bot check is not retried."""

from __future__ import annotations

import re
from pathlib import Path
from typing import cast

import pytest
import requests
import responses
from requests.adapters import HTTPAdapter

from scraper.boards import SCRAPERS
from scraper.boards.base import (
    USER_AGENT,
    BaseScraper,
    RefusedError,
    get_json_with_retry,
    make_session,
    session_scope,
)
from scraper.config_types import CompanyConfig
from scraper.link_parser import JobParseError, parse_job_url

ROOT = Path(__file__).resolve().parent.parent

# Enough fields for every board to get as far as its first request.
ANY_COMPANY: dict[str, object] = {
    "name": "Acme",
    "url": "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/careers/jobs",
    "token": "acme",
    "slug": "acme",
    "company": "acme",
    "company_id": "acme",
    "board_id": "acme",
    "agency": "acme",
    "tenant": "acme",
    "cid": "acme",
    "guid": "acme",
    "sitemap_url": "https://acme.example.com/sitemap.xml",
}


class _Stop(BaseException):
    """Ends a scrape at its first request; BaseException so no board catches it."""


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[requests.PreparedRequest]:
    sent: list[requests.PreparedRequest] = []

    def send(
        self: HTTPAdapter, request: requests.PreparedRequest, *args: object, **kwargs: object
    ) -> requests.Response:
        sent.append(request)
        raise _Stop

    monkeypatch.setattr(HTTPAdapter, "send", send)
    return sent


def test_session_keeps_the_user_agent_when_a_board_adds_headers() -> None:
    session = make_session()
    session.headers.update({"Accept": "application/json"})
    request = requests.Request("GET", "https://example.com", headers={"Accept-Language": "fr"})
    assert session.prepare_request(request).headers["User-Agent"] == USER_AGENT
    assert USER_AGENT == "JobbyBot/1.0 (+https://jobby.website)"


# usajobs is the exception: its API requires the registered email as User-Agent.
@pytest.mark.parametrize("board", sorted(set(SCRAPERS) - {"usajobs"}))
def test_every_board_sends_the_honest_user_agent(
    board: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLIMATEBASE_APP_ID", "x")
    monkeypatch.setenv("CLIMATEBASE_API_KEY", "x")
    sent = _capture(monkeypatch)
    company = cast(CompanyConfig, {**ANY_COMPANY, "board": board})
    with session_scope(), pytest.raises(_Stop):
        scrapers: dict[str, type[BaseScraper]] = dict(SCRAPERS)
        scrapers[board](company).fetch_jobs()
    assert [r.headers["User-Agent"] for r in sent] == [USER_AGENT]


@pytest.mark.parametrize(
    "url",
    [
        "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/x/Role_R1",
        "https://ats.rippling.com/acme/jobs/1",
        "https://example.com/careers/1",
    ],
)
def test_link_parser_sends_the_honest_user_agent(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _capture(monkeypatch)
    with pytest.raises((_Stop, JobParseError)):
        parse_job_url(url)
    assert [r.headers["User-Agent"] for r in sent] == [USER_AGENT]


def test_no_browser_like_user_agent_in_the_code() -> None:
    browser = re.compile(r"Mozilla/|AppleWebKit|Chrome/\d|Safari/\d|Firefox/\d|sec-ch-ua", re.I)
    found = [
        f"{path.relative_to(ROOT)}:{number}"
        for folder in ("scraper", "scripts")
        for path in sorted((ROOT / folder).rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if browser.search(line)
    ]
    assert found == []


@pytest.mark.parametrize(
    "status, headers",
    [
        (429, {"Server": "cloudflare", "Content-Type": "text/html"}),
        (429, {"cf-mitigated": "challenge", "Retry-After": "0"}),
        (503, {"cf-mitigated": "challenge"}),
    ],
)
def test_bot_check_is_not_sent_again(status: int, headers: dict[str, str]) -> None:
    with responses.RequestsMock() as mock:
        mock.add(responses.GET, "https://example.com/jobs", status=status, headers=headers)
        with pytest.raises(RefusedError):
            make_session().get("https://example.com/jobs")
        assert len(mock.calls) == 1


def test_bot_check_served_as_200_is_not_asked_again() -> None:
    with responses.RequestsMock() as mock:
        mock.add(responses.GET, "https://example.com/jobs", body="<title>Just a moment...</title>")
        with pytest.raises(RefusedError):
            get_json_with_retry(lambda: make_session().get("https://example.com/jobs"), "Acme")
        assert len(mock.calls) == 1
