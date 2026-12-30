"""Orchestrator: scrape companies, diff against prior state, write to --database.

This is an unfiltered job pool — every currently-listed posting from every
configured company is stored, with no keyword/title/location/age curation.
Consumer apps are expected to filter for their own use case downstream. A
job leaves the pool once a fresh scrape's listing no longer includes it
(closed/filled/expired) — --database is a full-replace write of exactly what
this run scraped, not an accumulating log.

--database is required for a full run: it's both the only state sink and
the sole source of "previous run" state for new-job detection, first_seen
carryover, and each board's detail-fetch cache (BaseScraper._cached_detail).
docs/jobs.json is no longer written — this pipeline no longer has a
GitHub Pages dashboard consumer, so that write (and the read-back that used
to matter before --database existed) was pure wasted I/O.

Usage:
    python -m scraper.main --database "sqlite:///jobs.db"  # full run
    python -m scraper.main --company "Acme" --database "sqlite:///jobs.db"
                                                      # on-demand refresh: scrape + merge
                                                      # just this company into the previous
                                                      # run's full job set (--database required)
    python -m scraper.main --company "Acme" --limit 1  # smoke test, no write, no --database
                                                      # requirement either
    python -m scraper.main --database "sqlite:///jobs.db" --verbose  # per-request/job detail
    python -m scraper.main --database "postgresql+psycopg2://user:pass@host/db"
                                                      # any SQLAlchemy URL
    python -m scraper.main --database "sqlite:///jobs.db" --concurrency 16
                                                      # scrape more companies in parallel
                                                      # (default 16; board scrapers retry
                                                      # transient failures with backoff)
    python -m scraper.main --database "sqlite:///jobs.db" --shard-size 100
                                                      # split into 100-company batches,
                                                      # each scraped/diffed/written on its
                                                      # own (bounded memory, isolated failures)
    python -m scraper.main --database "sqlite:///jobs.db" --per-company-timeout 60
                                                      # requeue any company still scraping
                                                      # after 60s instead of blocking on it
                                                      # (on by default at 900s)

Env (also loadable from a .env file in the repo root — see .env.example):
    ANTHROPIC_API_KEY    optional — used only by the separate `python -m
                          scraper.backfill_blurbs` company-blurb tool, not by
                          this scrape run. role_summary is no longer
                          generated here at all — see "AI Summaries and
                          Company Blurbs" in CLAUDE.md. ANTHROPIC_AUTH_TOKEN
                          also works for backfill_blurbs.
    OLLAMA_API_KEY        optional — fallback for backfill_blurbs when
                          Anthropic is unconfigured or its call fails (see
                          --llm-provider to pin to just one instead of
                          falling back).
    LOG_LEVEL            DEBUG/INFO/WARNING/ERROR (default INFO); same effect as --verbose
                          when set to DEBUG
"""

from __future__ import annotations

import argparse
import ctypes
import gc
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

from scraper.boards import SCRAPERS
from scraper.boards.base import BaseScraper, RefusedError, RetryLaterError, session_scope
from scraper.config_types import CompanyConfig, ConfigFile
from scraper.db import (
    RetiredJob,
    checkpoint_wal,
    forget_retired,
    load_job_counts_by_company,
    load_previous,
    load_retired,
    record_company_outcomes,
    retire_jobs,
    unreadable_companies,
    update_role_summary,
    write_jobs,
)
from scraper.models import Job
from scraper.storage import diff

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"

# One failed run says nothing about a company's postings, so they stay listed.
# After this long without one successful read, nobody can tell which are still
# open, so they are retired until the company can be read again.
CLOSE_UNREADABLE_AFTER = timedelta(days=3)
CLOSE_UNREADABLE_MIN_FAILURES = 5
DEFAULT_CONCURRENCY = 16

# How long a single company's scrape may run before it's considered a
# straggler. Not a hard kill: requests/urllib3 calls in a worker thread
# can't be forcibly interrupted from outside, so a stalled scrape_one()
# keeps occupying its worker slot regardless — this timeout only stops it
# from blocking the REST of the batch. See _scrape_companies' docstring.
# Measured on production in December 2026 (one CPU, 16 workers): 17,386
# successful scrapes, 780 over 120s, 14 over 600s, none over 900s. At the
# former 120s, 46 large companies were downloaded twice and thrown away in
# many runs although every one of them did finish. A dead host doesn't need
# this limit: each request has its own timeout and capped retries.
DEFAULT_PER_COMPANY_TIMEOUT_S = 900

# A company that stalls twice in a row is treated as failed rather than
# requeued a third time — an unbounded requeue loop against a company
# that's simply unreachable this run would otherwise tie up a worker slot
# with a fresh doomed attempt forever, one requeue after another.
MAX_REQUEUE_ATTEMPTS = 2

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("scraper")


_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}


@dataclass
class Outcomes:
    """Which companies this run could and could not read, across all batches."""

    readable: set[str] = field(default_factory=set[str])
    failed: set[str] = field(default_factory=set[str])


@dataclass
class RunDeps:
    """Injectable seam for run()'s external effects — real implementations
    by default; tests substitute stubs here instead of monkeypatching this
    module's globals."""

    config_path: Path = CONFIG_PATH
    scrapers: dict[str, type[BaseScraper]] = field(default_factory=lambda: dict(SCRAPERS))
    write_jobs: Callable[..., bool] = write_jobs
    load_previous: Callable[..., dict[str, Job]] = load_previous
    load_job_counts_by_company: Callable[[str], dict[str, int]] = load_job_counts_by_company
    update_role_summary: Callable[[str, str, str], bool] = update_role_summary
    checkpoint_wal: Callable[[str], None] = checkpoint_wal
    retire_jobs: Callable[[str, set[tuple[str, str]], set[str]], bool] = retire_jobs


def _configure_log_level(verbose: bool) -> None:
    """--verbose or LOG_LEVEL=DEBUG bumps every scraper.* logger to DEBUG."""
    level_name = "DEBUG" if verbose else os.environ.get("LOG_LEVEL", "INFO").upper()
    level = _LEVELS.get(level_name, logging.INFO)
    logging.getLogger("scraper").setLevel(level)


# Str fields a re-scrape usually returns unchanged. description dominates
# (several KB per posting); the rest are cheap to compare and ride along.
_SHARED_STR_FIELDS = ("title", "url", "location", "description")


def _share_unchanged_strings(jobs: list[Job], previous: dict[str, Job]) -> None:
    """Point each freshly scraped job's unchanged str fields at the previous
    run's identical string object, so the fresh duplicate is freed as soon
    as the board's own response goes out of scope.

    List-only boards (greenhouse, lever, ashby, ...) rebuild every
    description from scratch each run, so without this a batch holds two
    equal copies of nearly every description at once: one in `previous`,
    one in `current`. Values are equal by construction, so nothing
    downstream can tell the difference — only object identity changes.
    """
    for job in jobs:
        prev = previous.get(job.id)
        if prev is None:
            continue
        for name in _SHARED_STR_FIELDS:
            fresh = getattr(job, name)
            old = getattr(prev, name)
            if fresh is not old and fresh == old:
                setattr(job, name, old)


