"""Workday career page scraper.

Workday exposes an undocumented public API per company:
    POST https://<company>.wd<N>.myworkdayjobs.com/wday/cxs/<company>/<tenant>/jobs
Body: {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}
Response: {"total": N, "jobPostings": [...]} where each posting has
title, postedOn, locationsText, externalPath, bulletFields.

The list endpoint only reports "12 Locations" for multi-location postings, and
never includes the description — both live on the detail endpoint. The detail
fetch is skipped for a posting already known from the previous run (see
BaseScraper._cached_detail) — otherwise it's called unconditionally, ~3x the
request volume of a list-only scrape:
    GET <url minus "/jobs"><externalPath>
→ {"jobPostingInfo": {"location": "...", "additionalLocations": [...], "jobDescription": "<html>...", "postedOn": "..."}}

Every posting is fetched every run, up to MAX_JOBS — no age-based cutoff or
early-pagination-stop. A job leaves the pool once it stops appearing here,
not because it crossed a fixed day count (see scraper/main.py's full-replace
semantics: a full run's stored set is exactly this run's `current`).
`posted_days` is still parsed and stored on Job (it's what
scraper/db.py::write_jobs derives posted_date from), just no longer used to
filter or skip anything here.

Some tenants (confirmed on Parsons, 2026-08) omit postedOn from the list
response entirely, even though the same field is present on the detail
page — fetch_jobs() falls back to the detail value only when the list gave
nothing, since the list value is cheaper and (when present) exactly as
reliable. Only helps newly-discovered jobs: a cached (already-known)
posting's posted_on is never re-derived here (see _posted_date() in
scraper/db.py, which preserves a job's first-derived posted_date forever
once set), so this closes the gap going forward rather than backfilling
jobs already stuck with posted_days=None from a prior run.

Some tenants' search index carries dangling entries — confirmed on Airbus's
(2026-08): a posting with only `{"bulletFields": [...]}` and every other
field absent, still searchable by that requisition id, but whose own detail
endpoint 404s with "not found: Job_Posting_Anchor_ID=…" — i.e. the list/
search index and the actual posting store have drifted apart tenant-side.
There's no valid detail to ever fetch for these, so postings with no title
are skipped before attempting one.

Cloudflare security check (December 2026): most Workday tenants now and then
answer 429 with Cloudflare's "Security Check" HTML page instead of JSON. It
follows the Workday data centre in the host name (wd1, wd5, ...), not the
company. Every request goes through a per-data-centre gate:

- At most SCRAPER_WORKDAY_DC_CONCURRENCY requests at once to one data centre
  (default 8).
- A company whose *first* request is refused is given up on at once: no pause,
  no second try. Most data centres refuse nearly every company in every run,
  whatever address we ask from. Waiting and asking again made runs take 1.5 to
  3 hours instead of 50 minutes, and recovered 9 of 263 companies.
- A company that already got an answer in this run gets one short wait
  (SCRAPER_WORKDAY_DC_PAUSE_S, default 20 s), then resumes from the blocked page
  instead of starting over (NXP lost 6 good pages to one 429 on the 7th). The
  pause holds for everyone midway on that data centre. A second refusal of the
  same request, or running out of the company's time budget
  (SCRAPER_WORKDAY_BLOCK_BUDGET_S, default 75 s, under the run's 120 s
  per-company limit), ends it.

Either way WorkdaySecurityCheck is raised: the company counts as failed, keeps its
stored postings, and is not tried again in this run (it is a RefusedError).

Nothing here solves or bypasses the check: it only waits and asks less often.
An ordinary 429 (JSON, no challenge page) is retried, honouring Retry-After.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import NotRequired, TypedDict, cast

import requests

from scraper.boards.base import (
    RETRY_STATUSES,
    BaseScraper,
    RefusedError,
    make_session,
)
from scraper.config_types import WorkdayConfig
from scraper.models import Job
from scraper.text import html_to_text

PAGE_SIZE = 20
MAX_JOBS = 500  # safety cap against runaway pagination
TIMEOUT = 30

log = logging.getLogger("scraper.workday")

_POSTED_RE = re.compile(r"(\d+)\+?\s+days?\s+ago", re.IGNORECASE)
_MULTI_LOC_RE = re.compile(r"^\d+\s+locations$", re.IGNORECASE)
_DATA_CENTRE_RE = re.compile(r"\.(wd\d+)\.myworkdayjobs\.com", re.IGNORECASE)
_HOST_RE = re.compile(r"^[a-z]+://([^/]+)", re.IGNORECASE)

# Ordinary (non-challenge) 429s: attempts in all, and the wait when the answer
# gives no Retry-After.
RATE_LIMIT_ATTEMPTS = 4
RATE_LIMIT_DEFAULT_WAIT_S = 3.0
RATE_LIMIT_MAX_WAIT_S = 30.0


def _env_number(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


# Times one request is sent while it keeps getting the security check.
SECURITY_CHECK_ATTEMPTS = 2


class WorkdaySecurityCheck(RefusedError):
    """A Workday data centre answered with Cloudflare's security check page."""


