"""Base class for all job board scrapers.

To add a new board:
1. Create a new module in scraper/boards/ subclassing BaseScraper.
2. Implement fetch_jobs() returning a list of normalized Job objects.
3. Register the class in SCRAPERS in scraper/boards/__init__.py.
Companies in config.json select their scraper via the "board" field.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from types import TracebackType
from typing import Self

import requests
from requests.adapters import HTTPAdapter
from urllib3 import BaseHTTPResponse
from urllib3.connectionpool import ConnectionPool
from urllib3.util import Retry

from scraper.config_types import CompanyConfig
from scraper.models import Job

log = logging.getLogger("scraper.boards.base")

DETAIL_FETCH_WORKERS = 16

# The one User-Agent every request to a job site carries. Never imitate a
# browser: a site that refuses this has refused us.
USER_AGENT = "JobbyBot/1.0 (+https://jobby.website)"

_session_local = threading.local()


@contextmanager
def session_scope() -> Generator[None]:
    """Track every make_session() created on this thread and close them on exit.

    Board scrapers construct a fresh requests.Session (with a 16-connection
    urllib3 pool and OpenSSL contexts) per company without explicit .close()
    calls. Wrapping each company's scrape in session_scope() deterministically
    releases those sockets and TLS buffers as soon as the company finishes
    (or raises), rather than waiting for cyclic GC across a 100-company shard.
    """
    stack: list[list[requests.Session]] | None = getattr(_session_local, "stack", None)
    if stack is None:
        stack = []
        _session_local.stack = stack
    bucket: list[requests.Session] = []
    stack.append(bucket)
    try:
        yield
    finally:
        stack.pop()
        for sess in bucket:
            try:
                sess.close()
            except Exception:
                pass


def slugify(name: str) -> str:
    """Company name → stable slug for the Job.id prefix, e.g. "TD Bank" → "td-bank"."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


RETRY_STATUSES = (429, 500, 502, 503, 504)


def is_challenge_response(status: int, headers: Mapping[str, str]) -> bool:
    """True when the headers mark a bot check rather than an ordinary error."""
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    return (
        status == 429
        and "cloudflare" in headers.get("Server", "").lower()
        and "text/html" in headers.get("Content-Type", "").lower()
    )


class _RefusalAwareRetry(Retry):
    """urllib3 Retry that never sends a request again after a bot check."""

    def increment(
        self,
        method: str | None = None,
        url: str | None = None,
        response: BaseHTTPResponse | None = None,
        error: Exception | None = None,
        _pool: ConnectionPool | None = None,
        _stacktrace: TracebackType | None = None,
    ) -> Self:
        if response is not None and is_challenge_response(response.status, response.headers):
            response.drain_conn()
            raise RefusedError(f"refused with a bot check (HTTP {response.status}) for {url}")
        return super().increment(method, url, response, error, _pool, _stacktrace)


def make_session(retry_statuses: tuple[int, ...] = RETRY_STATUSES) -> requests.Session:
    """requests.Session with retry/backoff for transient failures.

    Career-page hosts (Workday tenants especially) intermittently 429 under
    concurrent load; retrying with backoff here means a single rate-limited
    request no longer takes down that company's whole scrape for the run.

    pool_maxsize matches DETAIL_FETCH_WORKERS: the default HTTPAdapter pool
    (10) is smaller than the thread pool that boards with a per-job detail
    call (workday, rippling, bamboohr, smartrecruiters) run their concurrent
    fetches through via _fetch_details_concurrent — undersized, a request
    beyond the pool's 10 connections gets its connection discarded instead of
    reused (confirmed via urllib3's own "Connection pool is full, discarding
    connection" warning on a 4000+-posting company), which doesn't break
    anything but defeats connection reuse for every fetch past the 10th.

    Every session identifies itself as USER_AGENT, and a bot check raises
    RefusedError instead of being retried.

    retry_statuses: the statuses retried here. Workday passes them without 429,
    because its 429 is usually a Cloudflare security check that retrying only
    makes worse; it handles 429 itself (see scraper/boards/workday.py).
    """
    retry = _RefusalAwareRetry(
        total=4,
        backoff_factor=1.5,  # 1.5s, 3s, 6s, 12s between attempts
        status_forcelist=list(retry_statuses),
        allowed_methods=["GET", "POST"],
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_maxsize=DETAIL_FETCH_WORKERS)
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    stack: list[list[requests.Session]] | None = getattr(_session_local, "stack", None)
    if stack:
        stack[-1].append(session)
    return session


class RefusedError(RuntimeError):
    """The board turned us away and asking again in this run is pointless.

    The company counts as failed and keeps its stored postings. No second try.
    """


class RetryLaterError(RuntimeError):
    """The board refused for now, not for good.

    The company counts as failed and keeps its stored postings, and main.py
    tries it once more at the end of the batch.
    """


# How long get_json_with_retry() waits before asking again after an answer
# that isn't JSON. Module-level so tests can set it to 0.
NON_JSON_RETRY_DELAY_S = 3.0

_CHALLENGE_MARKERS = ("just a moment", "challenge-platform", "security check", "client challenge")


def describe_response(resp: requests.Response, limit: int = 120) -> str:
    """Status, content type and the first characters of a body, for a log line
    that says what a board actually sent back when it wasn't what we expected."""
    head = resp.text[:limit].replace("\n", " ").strip()
    content_type = resp.headers.get("Content-Type", "?")
    return f"HTTP {resp.status_code}, {content_type}, {len(resp.content)} bytes, starts {head!r}"