def _release_freed_memory() -> None:
    """Hand freed heap pages back to the OS between batches (glibc only).

    CPython's refcounting frees a batch's Job objects as soon as the batch
    returns, but glibc keeps the freed pages mapped in the process for
    reuse, so RSS stays at the batch's peak for the rest of the run (and
    the life of a long-running service). malloc_trim(0) releases them.
    Best-effort: a no-op on musl/macOS/Windows, where the symbol is absent.
    """
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def _scrape_companies(
    companies: list[CompanyConfig],
    scrape_one: Callable[[CompanyConfig], list[Job] | None],
    *,
    workers: int,
    per_company_timeout_s: float | None,
) -> tuple[set[str], set[str], list[list[Job] | None], bool]:
    """Run scrape_one for every company in a bounded thread pool, requeuing
    (not killing) any company that's still running past per_company_timeout_s.

    Python can't forcibly interrupt a worker thread blocked inside a
    requests/urllib3 call — there is no safe cross-thread cancel for a
    stalled scrape_one(). So a straggler is never killed: past the timeout,
    a FRESH attempt for that same company is submitted alongside the
    original (effectively re-queued behind whatever else is already
    pending), and the original's eventual result — whenever it finally
    returns — is discarded rather than double-counted. This costs one
    worker slot for as long as the abandoned original keeps running, but it
    means everyone else keeps moving instead of the whole batch blocking on
    one slow host. A company that stalls MAX_REQUEUE_ATTEMPTS times in a
    row is left to run to completion in the background and simply counted
    as a failure for this batch, rather than requeued forever.

    per_company_timeout_s=None disables this entirely — every future is
    waited on with no timeout, identical to the original as_completed()
    loop this replaces.

    Returns (completed_names, failed_names, results, interrupted).
    completed_names is every company name that got at least one
    non-abandoned attempt scheduled (used for the interrupted-run "carry
    forward unscraped companies" path). failed_names is the subset of
    completed_names we have NO usable data for this run — scrape_one raised,
    or every requeue attempt was abandoned past per_company_timeout_s — as
    distinct from "scraped successfully to zero postings". Callers must
    treat a failed company the same as an unfinished one (carry its
    previous jobs forward, don't scope a write to delete them): a
    per-company timeout says nothing about whether the company's postings
    are still live, only that this run couldn't confirm them in time.
    results is one list[Job]|None per company actually counted (excludes
    abandoned stragglers and any of their duplicate late-arriving results),
    interrupted mirrors the original Ctrl-C contract.
    """
    if per_company_timeout_s is None:
        # Original, unbounded behavior — no polling loop needed.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(scrape_one, c): c for c in companies}
            completed_names: set[str] = set()
            failed_names: set[str] = set()
            results: list[list[Job] | None] = []
            try:
                for future in wait(futures, return_when=ALL_COMPLETED).done:
                    name = futures[future]["name"]
                    completed_names.add(name)
                    result = future.result()
                    if result is None:
                        failed_names.add(name)
                    results.append(result)
                return completed_names, failed_names, results, False
            except KeyboardInterrupt:
                log.warning(
                    "Interrupted — %d/%d companies had already finished scraping; "
                    "saving their results instead of discarding the run",
                    len(results),
                    len(companies),
                )
                for f in futures:
                    f.cancel()
                return completed_names, failed_names, results, True

    completed_names = set()
    failed_names = set()
    results = []
    # Per-attempt abandonment flags let a timed-out worker thread discard its
    # late-arriving list[Job] instead of pinning it on an abandoned Future, and
    # let this loop drop tracking-dict references as soon as a future finishes
    # or is abandoned.
    poll_interval = min(per_company_timeout_s, 5.0)

    # Deliberately not a `with ThreadPoolExecutor(...) as pool:` block: that
    # context manager's __exit__ calls shutdown(wait=True), which blocks
    # until EVERY submitted thread finishes — including an abandoned
    # straggler still retrying a dead connection. That would silently
    # defeat the entire point of this function: the caller would still
    # block on the straggler, just at the end of this function instead of
    # inside its own attempt. shutdown(wait=False) below returns as soon as
    # every NON-abandoned future has resolved, leaving any abandoned
    # thread(s) to finish entirely on their own — bounded, not indefinite,
    # since every board passes timeout=TIMEOUT (30s) per request and
    # make_session()'s Retry caps total attempts at 4, so one board's own
    # fetch_jobs() naturally gives up within a few minutes even against a
    # fully dead host. NOTE: ThreadPoolExecutor's worker threads are NOT
    # daemon threads (confirmed: a stdlib ThreadPoolExecutor always creates
    # them non-daemon) — so an abandoned thread still delays the Python
    # process's own final exit by however long it takes to naturally time
    # out, even after every shard's scrape/write/summarize work is done.
    # That's an accepted tradeoff, not a hang: bounded by the request-level
    # timeouts above, and it no longer blocks this function's caller from
    # making progress on the REST of the batch/shard in the meantime.
    pool = ThreadPoolExecutor(max_workers=workers)
    # Keyed by future and written from INSIDE the worker thread, right as
    # scrape_one actually starts running — not by the submitting thread at
    # pool.submit() time. With `workers` workers and len(companies) tasks
    # submitted up front, a task queued behind more than ~workers others can
    # sit waiting for a free slot far longer than per_company_timeout_s
    # before its thread ever starts — confirmed live on prod: with the
    # default 16 workers and ~1300 companies all submitted at once, most
    # queued past roughly the first few hundred slots were still waiting for
    # a worker when the timeout fired, so they got flagged as "still
    # running"/requeued/abandoned purely from queue wait, never having
    # actually started. Measuring from submit time can only ever be right
    # when the pool is never backlogged; measuring from actual start time is
    # right either way, and this timeout exists to catch a stuck REQUEST,
    # not a busy pool.
    started_at: dict[Future[list[Job] | None], float] = {}
    attempt_number: dict[Future[list[Job] | None], int] = {}
    future_company: dict[Future[list[Job] | None], CompanyConfig] = {}
    abandon_flags: dict[Future[list[Job] | None], threading.Event] = {}

    def submit(company_cfg: CompanyConfig, attempt: int) -> Future[list[Job] | None]:
        f: Future[list[Job] | None] = Future()
        abandoned_flag = threading.Event()

        def work() -> None:
            if abandoned_flag.is_set() or not f.set_running_or_notify_cancel():
                return
            started_at[f] = time.monotonic()
            try:
                res = scrape_one(company_cfg)
                if abandoned_flag.is_set():
                    del res
                    f.set_result(None)
                else:
                    f.set_result(res)
            except BaseException as exc:  # pragma: no cover - scrape_one itself never raises
                f.set_exception(exc)

        pool.submit(work)
        attempt_number[f] = attempt
        future_company[f] = company_cfg
        abandon_flags[f] = abandoned_flag
        return f

    for c in companies:
        submit(c, attempt=1)

    # Only LIVE (non-abandoned) futures ever sit in `pending` — this is
    # deliberately tracked independently of abandoned worker threads, because
    # concurrent.futures.wait()'s `not_done` return value has no concept of
    # "abandoned": it reports a future as not-done for as long as its thread
    # is still actually running, so a naive `while pending:` loop built
    # directly on wait()'s own done/not_done sets would never terminate while
    # a genuinely stuck abandoned attempt keeps running — confirmed live on
    # prod: a trial hung indefinitely (all companies had long since scraped)
    # because two abandoned Workday attempts were still slowly finishing in
    # the background, and got handed straight back into `pending` by every
    # subsequent wait() call. Removing an abandoned future from `pending`
    # for good, right when it's abandoned, is what makes the loop's own
    # progress independent of how long an abandoned attempt keeps running.
    pending = set(future_company)
    try:
        while pending:
            done, still_pending = wait(pending, timeout=poll_interval, return_when=FIRST_COMPLETED)
            now = time.monotonic()

            for f in done:
                company_cfg = future_company.pop(f)
                started_at.pop(f, None)
                attempt_number.pop(f, None)
                abandon_flags.pop(f, None)
                completed_names.add(company_cfg["name"])
                result = f.result()
                if result is None:
                    failed_names.add(company_cfg["name"])
                results.append(result)

            # Every STILL-pending future that's now past the timeout gets a
            # fresh attempt submitted behind it, unless it's already used
            # up its requeue budget — in which case it's left to run in
            # the background (still occupying a worker slot) and simply
            # never contributes a result, i.e. counted as failed once
            # every other future has resolved. Either way it's removed
            # from `still_pending` here — once abandoned, a future is
            # never waited on again, regardless of how long it keeps
            # running (see the comment above `pending = set(...)`).
            for f in list(still_pending):
                start = started_at.get(f)
                # Not yet started (still queued behind other workers) is
                # never a timeout candidate — see started_at's own comment
                # above for why this must be judged from actual start time,
                # not queue/submit time.
                if start is None or now - start < per_company_timeout_s:
                    continue
                company_cfg = future_company.pop(f)
                attempt = attempt_number.pop(f)
                started_at.pop(f, None)
                abandon_flags.pop(f).set()
                still_pending.discard(f)
                if attempt >= MAX_REQUEUE_ATTEMPTS:
                    log.warning(
                        "%s: still running after %d attempt(s) over %.0fs — "
                        "giving up on this batch (left running in the "
                        "background; will not block the rest of the shard)",
                        company_cfg["name"],
                        attempt,
                        per_company_timeout_s,
                    )
                    completed_names.add(company_cfg["name"])
                    failed_names.add(company_cfg["name"])
                    results.append(None)
                    continue
                log.warning(
                    "%s: still running after %.0fs — requeuing a fresh "
                    "attempt (%d/%d) behind the rest of the batch instead "
                    "of blocking on it",
                    company_cfg["name"],
                    per_company_timeout_s,
                    attempt + 1,
                    MAX_REQUEUE_ATTEMPTS,
                )
                still_pending.add(submit(company_cfg, attempt=attempt + 1))
            pending = still_pending
        pool.shutdown(wait=False)
        return completed_names, failed_names, results, False
    except KeyboardInterrupt:
        log.warning(
            "Interrupted — %d/%d companies had already finished scraping; "
            "saving their results instead of discarding the run",
            len(results),
            len(companies),
        )
        for flag in abandon_flags.values():
            flag.set()
        pool.shutdown(wait=False, cancel_futures=True)
        return completed_names, failed_names, results, True