@dataclass
class _DataCentreGate:
    slots: threading.BoundedSemaphore
    paused_until: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)


_gates: dict[str, _DataCentreGate] = {}
_gates_lock = threading.Lock()


def data_centre(url: str) -> str:
    """ "wd5" for https://acme.wd5.myworkdayjobs.com/..., else the host itself."""
    match = _DATA_CENTRE_RE.search(url)
    if match:
        return match.group(1).lower()
    host = _HOST_RE.match(url)
    return host.group(1).lower() if host else url


def _gate(dc: str) -> _DataCentreGate:
    with _gates_lock:
        gate = _gates.get(dc)
        if gate is None:
            limit = int(_env_number("SCRAPER_WORKDAY_DC_CONCURRENCY", 8))
            gate = _DataCentreGate(threading.BoundedSemaphore(limit))
            _gates[dc] = gate
        return gate


def reset_data_centre_gates() -> None:
    """Forget every gate and pause (tests; a long-lived process between runs)."""
    with _gates_lock:
        _gates.clear()


def is_security_check(resp: requests.Response) -> bool:
    """True for Cloudflare's challenge page, as opposed to an ordinary 429."""
    if resp.status_code not in (403, 429, 503):
        return False
    if "application/json" in resp.headers.get("Content-Type", ""):
        return False
    head = resp.text[:4000].lower()
    return (
        "cloudflare" in resp.headers.get("Server", "").lower()
        or "security check" in head
        or "just a moment" in head
        or "challenge-platform" in head
    )


def _retry_after_s(resp: requests.Response) -> float:
    try:
        wait = float(resp.headers.get("Retry-After", ""))
    except ValueError:
        wait = RATE_LIMIT_DEFAULT_WAIT_S
    return min(max(wait, 0.0), RATE_LIMIT_MAX_WAIT_S)


def _pause_data_centre(gate: _DataCentreGate, dc: str, status: int) -> float:
    """Pause dc briefly; returns when the pause ends (monotonic time)."""
    pause = _env_number("SCRAPER_WORKDAY_DC_PAUSE_S", 20)
    with gate.lock:
        now = time.monotonic()
        first = gate.paused_until <= now
        gate.paused_until = max(gate.paused_until, now + pause)
        until = gate.paused_until
    if first:
        log.warning(
            "Workday %s answered with a Cloudflare security check (HTTP %d) — "
            "pausing requests to %s for %.0fs",
            dc,
            status,
            dc,
            pause,
        )
    return until


def _wait_for_pause(gate: _DataCentreGate, dc: str, deadline: float | None) -> None:
    """Sleep until dc's pause is over, or raise if that passes the deadline."""
    while True:
        remaining = gate.paused_until - time.monotonic()
        if remaining <= 0:
            return
        if deadline is not None and time.monotonic() + remaining > deadline:
            raise WorkdaySecurityCheck(
                f"Workday {dc} is paused after a Cloudflare security check and the "
                "company's time budget would run out waiting"
            )
        time.sleep(remaining)


def block_deadline() -> float:
    """The monotonic time by which one company should stop waiting on blocks."""
    return time.monotonic() + _env_number("SCRAPER_WORKDAY_BLOCK_BUDGET_S", 75)


