"""Paradox.ai career site scraper (sitemap + Schema.org JobPosting JSON-LD).

Paradox.ai-hosted career portals (e.g. Shoppers Drug Mart, Pharmaprix,
Loblaw Companies) disallow/block their internal ``/api/get-jobs`` endpoint for
automated clients, while explicitly advertising a public ``sitemap.xml`` in
``robots.txt`` where every server-rendered ``.../job/<req_id>`` page contains
a complete Schema.org ``JobPosting`` JSON-LD block.

To stay polite and fast across large retail sites (2,500-3,500+ postings),
any posting whose URL is already present in ``self.previous`` is reused
without re-fetching its HTML page, and each run fetches at most
``DEFAULT_MAX_NEW_JOBS`` (configurable via ``max_jobs``) newly discovered
postings using a bounded thread pool.

Config entries:
    {
        "name": "Shoppers Drug Mart",
        "board": "paradox",
        "sitemap_url": "https://careers.shoppersdrugmart.ca/sitemap.xml",
        "default_country": "CA"
    }
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from html import unescape
from typing import cast

import requests

from scraper.boards.base import BaseScraper, make_session
from scraper.boards.greenhouse import posted_days_from_iso, relative_day_text
from scraper.boards.quebec_emploi import extract_job_posting_ld
from scraper.config_types import ParadoxConfig
from scraper.models import Job
from scraper.text import html_to_text

DEFAULT_MAX_NEW_JOBS = 100
TIMEOUT = 30
MAX_CONSECUTIVE_ERRORS = 3

_SITEMAP_NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
_JOB_ID_RE = re.compile(r"/job/([^/?#]+)", re.IGNORECASE)

log = logging.getLogger("scraper.paradox")


def parse_sitemap_index(xml_bytes: bytes) -> list[str]:
    """Return child job-sitemap URLs from a ``<sitemapindex>`` document."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise ValueError(f"failed to parse Paradox sitemap index XML: {e}") from e

    tag = root.tag.rsplit("}", 1)[-1]
    if tag != "sitemapindex":
        return []

    locs: list[str] = []
    for sm_el in root.findall("s:sitemap", _SITEMAP_NS):
        loc = (sm_el.findtext("s:loc", "", _SITEMAP_NS) or "").strip()
        if loc and "content" not in loc.lower():
            locs.append(loc)

    if not locs:
        for sm_el in root.findall("sitemap"):
            loc = (sm_el.findtext("loc") or "").strip()
            if loc and "content" not in loc.lower():
                locs.append(loc)

    return locs