def _run_batch(
    companies: list[CompanyConfig],
    *,
    company: str | None,
    limit: int | None,
    database: str | None,
    concurrency: int | None,
    no_detail_cache: bool,
    deps: RunDeps,
    config: ConfigFile,
    run_started: float,
    shard_scope: set[str] | None,
    per_company_timeout_s: float | None,
    outcomes: Outcomes,
) -> int:
    """Scrape, diff, write, and summarize exactly this batch of companies.

    Factored out of run() so a full run can be split into several smaller
    batches (--shard-size) that each scrape/diff/write/summarize
    independently, instead of one pass across every configured company that
    holds the entire previous+current pool in memory for the whole run and
    writes it all in a single transaction at the very end. See
    scraper/db.py's write_jobs()/load_previous() `scope_companies`/
    `company_names` parameters, which this function's `shard_scope` drives.

    shard_scope=None means "this batch is the whole configured pool" — the
    original, unsharded behavior (run() with no --shard-size, or a
    --company on-demand refresh, both pass None here and get the exact
    prior full-replace write/load semantics). shard_scope=<names> means
    "this batch is one shard of a larger sharded run" — previous state and
    the write are both scoped to just this shard's companies, so neither
    this batch's memory footprint nor a failure in it touches any other
    shard.

    Return value matches run()'s own contract (0 success, 1 hard failure,
    130 interrupted) for exactly this batch.
    """
    settings: dict[str, object] = {}

    log.info("Scraping %d compan%s...", len(companies), "y" if len(companies) == 1 else "ies")

    # previous drives new-job detection, first_seen carryover, and each
    # board's detail-fetch cache (BaseScraper._cached_detail) — read from
    # --database (whatever write_jobs() last wrote there). --limit is a smoke
    # test that must never touch the real database in either direction (same
    # contract as write_jobs() below being skipped for --limit) — even a
    # read would create the file via metadata.create_all(), so it's skipped
    # here too.
    if database and limit is None:
        previous = deps.load_previous(database, shard_scope)
    else:
        log.debug("--limit set — skipping --database read for this smoke-test run")
        previous = {}
    log.debug("Previous state: %d known jobs", len(previous))

    # `previous` drives three separate things: the boards' detail-fetch cache
    # (BaseScraper._cached_detail), first_seen carryover, and diff()'s new-job
    # detection. --no-detail-cache withholds it from the FIRST of those only.
    #
    # The four detail-fetch boards (workday/rippling/bamboohr/smartrecruiters)
    # skip a posting's detail GET — and therefore reuse its cached description —
    # whenever its id is in `previous`. That's the right default, but it also
    # means a description captured under an older, smaller truncation cap is
    # carried forward forever: re-scraping alone never repairs it. Passing an
    # empty dict to the scrapers forces every posting's detail to be re-fetched
    # once, which is the whole point of a backfill run.
    #
    # Emptying `previous` outright instead would be a bug: every job's
    # first_seen would reset (and posted_date with it, since db.py derives it
    # from first_seen), and diff() would report the entire pool as new.
    scraper_previous: dict[str, Job] = {} if no_detail_cache else previous
    if no_detail_cache:
        log.info(
            "--no-detail-cache: re-fetching every posting's detail page "
            "(first_seen/diff still use the %d known jobs)",
            len(previous),
        )

    zero_job_companies: list[str] = []  # list.append is thread-safe
    # Names of companies a board refused only for now (RetryLaterError): tried
    # once more at the end of the batch.
    retry_later_names: set[str] = set()  # set.add is thread-safe

    def scrape_one(company_cfg: CompanyConfig) -> list[Job] | None:
        """Scrape a single company; None signals failure (logged, never fatal)."""
        board = company_cfg["board"]
        scraper_cls = deps.scrapers.get(board)
        if scraper_cls is None:
            log.error("Unknown board %r for %s — skipping", board, company_cfg["name"])
            return None
        started = time.monotonic()
        # Captured up front: previous is released (rebound to {}) before
        # the write, and an abandoned straggler can still be in here then.
        known = previous
        log.debug("%s: scraping via %s board", company_cfg["name"], board)
        try:
            with session_scope():
                jobs = scraper_cls(company_cfg, settings, previous=scraper_previous).fetch_jobs()
            if known:
                _share_unchanged_strings(jobs, known)
            elapsed = time.monotonic() - started
            log.info("%s: %d jobs (%.1fs)", company_cfg["name"], len(jobs), elapsed)
            if not jobs:
                zero_job_companies.append(company_cfg["name"])
                had = sum(1 for j in known.values() if j.company == company_cfg["name"])
                if had:
                    # A board that changed format or moved usually still
                    # answers, just with nothing in it — this is the only
                    # sign of it (see GitHub issue #16).
                    log.warning(
                        "%s: 0 jobs this run, %d stored before — the board may have "
                        "moved or changed format",
                        company_cfg["name"],
                        had,
                    )
            return jobs
        except RefusedError as exc:
            log.warning("%s: %s", company_cfg["name"], exc)
            return None
        except RetryLaterError as exc:
            retry_later_names.add(company_cfg["name"])
            log.warning(
                "%s: %s — will try once more at the end of the batch", company_cfg["name"], exc
            )
            return None
        except Exception:
            log.exception("Scrape failed for %s — continuing", company_cfg["name"])
            return None

    workers = concurrency if concurrency is not None else DEFAULT_CONCURRENCY
    scrape_started = time.monotonic()
    completed_names, failed_names, results, interrupted = _scrape_companies(
        companies, scrape_one, workers=workers, per_company_timeout_s=per_company_timeout_s
    )

    # One more try for companies that were refused only for now, once the
    # rest of the batch is done (and any short pause has passed). A company
    # that fails again counts as failed and keeps its stored jobs as usual.
    retry_names = retry_later_names & failed_names
    if retry_names and not interrupted:
        retry_companies = [c for c in companies if c["name"] in retry_names]
        log.info(
            "Retrying %d compan%s refused for now: %s",
            len(retry_companies),
            "y" if len(retry_companies) == 1 else "ies",
            ", ".join(sorted(retry_names)),
        )
        retry_later_names.clear()
        _, failed_again, retry_results, interrupted = _scrape_companies(
            retry_companies,
            scrape_one,
            workers=workers,
            per_company_timeout_s=per_company_timeout_s,
        )
        # Each retried company had one None in results; swap those for the
        # retry's own outcome.
        dropped = 0
        kept: list[list[Job] | None] = []
        for r in results:
            if r is None and dropped < len(retry_companies):
                dropped += 1
                continue
            kept.append(r)
        results = kept + retry_results
        failed_names = (failed_names - retry_names) | failed_again
        log.info(
            "Retry recovered %d of %d",
            len(retry_companies) - len(failed_again),
            len(retry_companies),
        )
    log.debug("Scrape phase took %.1fs total", time.monotonic() - scrape_started)

    outcomes.failed |= failed_names
    # Unfinished companies of an interrupted batch are in neither set.
    attempted = completed_names if interrupted else {c["name"] for c in companies}
    outcomes.readable |= attempted - failed_names

    failures = sum(1 for r in results if r is None)
    current: list[Job] = [job for r in results if r is not None for job in r]
    log.info(
        "Scraped %d jobs across %d companies (%d scrape failures)",
        len(current),
        len(results),
        failures,
    )
    del results
    # One line each, so a log search over many runs can tell whether the same
    # companies fail together (same run, same cause) or one by one.
    if failed_names:
        log.info("FAILED_COMPANIES %s", json.dumps(sorted(failed_names), ensure_ascii=False))
    if zero_job_companies:
        log.info(
            "ZERO_JOB_COMPANIES %s", json.dumps(sorted(zero_job_companies), ensure_ascii=False)
        )

    # No age filtering — every currently-listed posting is stored, every
    # run. A job leaves the pool once a fresh scrape's listing no longer
    # includes it (closed/filled/expired), not because it crossed a fixed
    # day count: --database is a full-replace write of exactly
    # `full_current` below.
    if limit is not None:
        log.info(
            "--limit %d applied: capping %d jobs down to %d",
            limit,
            len(current),
            min(limit, len(current)),
        )
        current = current[:limit]

    if not current and failures:
        log.error("All scrapers failed; keeping previous snapshot untouched")
        return 1

    # Denormalize each company's AI blurb (generated once, cached in
    # config.json by scraper/backfill_blurbs.py) onto every one of its jobs —
    # consumers only ever read --database, never config.json, so this is the
    # only way the blurb reaches them (see db.py's companies_table.blurb,
    # written once per company rather than duplicated per job there).
    blurbs = {c["name"]: c.get("blurb", "") for c in config["companies"]}
    logos = {c["name"]: c.get("logo", "") for c in config["companies"]}
    for job in current:
        job.company_blurb = blurbs.get(job.company, "")
        job.company_logo = logos.get(job.company, "")

    # Denormalize each company's optional "default_country" (config.json) —
    # a fallback parse_location() applies only when a job's location string
    # itself carries no country signal at all, never overriding a country
    # the string did resolve. Reserved for a confirmed single-country
    # employer where the ATS's own location text omits the country
    # entirely (e.g. DaVita's "00146 - Puyallup Dialysis" is always US).
    default_countries = {c["name"]: c.get("default_country", "") for c in config["companies"]}
    for job in current:
        job.default_country = default_countries.get(job.company, "")

    # Carry over first_seen and role_summary for jobs we already knew about;
    # stamp first_seen for jobs we're seeing for the first time. Every board
    # scraper builds a fresh Job() each run (first_seen="" and role_summary=""
    # by dataclass default) — without the carryover half, every already-known
    # job's previously generated summary would be silently overwritten with
    # "" on the next write, even though the summarize step correctly never
    # re-requests it (same failure mode Job.posted_date already documents and
    # guards against). Without the stamping half, first_seen would stay ""
    # forever: db.py's _posted_date() requires a truthy first_seen to derive
    # posted_date from a board's posted_days, so an unstamped new job is
    # written with posted_date=NULL and — since load_previous() round-trips
    # both fields unchanged — never self-heals on a later run either.
    now = datetime.now(UTC).isoformat(timespec="seconds")
    for job in current:
        if job.id in previous:
            job.first_seen = previous[job.id].first_seen
            job.role_summary = previous[job.id].role_summary
        else:
            job.first_seen = now
    # A posting back from retirement (its company can be read again, or was
    # re-enabled) is not new: it keeps the dates it had.
    returning: dict[str, RetiredJob] = {}
    if database and limit is None:
        returning = load_retired(database, (j.id for j in current if j.id not in previous))
    for job in current:
        if old := returning.get(job.id):
            job.first_seen = old.first_seen
            job.posted_date = old.posted_date or job.posted_date
            job.role_summary = old.role_summary

    # When scoped to one company (on-demand refresh), the full snapshot to
    # diff/save is: everyone else's jobs from the previous snapshot, unchanged,
    # plus this company's freshly scraped jobs. An interrupted full run uses
    # the same shape, just scoped to whichever companies didn't finish
    # in time — carrying their previous jobs forward rather than dropping
    # them, so Ctrl-C partway through a run degrades to "save what's done,
    # leave the rest as it was" instead of losing the whole run's progress
    # (or, if we instead wrote only `current`, silently deleting every
    # not-yet-scraped company from the pool on the next write).
    #
    # failed_names gets the same carry-forward treatment as an interrupted
    # run's unfinished companies, not just interrupted's own
    # `not in completed_names` case: a company whose every attempt
    # timed out/raised this run is not "confirmed to have zero postings",
    # it's "we have no idea" — carrying its previous jobs forward (and
    # excluding it from the write's scope_companies below) means a
    # transient stall never wipes/delists real, still-live postings just
    # because this one run couldn't confirm them in time.
    if company is not None:
        full_current = [j for j in previous.values() if j.company != company] + current
    elif interrupted:
        full_current = [j for j in previous.values() if j.company not in completed_names] + current
    elif failed_names:
        full_current = [j for j in previous.values() if j.company in failed_names] + current
    else:
        full_current = current

    new_jobs = diff(previous, full_current)
    new_ids = {j.id for j in new_jobs} - returning.keys()
    log.info("%d new jobs, %d returning", len(new_ids), len(returning))
    for j in new_jobs:
        log.debug("New job: %s — %s @ %s", j.id, j.title, j.company)
    del new_jobs

    # Nothing below reads `previous` again: carried-forward jobs are already
    # in full_current, and everything else from it was copied onto `current`
    # above. Dropping it here frees every closed posting's description, plus
    # the Job objects superseded by this run's scrape, before the write
    # builds its own row buffers — the write is the batch's memory peak.
    previous = {}
    scraper_previous = {}

    if limit is not None:
        # --limit truncates the scraped list arbitrarily — writing that as
        # the full snapshot would discard jobs it never even considered, and
        # this is a smoke test, not a real run. Skip the write.
        log.info("--limit set — skipping database write (%d jobs)", len(full_current))
        return 0

    # --database is the only sink now (docs/jobs.json is gone), so a failed
    # write here means this run's results are lost — write_jobs() reports
    # success/failure explicitly rather than swallowing it, and this run
    # must fail loudly (non-zero exit) when it does, or a caller like
    # main.py's --jobscraper-pipeline sees exit 0 and proceeds to
    # ingest/parse against unchanged data (confirmed happening in practice
    # 2026-08-14 before this check existed).
    #
    # Retried here (not inside write_jobs() itself, to keep its own
    # transaction/atomicity semantics unchanged): a purely transient
    # SQLITE_BUSY shouldn't discard an entire run's results — see GitHub
    # issue #38. Post-Phase-B DB split, this scraper writes to its own
    # scraper.db rather than the shared app.db Node/daemon writes (see
    # jobs/scraper_runner.py's run_jobscraper_scrape() docstring in the
    # parent job_pipeline repo), so the contention this now guards against is
    # no longer Node-vs-scraper — it's multiple concurrently-scheduled
    # sweep/scoring jobs in that parent repo's jobs/scheduler.py hitting this
    # same file while a shard write is in flight, compounded by slow
    # SQLite writes under memory/swap pressure on a constrained prod box
    # (writes observed taking 40-95s instead of a fraction of a second —
    # confirmed via prod diagnostics 2026-09-24). 5 attempts with
    # exponential backoff (5s/10s/20s/30s/30s, matching make_session()'s own
    # HTTP-retry idiom below) gives contention meaningfully more room to
    # clear than the previous 3 attempts at 2s/4s, which was negligible next
    # to a single attempt's own ~60s SQLite busy_timeout (get_engine()'s
    # connect_args).
    # Failed companies are excluded from the write's own scope too, not just
    # carried forward into full_current above: write_jobs(scope_companies=...)
    # deletes-then-reinserts exactly that scope's jobs/job_locations rows, so
    # a failed company left in scope would have its previous rows deleted and
    # immediately reinserted unchanged — harmless when `previous` has them,
    # but pointless churn, and actively wrong if `previous` was ever empty
    # for that company (e.g. its very first successful scrape hasn't landed
    # yet), which would otherwise delete rows this run never confirmed
    # anything about.
    #
    # Their carried-forward jobs must stay out of the rows too, not only out of
    # the scope: nothing deletes them, so inserting them again broke the primary
    # key and lost the whole shard. In December 2026 that was about 7 shards in 8,
    # since almost every shard has a company that can't be reached.
    write_scope = shard_scope - failed_names if shard_scope is not None else None
    if write_scope is not None and failed_names:
        full_current = [j for j in full_current if j.company not in failed_names]
    assert database is not None  # guaranteed by the --database-required check above
    write_succeeded = False
    write_attempts = 5
    for attempt in range(1, write_attempts + 1):
        write_succeeded = deps.write_jobs(
            database, full_current, new_ids, scope_companies=write_scope
        )
        if write_succeeded:
            break
        if attempt < write_attempts:
            backoff = min(30, 5 * 2 ** (attempt - 1))
            log.warning(
                "Database write attempt %d/%d failed — retrying in %ds",
                attempt,
                write_attempts,
                backoff,
            )
            time.sleep(backoff)
    if not write_succeeded:
        log.error("Database write failed — run's results were NOT persisted")
        return 1
    if returning:
        forget_retired(database, returning)

    # Passive WAL checkpoint after the write's own transactions have closed —
    # backstop against the WAL growing unbounded (see checkpoint_wal()'s
    # docstring). Best-effort: failure here doesn't fail the run, since the
    # write itself already succeeded.
    deps.checkpoint_wal(database)

    # AI role summaries are no longer generated here. Live per-job
    # summarize_role() calls during scrape were the direct cause of hitting
    # provider usage limits quickly (called for every single newly-diffed
    # job, sequentially, with no batching/caching) and, on a degraded/failing
    # provider, of materially extending scrape runtime (confirmed in
    # practice on prod: hundreds of sequential blocking HTTP round-trips,
    # each retried across two providers, on a run where both providers were
    # failing). role_summary is now populated entirely by backlog batch
    # inference against the parent job_pipeline's own fine-tuned model (see
    # job_pipeline/scripts/run_kaggle_role_summary_inference.py) — jobs land
    # here with an empty role_summary and get filled in later out-of-band.
    # update_role_summary (scraper/db.py) and the carry-forward-for-known-
    # jobs behavior below are unchanged — role_summary set any other way
    # (this backlog path, or a manual patch) still isn't lost on a
    # subsequent scrape.

    if interrupted:
        log.warning(
            "Run interrupted after %.1fs — saved %d/%d companies scraped before "
            "Ctrl-C, remaining companies carried forward unchanged from the "
            "previous snapshot",
            time.monotonic() - run_started,
            len(completed_names),
            len(companies),
        )
        # 130 = 128+SIGINT, the conventional shell exit code for
        # Ctrl-C — distinguishes "interrupted, partial save" from both a
        # clean run (0) and a hard failure (1) for any caller checking the
        # exit code (e.g. main.py's --jobscraper-pipeline).
        return 130

    return 0