def gated_request(
    session: requests.Session,
    method: str,
    url: str,
    *,
    timeout: float,
    json: dict[str, str | int | dict[str, str]] | None = None,
    deadline: float | None = None,
    first: bool = False,
) -> requests.Response:
    """session.request() through this URL's data-centre gate (see module docstring).

    deadline (monotonic): stop waiting out security-check pauses past it.
    first: the company's first request. It never waits, and a security check
    raises WorkdaySecurityCheck right away.
    """
    dc = data_centre(url)
    gate = _gate(dc)
    blocked = 0
    rate_limited = 0
    while True:
        if not first:
            _wait_for_pause(gate, dc, deadline)
        with gate.slots:
            resp = session.request(method, url, json=json, timeout=timeout)
        if is_security_check(resp):
            if first:
                raise WorkdaySecurityCheck(
                    f"Workday {dc} refused with a Cloudflare security check "
                    f"(HTTP {resp.status_code})"
                )
            blocked += 1
            until = _pause_data_centre(gate, dc, resp.status_code)
            if blocked >= SECURITY_CHECK_ATTEMPTS or (deadline is not None and until > deadline):
                raise WorkdaySecurityCheck(
                    f"Workday {dc} answered with a Cloudflare security check "
                    f"(HTTP {resp.status_code}) {blocked} time(s) for {url}"
                )
            log.debug("%s: security check (%d), sending again after the pause", url, blocked)
            continue
        if resp.status_code != 429:
            return resp
        rate_limited += 1
        if rate_limited >= RATE_LIMIT_ATTEMPTS:
            return resp
        wait = _retry_after_s(resp)
        log.debug("%s: HTTP 429 (attempt %d), waiting %.1fs", url, rate_limited, wait)
        time.sleep(wait)


class WorkdayJobPosting(TypedDict):
    title: NotRequired[str]
    postedOn: NotRequired[str]
    locationsText: NotRequired[str]
    externalPath: NotRequired[str]
    bulletFields: NotRequired[list[str]]


class WorkdayJobPostingsResponse(TypedDict):
    total: NotRequired[int]
    jobPostings: NotRequired[list[WorkdayJobPosting]]


class WorkdayJobPostingInfo(TypedDict):
    location: NotRequired[str]
    additionalLocations: NotRequired[list[str]]
    jobDescription: NotRequired[str]
    postedOn: NotRequired[str]


class WorkdayJobDetailResponse(TypedDict):
    jobPostingInfo: NotRequired[WorkdayJobPostingInfo]


def parse_posted_days(posted_on: str) -> int | None:
    """'Posted Today' → 0, 'Posted Yesterday' → 1, 'Posted 3 Days Ago' → 3,
    'Posted 30+ Days Ago' → 30. Unknown formats → None."""
    text = posted_on.lower()
    if "today" in text:
        return 0
    if "yesterday" in text:
        return 1
    match = _POSTED_RE.search(text)
    if match:
        return int(match.group(1))
    return None


