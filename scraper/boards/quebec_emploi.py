"""Québec emploi / Emploi-Québec portal scraper.

Québec emploi is the official provincial employment platform of the
Government of Quebec (plateforme d'emploi du Gouvernement du Québec).

As of December 2026, the legacy search API (/search/postingFilteredAI) and
cache API (/manitouLS/cache/postingJsonCS/...) return 410 Gone, and the new
Next.js app's /api/ endpoints are disallowed in robots.txt and return 403 to
automated clients.

Instead, this scraper uses the public, robots.txt-advertised sitemap and
server-rendered job posting pages (each containing a full Schema.org
``JobPosting`` JSON-LD block):

    GET https://www.quebecemploi.gouv.qc.ca/sitemap.xml
    GET https://www.quebecemploi.gouv.qc.ca/<uuid>-<slug>/visualisation-de-l-offre

To keep runs fast and polite, any posting whose URL is already present in
``self.previous`` is carried forward without re-fetching its HTML page, and
each run fetches at most ``DEFAULT_MAX_NEW_JOBS`` (configurable via
``max_jobs``) newly discovered postings, ordered by sitemap ``<lastmod>``
descending.

Config entries:
    {"board": "quebec_emploi", "name": "Québec emploi"}
    {"board": "quebec_emploi", "name": "Québec emploi Montréal", "location": "Montréal"}
    {"board": "quebec_emploi", "name": "Québec emploi Tech", "query": "informatique", "max_jobs": 500}
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from html import unescape
from typing import cast

import requests

from scraper.boards.base import BaseScraper, make_session
from scraper.boards.greenhouse import posted_days_from_iso, relative_day_text
from scraper.config_types import QuebecEmploiConfig
from scraper.models import Job
from scraper.text import html_to_text

SITEMAP_URL = "https://www.quebecemploi.gouv.qc.ca/sitemap.xml"
JOB_PATH_SUFFIX = "/visualisation-de-l-offre"
DEFAULT_MAX_NEW_JOBS = 250
DETAIL_WORKERS = 8
TIMEOUT = 30

_SITEMAP_NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
_JSON_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_UUID_RE = re.compile(
    r"/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-",
    re.IGNORECASE,
)

log = logging.getLogger("scraper.quebec_emploi")


def parse_sitemap_jobs(xml_bytes: bytes) -> list[tuple[str, str]]:
    """Return ``(url, lastmod)`` pairs for job posting URLs, newest first."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise ValueError(f"failed to parse Quebec emploi sitemap XML: {e}") from e

    entries: list[tuple[str, str]] = []
    for url_el in root.findall("s:url", _SITEMAP_NS):
        loc = (url_el.findtext("s:loc", "", _SITEMAP_NS) or "").strip()
        if not loc or not loc.endswith(JOB_PATH_SUFFIX):
            continue
        lastmod = (url_el.findtext("s:lastmod", "", _SITEMAP_NS) or "").strip()
        entries.append((loc, lastmod))

    if not entries:
        # Fallback for sitemaps without XML namespace prefix.
        for url_el in root.findall("url"):
            loc = (url_el.findtext("loc") or "").strip()
            if not loc or not loc.endswith(JOB_PATH_SUFFIX):
                continue
            lastmod = (url_el.findtext("lastmod") or "").strip()
            entries.append((loc, lastmod))

    entries.sort(key=lambda item: item[1], reverse=True)
    return entries


def extract_job_posting_ld(html_text: str) -> dict[str, object] | None:
    """Extract the Schema.org JobPosting JSON-LD object from a posting page."""
    for match in _JSON_LD_RE.finditer(html_text):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            parsed: object = json.loads(raw)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            obj = cast(dict[str, object], parsed)
            if obj.get("@type") == "JobPosting":
                return obj
        elif isinstance(parsed, list):
            for entry in cast(list[object], parsed):
                if isinstance(entry, dict):
                    obj = cast(dict[str, object], entry)
                    if obj.get("@type") == "JobPosting":
                        return obj
    return None


def _parse_job_id(ld: dict[str, object], url: str) -> str:
    ident = ld.get("identifier")
    if isinstance(ident, dict):
        val = cast(dict[str, object], ident).get("value")
        if isinstance(val, (str, int)) and str(val).strip():
            return str(val).strip()
    m = _UUID_RE.search(url)
    if m:
        return m.group(1).lower()
    return url.rsplit("/", 2)[-2]


def _parse_location(ld: dict[str, object]) -> str:
    job_loc = ld.get("jobLocation")
    if isinstance(job_loc, list) and job_loc:
        job_loc = cast(list[object], job_loc)[0]
    if isinstance(job_loc, dict):
        address = cast(dict[str, object], job_loc).get("address")
        if isinstance(address, dict):
            addr = cast(dict[str, object], address)
            city = str(addr.get("addressLocality") or "").strip()
            region = str(addr.get("addressRegion") or "QC").strip() or "QC"
            if city:
                return f"{city}, {region}"
    return "Québec, QC"