# Per-shard job-count target for _shard()'s job-count-aware bucketing —
# see that function's docstring for why a fixed *company* count doesn't
# bound a shard's memory footprint the way a fixed *job* count does.
# Derived from a real measurement, not a guess: `previous` + `current`
# together cost ~8,300 bytes per job at peak (tracemalloc, measured against
# real prod description-length data, after freeing cursor/row
# intermediates — see the OOM investigation this was built for). Against a
# 1GiB cgroup shared with a ~25MB daemon and ~150MB of interpreter/
# SQLAlchemy/requests/ThreadPoolExecutor overhead, with a safety margin for
# GC/allocator slop, that leaves headroom for roughly 25k-31k jobs held
# simultaneously.
#
# 25000 (the value this figure first shipped with) turned out to have too
# thin a margin in practice: confirmed on prod 2026-09-22, a shard bucketed
# to 25000 using the PREVIOUS run's per-company counts actually scraped
# 25614 jobs this run (normal day-to-day count drift — the bucketing
# decision is necessarily made on stale data, since a company's current-run
# count isn't known until after it's scraped) — MemoryPeak touched
# ~1,076MB, just over the 1,073,741,824-byte MemoryMax, though no kill
# happened that time. 20000 leaves room for that drift instead of assuming
# every run's counts match the last one exactly.
DEFAULT_SHARD_JOB_TARGET = 20_000