def parse_sitemap_jobs(xml_bytes: bytes) -> list[tuple[str, str]]:
    """Return ``(url, lastmod)`` pairs for ``/job/<id>`` URLs, newest first."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise ValueError(f"failed to parse Paradox sitemap XML: {e}") from e

    entries: list[tuple[str, str]] = []
    for url_el in root.findall("s:url", _SITEMAP_NS):
        loc = (url_el.findtext("s:loc", "", _SITEMAP_NS) or "").strip()
        if not loc or not _JOB_ID_RE.search(loc):
            continue
        lastmod = (url_el.findtext("s:lastmod", "", _SITEMAP_NS) or "").strip()
        entries.append((loc, lastmod))

    if not entries:
        for url_el in root.findall("url"):
            loc = (url_el.findtext("loc") or "").strip()
            if not loc or not _JOB_ID_RE.search(loc):
                continue
            lastmod = (url_el.findtext("lastmod") or "").strip()
            entries.append((loc, lastmod))

    entries.sort(key=lambda item: item[1], reverse=True)
    return entries


def _parse_job_id(ld: dict[str, object], url: str) -> str:
    ident = ld.get("identifier")
    if isinstance(ident, dict):
        val = cast(dict[str, object], ident).get("value")
        if isinstance(val, str) and val.strip():
            return val.strip()
    match = _JOB_ID_RE.search(url)
    if match:
        return match.group(1)
    return url.rstrip("/").rsplit("/", 1)[-1]


def _format_address(addr_obj: object) -> str:
    if not isinstance(addr_obj, dict):
        return ""
    addr = cast(dict[str, object], addr_obj)
    parts: list[str] = []
    for key in ("addressLocality", "addressRegion", "addressCountry"):
        val = addr.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    return ", ".join(parts)


def _parse_locations(ld: dict[str, object]) -> list[str]:
    loc_val = ld.get("jobLocation")
    items: list[object] = []
    if isinstance(loc_val, list):
        items = cast(list[object], loc_val)
    elif isinstance(loc_val, dict):
        items = [loc_val]

    locations: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        formatted = _format_address(cast(dict[str, object], item).get("address"))
        if formatted and formatted not in locations:
            locations.append(formatted)
    return locations


def parse_job_posting_ld(
    ld: dict[str, object],
    *,
    fallback_url: str,
    slug: str,
    default_company: str,
    source: str = "paradox",
) -> Job | None:
    """Convert a Schema.org JobPosting JSON-LD dict into a ``Job``."""
    title_raw = ld.get("title")
    title = title_raw.strip() if isinstance(title_raw, str) else ""
    if not title:
        return None

    url_raw = ld.get("url")
    url = url_raw.strip() if isinstance(url_raw, str) and url_raw.strip() else fallback_url
    req_id = _parse_job_id(ld, url)

    company = default_company
    org = ld.get("hiringOrganization")
    if isinstance(org, dict):
        org_name = cast(dict[str, object], org).get("name")
        if isinstance(org_name, str) and org_name.strip():
            company = org_name.strip()

    locations = _parse_locations(ld)
    desc_raw = ld.get("description")
    description = html_to_text(unescape(desc_raw)) if isinstance(desc_raw, str) else ""

    date_posted_raw = ld.get("datePosted")
    posted_days = (
        posted_days_from_iso(date_posted_raw) if isinstance(date_posted_raw, str) else None
    )
    posted_date = (
        date_posted_raw[:10]
        if isinstance(date_posted_raw, str) and len(date_posted_raw) >= 10
        else None
    )
    posted_on = relative_day_text(posted_days)

    return Job(
        id=f"{slug}:{req_id}",
        title=title,
        company=company,
        location=locations[0] if locations else "",
        locations=locations,
        url=url,
        description=description,
        posted_on=posted_on,
        posted_days=posted_days,
        posted_date=posted_date,
        source=source,
    )


class ParadoxScraper(BaseScraper):
    source = "paradox"

    def __init__(
        self,
        company: ParadoxConfig,
        settings: dict[str, object] | None = None,
        previous: dict[str, Job] | None = None,
    ) -> None:
        super().__init__(company, settings, previous)
        self._paradox_config: ParadoxConfig = company

    def _collect_sitemap_entries(self, session: requests.Session) -> list[tuple[str, str]]:
        sitemap_url = self._paradox_config["sitemap_url"]
        resp = session.get(sitemap_url, timeout=TIMEOUT)
        resp.raise_for_status()

        child_sitemaps = parse_sitemap_index(resp.content)
        if not child_sitemaps:
            return parse_sitemap_jobs(resp.content)

        entries: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        for child_url in child_sitemaps:
            child_resp = session.get(child_url, timeout=TIMEOUT)
            child_resp.raise_for_status()
            for loc, lastmod in parse_sitemap_jobs(child_resp.content):
                if loc not in seen_urls:
                    seen_urls.add(loc)
                    entries.append((loc, lastmod))

        entries.sort(key=lambda item: item[1], reverse=True)
        return entries

    def _fetch_posting(self, session: requests.Session, url: str) -> Job | None:
        resp = session.get(url, timeout=TIMEOUT)
        resp.raise_for_status()
        ld = extract_job_posting_ld(resp.text)
        if ld is None:
            return None
        return parse_job_posting_ld(
            ld,
            fallback_url=url,
            slug=self.slug,
            default_company=self.name,
            source=self.source,
        )

    def fetch_jobs(self) -> list[Job]:
        max_new = self._paradox_config.get("max_jobs", DEFAULT_MAX_NEW_JOBS)
        session = make_session()
        session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (compatible; jobby-scraper/1.0)",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )

        entries = self._collect_sitemap_entries(session)
        log.debug("%s: sitemap listed %d job URLs", self.name, len(entries))

        previous_by_url: dict[str, Job] = {
            job.url: job for job in self.previous.values() if job.url
        }

        jobs: list[Job] = []
        to_fetch: list[str] = []
        for url, _lastmod in entries:
            cached = previous_by_url.get(url)
            if cached is not None:
                jobs.append(cached)
            elif len(to_fetch) < max_new:
                to_fetch.append(url)

        if not to_fetch:
            return jobs

        failed = 0
        consecutive_errors = 0
        for url in to_fetch:
            try:
                job = self._fetch_posting(session, url)
            except Exception as exc:
                failed += 1
                consecutive_errors += 1
                log.debug("%s: failed fetching %s: %s", self.name, url, exc)
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    log.warning(
                        "%s: stopping early after %d consecutive fetch errors",
                        self.name,
                        consecutive_errors,
                    )
                    break
                continue
            consecutive_errors = 0
            if job is not None:
                jobs.append(job)

        if not jobs and failed > 0:
            raise RuntimeError(f"{self.name}: all {failed} fetched posting(s) failed to parse")

        log.debug(
            "%s: returning %d jobs (%d reused, %d fetched, %d failed)",
            self.name,
            len(jobs),
            len(jobs) - (len(to_fetch) - failed),
            len(to_fetch),
            failed,
        )
        return jobs