def _parse_company(ld: dict[str, object], fallback: str) -> str:
    org = ld.get("hiringOrganization")
    if isinstance(org, dict):
        name = str(cast(dict[str, object], org).get("name") or "").strip()
        if name:
            return name
    return fallback


def _parse_posted_date(raw_date: str) -> tuple[str | None, int | None, str]:
    if not raw_date:
        return None, None, ""
    posted_days = posted_days_from_iso(raw_date)
    posted_date: str | None = None
    try:
        dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        posted_date = dt.strftime("%Y-%m-%d")
    except ValueError:
        posted_date = None
    return posted_date, posted_days, relative_day_text(posted_days)


class QuebecEmploiScraper(BaseScraper):
    source = "quebec_emploi"

    def __init__(
        self,
        company: QuebecEmploiConfig,
        settings: dict[str, object] | None = None,
        previous: dict[str, Job] | None = None,
    ) -> None:
        super().__init__(company, settings, previous)
        self._qc_config: QuebecEmploiConfig = company
        if "qu-bec" in self.slug:
            self.slug = self.slug.replace("qu-bec", "quebec")

    def fetch_jobs(self) -> list[Job]:
        session = make_session()
        lang = self._qc_config.get("language") or "fr"
        accept_lang = "fr-CA,fr;q=0.9,en;q=0.8" if lang == "fr" else "en-CA,en;q=0.9,fr;q=0.8"
        session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (compatible; jobby-scraper/1.0)",
                "Accept": "application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
                "Accept-Language": accept_lang,
            }
        )

        try:
            resp = session.get(SITEMAP_URL, timeout=TIMEOUT)
            resp.raise_for_status()
            entries = parse_sitemap_jobs(resp.content)
        except (requests.RequestException, ValueError) as e:
            # Raised, not swallowed: a failed sitemap must not drop stored jobs.
            raise RuntimeError(f"Quebec emploi sitemap request failed: {e}") from e

        query_norm = (self._qc_config.get("query") or "").strip().lower()
        title_norm = (self._qc_config.get("title") or "").strip().lower()
        loc_norm = (self._qc_config.get("location") or "").strip().lower()
        max_new = self._qc_config.get("max_jobs") or DEFAULT_MAX_NEW_JOBS

        prev_by_url: dict[str, Job] = {job.url: job for job in self.previous.values() if job.url}

        jobs: list[Job] = []
        to_fetch: list[str] = []
        for url, _lastmod in entries:
            cached = prev_by_url.get(url)
            if cached is not None:
                jobs.append(cached)
            elif len(to_fetch) < max_new:
                to_fetch.append(url)

        log.debug(
            "%s: %d sitemap postings (%d cached, fetching %d new)",
            self.name,
            len(entries),
            len(jobs),
            len(to_fetch),
        )

        def fetch_one(url: str) -> Job | None:
            return self._fetch_posting(session, url)

        if to_fetch:
            workers = min(DETAIL_WORKERS, len(to_fetch))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                for job in pool.map(fetch_one, to_fetch):
                    if job is not None:
                        jobs.append(job)

        if title_norm or query_norm or loc_norm:
            filtered: list[Job] = []
            for job in jobs:
                if title_norm and title_norm not in job.title.lower():
                    continue
                if (
                    query_norm
                    and query_norm not in job.title.lower()
                    and query_norm not in job.description.lower()
                ):
                    continue
                if loc_norm and loc_norm not in job.location.lower():
                    continue
                filtered.append(job)
            jobs = filtered

        if to_fetch and not jobs and not (title_norm or query_norm or loc_norm):
            raise RuntimeError(
                f"Quebec emploi failed to parse any of {len(to_fetch)} fetched postings"
            )

        log.info("Scraped %d jobs for %s", len(jobs), self.name)
        return jobs

    def _fetch_posting(self, session: requests.Session, url: str) -> Job | None:
        try:
            resp = session.get(url, timeout=TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as e:
            log.debug("%s: failed to fetch posting %s: %s", self.name, url, e)
            return None

        ld = extract_job_posting_ld(resp.text)
        if ld is None:
            log.debug("%s: no JobPosting JSON-LD on %s", self.name, url)
            return None

        title = str(ld.get("title") or "").strip()
        if not title:
            return None

        job_id = _parse_job_id(ld, url)
        company_name = _parse_company(ld, self.name)
        loc_label = _parse_location(ld)
        raw_desc = str(ld.get("description") or "")
        description = html_to_text(unescape(raw_desc)) if raw_desc.strip() else ""
        raw_date = str(ld.get("datePosted") or "").strip()
        posted_date, posted_days, posted_on = _parse_posted_date(raw_date)
        canonical_url = str(ld.get("url") or url).strip() or url

        return Job(
            id=f"{self.slug}:{job_id}",
            company=company_name,
            title=title,
            location=loc_label,
            locations=[loc_label],
            url=canonical_url,
            posted_on=posted_on,
            posted_days=posted_days,
            posted_date=posted_date,
            source=self.source,
            description=description,
        )