def _shard(
    companies: list[CompanyConfig],
    shard_size: int | None,
    job_counts_by_company: dict[str, int] | None = None,
    job_target: int = DEFAULT_SHARD_JOB_TARGET,
) -> list[list[CompanyConfig]]:
    """Split `companies` into batches, in their existing config.json order.

    shard_size=None (or >= len(companies)) returns a single shard containing
    everything — the original, unsharded behavior.

    When job_counts_by_company is available (the normal case — see
    load_job_counts_by_company(), called once up front in run()), batches
    are built by greedily accumulating companies until the next company
    would push the running total past job_target, then starting a new
    batch — bounding each shard's *job* count, not just its company count.
    Company job counts are wildly skewed (one company can carry tens of
    thousands of postings against a median in the low tens; see
    DEFAULT_SHARD_JOB_TARGET's docstring), so a fixed number of companies
    per shard doesn't reliably bound memory: a shard that happens to land
    on a cluster of large employers can spike just as high as an unsharded
    run. A company always gets its own shard even alone if its own count
    already exceeds job_target — splitting a single company's scrape isn't
    supported, and an outlier that large is rare enough not to warrant it.

    shard_size still applies as an upper cap on company count per shard
    (matters if job_counts_by_company is stale or a company's count
    happens to undershoot its next scrape's actual volume) — a batch never
    grows past shard_size companies even if it hasn't hit job_target yet.

    Falls back to the original fixed-company-count behavior when
    job_counts_by_company is None or empty (e.g. load_job_counts_by_company
    failed, or this is the very first run against an empty database — no
    prior counts exist to bucket by yet).
    """
    if not shard_size:
        return [companies]
    if not job_counts_by_company:
        # No job counts to bucket by — company count is all we have. Only
        # here (not in the job-count-aware path below) is shard_size >=
        # len(companies) equivalent to "no sharding": with real counts, a
        # single oversized company can still force its own shard even when
        # shard_size alone would have fit everyone in one batch.
        if shard_size >= len(companies):
            return [companies]
        return [companies[i : i + shard_size] for i in range(0, len(companies), shard_size)]

    shards: list[list[CompanyConfig]] = []
    current_shard: list[CompanyConfig] = []
    current_jobs = 0
    for company_cfg in companies:
        company_jobs = job_counts_by_company.get(company_cfg["name"], 0)
        would_exceed_jobs = current_shard and current_jobs + company_jobs > job_target
        would_exceed_size = len(current_shard) >= shard_size
        if current_shard and (would_exceed_jobs or would_exceed_size):
            shards.append(current_shard)
            current_shard = []
            current_jobs = 0
        current_shard.append(company_cfg)
        current_jobs += company_jobs
    if current_shard:
        shards.append(current_shard)
    return shards