class WorkdayScraper(BaseScraper):
    source = "workday"

    def fetch_jobs(self) -> list[Job]:
        company: WorkdayConfig = cast(WorkdayConfig, self.company)
        url = company["url"]
        careers_base = company.get("careers_base", "").rstrip("/")
        search_text = company.get("search_text", "")
        detail_base = url[: -len("/jobs")] if url.endswith("/jobs") else url
        slug = self.slug

        postings: list[WorkdayJobPosting] = []
        offset = 0
        total = None
        # 429 is left out of the adapter's retries: gated_request() handles it,
        # telling a security check apart from an ordinary rate limit.
        session = make_session(tuple(c for c in RETRY_STATUSES if c != 429))
        session.headers.update({"Accept": "application/json"})
        # How long this company may keep waiting out security-check pauses
        # (list and detail requests together) before it gives up for now.
        deadline = block_deadline()

        while total is None or (offset < total and len(postings) < MAX_JOBS):
            log.debug("%s: fetching offset=%d", self.name, offset)
            resp = gated_request(
                session,
                "POST",
                url,
                json={
                    "appliedFacets": {},
                    "limit": PAGE_SIZE,
                    "offset": offset,
                    "searchText": search_text,
                },
                timeout=TIMEOUT,
                deadline=deadline,
                first=total is None,
            )
            resp.raise_for_status()
            data: WorkdayJobPostingsResponse = resp.json()
            if total is None:
                # Workday only reports "total" on the first page; later pages
                # return total=0, so never overwrite it.
                total = data.get("total", 0)
                log.debug("%s: total=%d postings reported", self.name, total)
            page_postings = data.get("jobPostings", [])
            if not page_postings:
                log.debug("%s: empty page at offset=%d, stopping", self.name, offset)
                break
            postings.extend(page_postings)
            offset += PAGE_SIZE

        # Some tenants' search index carries dangling entries — confirmed on
        # Airbus's: a real, searchable-by-id requisition (bulletFields
        # present) whose OWN detail endpoint 404s with "not found:
        # Job_Posting_Anchor_ID=…", i.e. the list/search index and the
        # actual posting store have drifted apart tenant-side. There is no
        # valid detail to fetch for these — skip before wasting a doomed
        # detail GET (and the resulting misleading "Detail fetch failed"
        # warning) on a posting with nothing to show.
        postings = [p for p in postings if p.get("title", "").strip()]

        postings_by_job_id = {f"{slug}:{self._external_id(p)}": p for p in postings}
        details = self._fetch_details_concurrent(
            list(postings_by_job_id),
            ("locations", "description", "posted_on"),
            lambda job_id: self._fetch_detail(
                session,
                detail_base,
                postings_by_job_id[job_id].get("externalPath", ""),
                (postings_by_job_id[job_id].get("locationsText") or "").strip(),
                deadline,
            ),
        )

        jobs: list[Job] = []
        for job_id, posting in postings_by_job_id.items():
            title = posting.get("title", "").strip()
            posted_on = posting.get("postedOn", "").strip()
            external_path = posting.get("externalPath", "")

            locations, description, detail_posted_on = cast(
                "tuple[list[str], str, str]", details[job_id]
            )
            # Some tenants (confirmed on Parsons, 2026-08) omit postedOn
            # from the list response entirely even though it's present
            # on the job's own detail page — only fall back there when
            # the list gave us nothing, since the list value is cheaper
            # and (when present) exactly as reliable.
            if not posted_on:
                posted_on = detail_posted_on
            posted_days = parse_posted_days(posted_on)

            jobs.append(
                Job(
                    id=job_id,
                    company=self.name,
                    title=title,
                    location=locations[0] if locations else "",
                    locations=locations,
                    url=f"{careers_base}{external_path}" if careers_base else external_path,
                    posted_on=posted_on,
                    posted_days=posted_days,
                    source=self.source,
                    description=description,
                )
            )

        log.debug("%s: fetched %d jobs", self.name, len(jobs))
        return jobs

    @staticmethod
    def _external_id(posting: WorkdayJobPosting) -> str:
        bullet_fields = posting.get("bulletFields") or []
        return bullet_fields[0] if bullet_fields else posting.get("externalPath", "")

    def _fetch_detail(
        self,
        session: requests.Session,
        detail_base: str,
        external_path: str,
        locations_text: str,
        deadline: float | None = None,
    ) -> tuple[list[str], str, str]:
        """Fetch the job detail endpoint for every posting (not just
        multi-location ones) to resolve 'N Locations' placeholders and get the
        full description. Returns (locations, description, posted_on); on any
        failure, falls back to ([locations_text] or [], "", "") so a bad
        detail fetch never drops the job or crashes the run.

        posted_on here is a fallback source only — some tenants' list
        response omits postedOn entirely even though the same field is
        present on the detail page (confirmed on Parsons, 2026-08); the
        caller prefers the list value when present and only reaches for this
        one when it's empty.
        """
        fallback_locations = [locations_text] if locations_text else []
        try:
            resp = gated_request(
                session,
                "GET",
                f"{detail_base}{external_path}",
                timeout=TIMEOUT,
                deadline=deadline,
            )
            resp.raise_for_status()
            detail: WorkdayJobDetailResponse = resp.json()
            info = detail.get("jobPostingInfo", {})
            if _MULTI_LOC_RE.match(locations_text):
                locations = [info.get("location", "")] + list(info.get("additionalLocations", []))
                locations = [loc for loc in locations if loc] or fallback_locations
            else:
                locations = fallback_locations
            description = html_to_text(info.get("jobDescription", ""))
            posted_on = info.get("postedOn", "").strip()
            return locations, description, posted_on
        except WorkdaySecurityCheck:
            # Fail the company (keeping its stored postings) rather than store
            # new jobs with an empty description that the cache then keeps.
            raise
        except Exception:
            log.warning("Detail fetch failed for %s%s", detail_base, external_path)
            return fallback_locations, "", ""