def get_json_with_retry(
    fetch: Callable[[], requests.Response], what: str, *, attempts: int = 2
) -> object:
    """Call fetch() and decode its body as JSON, asking again (up to `attempts`
    times in all) when a 2xx answer is empty or not JSON.

    Some boards (seen on Oracle Cloud and BambooHR, December 2026) now and then
    send an empty or HTML body with a 200. make_session()'s retries only cover
    error statuses, so without this the company failed outright. HTTP errors
    still raise from fetch() through raise_for_status(), unchanged. The final
    error says what came back instead of only "Expecting value: line 1 column 1".
    """
    last: requests.Response | None = None
    for attempt in range(1, attempts + 1):
        resp = fetch()
        resp.raise_for_status()
        try:
            return resp.json()
        except ValueError:
            head = resp.text[:4000].lower()
            if resp.headers.get("cf-mitigated") or any(m in head for m in _CHALLENGE_MARKERS):
                raise RefusedError(
                    f"{what}: refused with a bot check: {describe_response(resp)}"
                ) from None
            last = resp
            log.warning(
                "%s: answer was not JSON (attempt %d/%d): %s",
                what,
                attempt,
                attempts,
                describe_response(resp),
            )
            if attempt < attempts:
                time.sleep(NON_JSON_RETRY_DELAY_S)
    assert last is not None
    raise ValueError(
        f"{what}: answer was not JSON after {attempts} attempts: {describe_response(last)}"
    )


class BaseScraper(ABC):
    source: str = "base"

    def __init__(
        self,
        company: CompanyConfig,
        settings: dict[str, object] | None = None,
        previous: dict[str, Job] | None = None,
    ):
        """company: one entry from config.json's "companies" list.

        settings: board-agnostic options from config.json. Currently unused —
            reserved for future options shared across all boards.

        previous: the prior run's full snapshot, keyed by Job.id (main.py
            already loads this before scraping starts). Boards that make a
            per-job detail HTTP call (workday, rippling, bamboohr,
            smartrecruiters) use this via _cached_detail() to skip that call
            for postings already known from last time, reusing the cached
            detail-only fields (description, etc.) instead — the list call
            and new/removed-job detection both still run every time
            regardless. Defaults to {} so a caller that doesn't pass this
            (e.g. existing tests) gets today's always-fetch behavior.
        """
        self.company = company
        self.name = company["name"]
        self.slug = slugify(self.name)
        self.settings = settings or {}
        self.previous = previous or {}

    def _cached_detail(self, job_id: str) -> Job | None:
        """The previous run's Job for this id, if any — lets a board reuse
        detail-only fields (description, etc.) instead of re-fetching them."""
        return self.previous.get(job_id)

    def _fetch_with_cache(
        self,
        job_id: str,
        fields: tuple[str, ...],
        fetch_fn: Callable[[], tuple[object, ...]],
    ) -> tuple[object, ...]:
        """Cached-or-fetch branch shared by every detail-fetch board: pull
        `fields` off the previous run's cached Job if job_id was already
        known, otherwise call fetch_fn() — which owns its own exception
        handling and fallback values, untouched by this helper."""
        cached = self._cached_detail(job_id)
        if cached is not None:
            return tuple(getattr(cached, f) for f in fields)
        return fetch_fn()

    def _fetch_details_concurrent(
        self,
        job_ids: list[str],
        fields: tuple[str, ...],
        fetch_fn: Callable[[str], tuple[object, ...]],
        *,
        max_workers: int = DETAIL_FETCH_WORKERS,
    ) -> dict[str, tuple[object, ...]]:
        """Cached-or-fetch, run concurrently, for boards with one detail HTTP
        call per listed job (workday, rippling, bamboohr, smartrecruiters).

        For each id in job_ids: reuse the previous run's cached `fields` (via
        _cached_detail) when known, otherwise call fetch_fn(job_id) — which
        owns its own exception handling and fallback values, untouched by
        this helper, same contract as _fetch_with_cache. Only the actual
        network calls (the cache misses) run in a thread pool; cache hits are
        resolved inline since they do no I/O. fetch_fn is called with only
        job_id — callers close over whatever else they need (session,
        subdomain, etc.) since each board's detail call takes different
        extra arguments.

        Returns a dict keyed by job_id so callers can look up results after
        the list-order loop that built job_ids — needed because
        as_completed() yields whenever a request finishes, not in submission
        order, and the caller still needs each result matched to its job.
        """
        results: dict[str, tuple[object, ...]] = {}
        to_fetch: list[str] = []
        for job_id in job_ids:
            cached = self._cached_detail(job_id)
            if cached is not None:
                results[job_id] = tuple(getattr(cached, f) for f in fields)
            else:
                to_fetch.append(job_id)

        if not to_fetch:
            return results

        log.debug(
            "%s: fetching %d/%d details concurrently (max_workers=%d)",
            self.name,
            len(to_fetch),
            len(job_ids),
            max_workers,
        )
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(fetch_fn, job_id): job_id for job_id in to_fetch}
            for future in as_completed(futures):
                job_id = futures[future]
                results[job_id] = future.result()
        return results

    @abstractmethod
    def fetch_jobs(self) -> list[Job]:
        """Fetch all current postings for this company, normalized to Job."""
        raise NotImplementedError