def _retirement_targets(
    companies: list[CompanyConfig],
    scrapers: dict[str, type[BaseScraper]],
    unreadable: set[str],
) -> tuple[set[tuple[str, str]], set[str]]:
    """What retire_jobs() should move: (source, company) of every disabled or
    long-unreadable entry, plus whole sources with no other entry left. The second
    covers boards that store postings under the real employer (gc_jobs), whose
    names are never in config.json."""
    pairs: set[tuple[str, str]] = set()
    off: set[str] = set()
    on: set[str] = set()
    for c in companies:
        scraper_cls = scrapers.get(c["board"])
        # A config alias ("emploi_quebec") can differ from the stored source.
        source = scraper_cls.source if scraper_cls else c["board"]
        if c.get("disabled", "") or c["name"] in unreadable:
            off.add(source)
            pairs |= {(source, c["name"]), (c["board"], c["name"])}
        else:
            on.add(source)
    return pairs, off - on


def run(
    url: str | None = None,
    company: str | None = None,
    limit: int | None = None,
    verbose: bool = False,
    database: str | None = None,
    concurrency: int | None = None,
    no_detail_cache: bool = False,
    llm_provider: str | None = None,
    shard_size: int | None = None,
    shard_job_target: int = DEFAULT_SHARD_JOB_TARGET,
    per_company_timeout_s: float | None = DEFAULT_PER_COMPANY_TIMEOUT_S,
    deps: RunDeps | None = None,
) -> int:
    """Load config, resolve which companies to scrape, and run them as one
    or more independent batches (see _run_batch).

    shard_size splits a full run (no --company) into consecutive batches of
    at most that many companies, each scraped/diffed/written/summarized on
    its own — see _run_batch's docstring for why: bounding peak memory to
    one shard's previous+current job set instead of the whole pool's, and
    containing a batch's failure/timeout to just that batch instead of
    losing an entire run's results. Default (None): a single shard holding
    every company, which is exactly the original unsharded behavior — every
    existing caller (including --company, which always gets its own single
    unscoped batch regardless of shard_size) is unaffected unless it opts
    in.

    shard_job_target (default DEFAULT_SHARD_JOB_TARGET) is _shard()'s real
    memory-bounding knob once shard_size opts into sharding at all — see
    _shard()'s own docstring for why job count, not company count, is what
    actually needs bounding. shard_size still applies as an upper cap on
    company count per shard even when job counts are known.

    per_company_timeout_s bounds how long any one company's scrape may run
    before a fresh attempt is requeued behind it — see _scrape_companies'
    docstring for the full mechanics (a stalled attempt is never killed,
    just abandoned and superseded). Defaults ON (DEFAULT_PER_COMPANY_TIMEOUT_S)
    since a single hanging company blocking an entire batch/shard is exactly
    the failure mode this whole run() restructuring exists to contain; pass
    None to fall back to the original unbounded per-company wait.

    Returns the highest-severity exit code across all shards: 1 (hard
    failure) beats 130 (interrupted) beats 0 (success) — a caller checking
    the exit code must see a failure/interruption in ANY shard, not just
    the last one. An interrupt during one shard's scrape does not abort
    remaining shards; consistent with a single-shard run's own
    "interrupted" contract of saving what finished and returning 130 rather
    than raising, this loop keeps going so unaffected shards still get their
    normal scrape instead of being skipped because of the interrupt.
    """
    deps = deps or RunDeps()
    _configure_log_level(verbose)
    if llm_provider:
        # scraper/summarize.py reads this to pin to one provider instead of
        # its default try-Anthropic-then-Ollama fallback.
        os.environ["LLM_PROVIDER"] = llm_provider
    run_started = time.monotonic()
    log.debug("Config path: %s", deps.config_path)

    if url:
        from scraper.link_parser import job_to_dict, parse_job_url

        try:
            job = parse_job_url(url, config_path=deps.config_path)
            print(json.dumps(job_to_dict(job), indent=2, ensure_ascii=False))
            if database:
                log.info("Persisting job %s to %s...", job.id, database)
                write_jobs(database, [job], {job.id}, scope_companies={job.company})
                log.info("Successfully persisted job %s", job.id)
            return 0
        except Exception as exc:
            log.error("Failed to parse job URL: %s", exc)
            return 1

    config: ConfigFile = json.loads(deps.config_path.read_text(encoding="utf-8"))
    log.debug("Loaded config: %d companies", len(config["companies"]))

    # --database is the only sink now (docs/jobs.json is no longer written),
    # so without it a real run would do all the scrape work and then persist
    # nothing — a silent no-op. --limit is exempt: it's a smoke test that
    # never touches the database in either direction by design.
    if limit is None and not database:
        log.error(
            "--database is required (it's the only place this run's results "
            "are written — see scraper/db.py). Pass --limit instead for a "
            "smoke test that doesn't need it."
        )
        return 1

    # A company with "disabled": "<reason>" in config.json is skipped by full
    # runs — its board is gone or refuses us, so each run only spent time and
    # retries on it. The entry stays so it can be re-pointed later; --company
    # still scrapes it on request, to check whether it works again.
    disabled = {c["name"]: r for c in config["companies"] if (r := c.get("disabled", ""))}
    all_companies = [c for c in config["companies"] if c["name"] not in disabled]
    job_counts_by_company: dict[str, int] = {}
    # Postings of disabled companies leave the live table before any write,
    # which would otherwise delete them (whole-pool write) or leave them looking
    # open forever (sharded write). A company merely deleted from config.json is
    # not covered: mark it disabled first.
    if company is None and limit is None and database:
        unreadable = unreadable_companies(
            database, CLOSE_UNREADABLE_AFTER, CLOSE_UNREADABLE_MIN_FAILURES
        ) - set(disabled)
        if unreadable:
            log.info("UNREADABLE_COMPANIES %s", json.dumps(sorted(unreadable), ensure_ascii=False))
        retiring, sources = _retirement_targets(config["companies"], deps.scrapers, unreadable)
        if not deps.retire_jobs(database, retiring, sources):
            log.error("Not scraping: a write now could delete postings that were not retired")
            return 1
    if company is not None:
        selected = [c for c in config["companies"] if c["name"] == company]
        if not selected:
            log.error("No configured company named %r", company)
            return 1
        if company in disabled:
            log.warning(
                "%s is disabled in config.json (%s) — scraping it anyway",
                company,
                disabled[company],
            )
        # --company is always its own single unscoped batch — sharding only
        # applies to a full run across every configured company.
        shards = [selected]
        shard_scopes: list[set[str] | None] = [None]
    else:
        # Job counts drive shard boundaries, not raw company count — see
        # _shard()'s docstring. Only worth the query when sharding is
        # actually requested at all (shard_size set); database is
        # guaranteed set here since limit is None whenever shard_size would
        # matter (the --database-required check above). Deliberately NOT
        # gated on shard_size < len(all_companies) — with real job counts,
        # a single oversized company can still force its own shard even
        # when shard_size alone would otherwise fit everyone in one batch.
        if disabled:
            log.info(
                "Skipping %d disabled compan%s", len(disabled), "y" if len(disabled) == 1 else "ies"
            )
        job_counts_by_company = (
            deps.load_job_counts_by_company(database) if shard_size and database else {}
        )
        shards = _shard(all_companies, shard_size, job_counts_by_company, shard_job_target)
        if len(shards) > 1:
            log.info(
                "--shard-size %d: splitting %d companies into %d batches (job-count-aware: %s)",
                shard_size,
                len(all_companies),
                len(shards),
                bool(job_counts_by_company),
            )
        # A single shard covering the whole pool keeps the original
        # unscoped full-replace write/load (shard_scope=None) — only a
        # genuinely multi-shard run scopes each batch's write/load to its
        # own companies.
        shard_scopes = (
            [None] if len(shards) == 1 else [{c["name"] for c in batch} for batch in shards]
        )

    exit_code = 0
    shards_succeeded = 0
    outcomes = Outcomes()
    for batch, scope in zip(shards, shard_scopes):
        batch_code = _run_batch(
            batch,
            company=company,
            limit=limit,
            database=database,
            concurrency=concurrency,
            no_detail_cache=no_detail_cache,
            deps=deps,
            config=config,
            run_started=run_started,
            shard_scope=scope,
            per_company_timeout_s=per_company_timeout_s,
            outcomes=outcomes,
        )
        _release_freed_memory()
        if batch_code == 0:
            shards_succeeded += 1
        # Worst-severity-wins: 1 > 130 > 0, so one shard's hard failure is
        # never masked by a later shard's clean 0, and an interruption is
        # never masked by a later shard finishing normally.
        if batch_code == 1:
            exit_code = 1
        elif batch_code == 130 and exit_code == 0:
            exit_code = 130

    # Nothing readable at all means our own connection was down, which says
    # nothing about the companies.
    if company is None and limit is None and database and outcomes.readable:
        record_company_outcomes(
            database, outcomes.readable, outcomes.failed, {c["name"] for c in all_companies}
        )

    # A caller invoking this as a subprocess (job_pipeline's
    # jobs/scraper_runner.py::run_jobscraper_scrape) only ever sees this
    # process's exit code, which is necessarily a single worst-severity-wins
    # int — it can't itself distinguish "every shard failed" from "one shard
    # out of many failed, the rest wrote real fresh data." This log line is
    # the additive channel that lets a caller parsing captured
    # stdout/stderr make that distinction (see run_jobscraper_pipeline() in
    # job_pipeline's jobs/jobscraper_pool.py, which used to abort ingest/
    # parse on ANY scrape error — discarding a run where most shards
    # actually succeeded). Emitted unconditionally, not just on failure, so
    # the happy path carries the same visibility. Plain log.info + a fixed
    # "SHARD_SUMMARY " prefix and JSON body — parseable by a simple
    # string-split, no new dependency, no wire-format commitment beyond
    # "this substring, followed by JSON."
    log.info(
        "SHARD_SUMMARY %s",
        json.dumps(
            {
                "total": len(shards),
                "succeeded": shards_succeeded,
                "failed": len(shards) - shards_succeeded,
            }
        ),
    )
    log.info("Run finished in %.1fs", time.monotonic() - run_started)
    return exit_code


def main() -> None:
    load_dotenv()  # local .env is optional; GitHub Actions injects real secrets instead
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--url",
        help="parse a single job posting by direct link (supports Workday, Greenhouse, "
        "Ashby, Lever, SmartRecruiters, Rippling, BambooHR, Workable, Breezy, "
        "Recruitee, and generic Schema.org JobPosting). Outputs parsed job to stdout; "
        "persists to --database if provided.",
    )
    parser.add_argument(
        "--company",
        help="only scrape this one company (must match a 'name' in config.json) and "
        "merge its fresh jobs into the previous run's full job set — an "
        "on-demand refresh of just that company. Requires --database (that's "
        "both the merge source — everyone else's prior jobs — and the only "
        "place this run's results get written). Combine with --limit for a "
        "smoke test that skips the --database requirement, the read, and "
        "the write.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="cap the scraped job list to the first N jobs before diff/summarize; "
        "implies skipping the database write (smoke test)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="DEBUG-level logging: per-request/per-job detail, stage timing. "
        "Same effect as LOG_LEVEL=DEBUG",
    )
    parser.add_argument(
        "--database",
        help="where this run's results are written, as a SQLAlchemy connection "
        "URL, e.g. 'postgresql+psycopg2://user:pass@host/db' or "
        "'sqlite:///jobs.db'. Required unless --limit is set (a smoke test "
        "that never touches the database). Also the source of 'previous run' "
        "state for new-job detection, first_seen carryover, and the "
        "detail-fetch cache. Requires the target dialect's driver package "
        "installed (SQLite needs none). Best-effort — a failed write is "
        "logged, never fatal to the run, but since this is now the only "
        "sink, a failed write does mean this run's results are lost.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        help=f"number of companies to scrape in parallel (default {DEFAULT_CONCURRENCY}). "
        "Each board scraper retries transient failures (429/5xx/connection "
        "errors) with backoff, so raising this is safe even under rate "
        "limiting — most companies hit distinct hosts, so it mainly increases "
        "cross-host throughput rather than the request rate against any one host.",
    )
    parser.add_argument(
        "--no-detail-cache",
        action="store_true",
        help="force every posting's detail page to be re-fetched instead of "
        "reusing the previous run's cached description. One-time backfill "
        "tool: descriptions scraped under an older truncation cap are "
        "otherwise carried forward forever, since the detail-fetch boards "
        "(workday/rippling/bamboohr/smartrecruiters) skip the detail GET for "
        "any job they've already seen. Slow — roughly one extra HTTP request "
        "per known job on those boards — so this is not for routine runs. "
        "first_seen, posted_date, and new-job detection are unaffected.",
    )
    parser.add_argument(
        "--llm-provider",
        choices=["anthropic", "ollama"],
        default=None,
        help="pin scraper/backfill_blurbs.py's AI company blurbs to just this "
        "one provider — the other is never attempted, so a failure returns "
        "'' instead of silently falling back. Has no effect on this scrape "
        "run itself (role_summary is no longer generated here). Default: "
        "try Anthropic first, fall back to Ollama if it's unconfigured or fails.",
    )
    parser.add_argument(
        "--shard-size",
        type=int,
        help="split a full run (ignored when --company is set) into batches, "
        "each scraped/diffed/written/summarized independently instead of one "
        "pass across every configured company. Bounds peak memory to one "
        "shard's previous+current job set instead of the whole pool's, and "
        "contains a batch's failure/timeout to just that batch instead of "
        "losing an entire run's results — see scraper/db.py's write_jobs()/"
        "load_previous() scope_companies/company_names parameters. Batches "
        "are built by job count (see --shard-job-target), not just company "
        "count — this value is an upper cap on companies per shard, since "
        "company job counts are too skewed for a fixed company count alone "
        "to bound memory (see _shard()'s docstring). Default (unset): a "
        "single shard covering every company, i.e. the original unsharded "
        "behavior.",
    )
    parser.add_argument(
        "--shard-job-target",
        type=int,
        default=DEFAULT_SHARD_JOB_TARGET,
        help="with --shard-size set, the job-count target each shard is "
        f"greedily filled to before starting a new one (default "
        f"{DEFAULT_SHARD_JOB_TARGET}) — see _shard()'s docstring for how "
        "this figure was derived. Has no effect without --shard-size, or "
        "on the very first run against an empty database (no prior job "
        "counts exist yet to bucket by).",
    )
    parser.add_argument(
        "--per-company-timeout",
        type=float,
        default=DEFAULT_PER_COMPANY_TIMEOUT_S,
        help="seconds a single company's scrape may run before a fresh attempt "
        "is requeued behind it instead of letting it block the rest of the "
        f"batch (default {DEFAULT_PER_COMPANY_TIMEOUT_S:.0f}s). The original, "
        "stalled attempt is never killed (Python can't safely interrupt a "
        "worker thread mid-request) — it's abandoned and its eventual result "
        "discarded, costing one worker slot until it finishes on its own. A "
        f"company that stalls past this timeout {MAX_REQUEUE_ATTEMPTS} times "
        "in a row is left running in the background and counted as failed "
        "for this batch rather than requeued forever. Pass 0 or a negative "
        "number to disable and wait on every company unboundedly instead "
        "(the original behavior).",
    )
    args = parser.parse_args()
    exit_code = run(
        url=args.url,
        company=args.company,
        limit=args.limit,
        verbose=args.verbose,
        database=args.database,
        concurrency=args.concurrency,
        no_detail_cache=args.no_detail_cache,
        llm_provider=args.llm_provider,
        shard_size=args.shard_size,
        shard_job_target=args.shard_job_target,
        per_company_timeout_s=(args.per_company_timeout if args.per_company_timeout > 0 else None),
    )
    # os._exit() instead of sys.exit(): a requeued/abandoned company (see
    # _scrape_companies) can leave a non-daemon worker thread still
    # retrying a dead connection — stdlib ThreadPoolExecutor threads are
    # never daemon threads, so a plain interpreter shutdown (which sys.exit
    # triggers) blocks joining that thread, delaying this process's actual
    # exit by however long that abandoned request takes to naturally time
    # out (bounded by each board's own request timeout/retry count — a few
    # minutes at worst, not indefinite, but still pure waste once every
    # shard's real work — scrape, diff, write, summarize — is already done
    # and this process has nothing left to do). Confirmed live: a run with
    # one genuinely unreachable company took 2.5+ minutes just to exit after
    # its last useful log line, purely waiting on that thread. Safe here
    # specifically because this is the __main__ CLI entrypoint, not the
    # importable run() function — jobs/scraper_runner.py (the real caller
    # on prod) always launches this as its own `python -m scraper.main`
    # subprocess, so skipping normal interpreter teardown here can't affect
    # any other Python state; run() itself is untouched and still returns
    # normally for tests/embedders that don't want a hard process exit.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(exit_code)


if __name__ == "__main__":
    main()
