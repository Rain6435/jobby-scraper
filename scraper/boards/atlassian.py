"""Atlassian careers scraper (atlassian.com/company/careers).

Atlassian's jobs now live on iCIMS. Its old listings endpoint
(/endpoint/careers/listings) answers [] since December 2026, but the public
all-jobs page still embeds every posting as JSON:

    GET https://www.atlassian.com/company/careers/all-jobs

Each entry carries id, title, category, locations, applyUrl (iCIMS) and, when
present, the description parts, portalJobPost.portalUrl and its updatedDate.
extract_job_entries() finds that list wherever the page embeds it (a JSON
script tag, a JS assignment, or HTML-escaped JSON in an attribute) instead of
relying on one variable name. A page with no readable job data raises.

Config entry:
    {"board": "atlassian", "name": "Atlassian"}
    {"board": "atlassian", "name": "Atlassian", "category": "Engineering"}
    {"board": "atlassian", "name": "Atlassian", "location": "Remote"}
    {"board": "atlassian", "name": "Atlassian", "keyword": "Python"}
"""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import UTC, datetime
from typing import NotRequired, TypedDict, cast

from scraper.boards.base import BaseScraper, make_session
from scraper.boards.greenhouse import relative_day_text
from scraper.models import Job
from scraper.text import html_to_text

ALL_JOBS_URL = "https://www.atlassian.com/company/careers/all-jobs"
_ICIMS_JOB_LINK = re.compile(r"icims\.com/jobs/\d+")
TIMEOUT = 20

log = logging.getLogger("scraper.atlassian")


class AtlassianPortalPost(TypedDict):
    id: NotRequired[int]
    portalId: NotRequired[int]
    portalUrl: NotRequired[str]
    updatedDate: NotRequired[str]


class AtlassianJobPost(TypedDict):
    id: NotRequired[int | str]
    portalId: NotRequired[int]
    portalJobPost: NotRequired[AtlassianPortalPost]
    title: NotRequired[str]
    category: NotRequired[str]
    type: NotRequired[str]
    locations: NotRequired[list[str]]
    overview: NotRequired[str]
    responsibilities: NotRequired[str]
    qualifications: NotRequired[str]
    compensation: NotRequired[str]
    payRanges: NotRequired[str]
    applyUrl: NotRequired[str]


def clean_atlassian_location(raw: str) -> str:
    """Clean Atlassian's verbose location string into a concise, standard format.

    Examples:
        'Austin - United States -   Austin, Texas 78702 United States' -> 'Austin, United States'
        'Remote - Americas - Remote' -> 'Remote, Americas'
        'Remote - Remote' -> 'Remote'
        'Mountain View - United States or Remote - ...' -> 'Mountain View, United States or Remote'
    """
    parts = [re.sub(r"\s+", " ", p).strip() for p in raw.split(" - ") if p.strip()]
    if not parts:
        return "Remote"
    if len(parts) == 1:
        return parts[0]
    if parts[0].lower() == "remote":
        if len(parts) > 1 and parts[1].lower() != "remote":
            return f"Remote, {parts[1]}"
        return "Remote"

    city = parts[0]
    country = parts[1] if len(parts) > 1 else ""
    if country and country.lower() != city.lower():
        return f"{city}, {country}"
    return city


def parse_atlassian_date(date_str: str | None) -> datetime | None:
    """Parse Atlassian updatedDate string, e.g. '2026-09-08 01:00 AM'."""
    if not date_str:
        return None
    try:
        dt = datetime.strptime(date_str.strip(), "%Y-%m-%d %I:%M %p")
        return dt.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return None


def _unwrap_entry(value: object) -> dict[str, object] | None:
    """Return the job dict itself, unwrapping Contentful's ``{"sys": ..., "fields": ...}``."""
    if not isinstance(value, dict):
        return None
    entry = cast(dict[str, object], value)
    fields = entry.get("fields")
    if isinstance(fields, dict) and "id" not in entry and "title" not in entry:
        return cast(dict[str, object], fields)
    return entry


def _is_job_list(items: list[object]) -> bool:
    """Every item has an id and a title, and at least one an applyUrl (some
    postings carry only portalJobPost), which tells jobs from e.g. a nav menu."""
    if not items:
        return False
    unwrapped = [_unwrap_entry(x) for x in items]
    return all(e is not None and "id" in e and "title" in e for e in unwrapped) and any(
        e is not None and "applyUrl" in e for e in unwrapped
    )


def _job_lists(value: object) -> list[list[object]]:
    """Every list inside value whose items are all job entries."""
    found: list[list[object]] = []
    stack: list[object] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            items = cast(list[object], item)
            if _is_job_list(items):
                found.append([e for x in items if (e := _unwrap_entry(x)) is not None])
                continue
            stack.extend(items)
        elif isinstance(item, dict):
            stack.extend(cast(dict[str, object], item).values())
    return found


def extract_job_entries(page: str) -> list[AtlassianJobPost] | None:
    """The largest embedded list of job entries on the page, or None if none.

    Tries each place JSON can start (``[`` or ``{``) in the page as written,
    with HTML entities decoded, and with escaped quotes undone (JSON inside a
    JS string), and keeps the largest list of entries that have id, title and
    applyUrl. Positions are only tried shortly before an ``"applyUrl"``.
    """
    decoder = json.JSONDecoder()
    best: list[object] = []
    variants = [page, html.unescape(page), page.replace('\\"', '"')]
    for text in dict.fromkeys(variants):
        first_key = text.find('"applyUrl"')
        if first_key < 0:
            continue
        # JSON holding the jobs starts before the first applyUrl; look back a
        # bounded distance so a large page stays cheap.
        window_start = max(0, first_key - 200_000)
        for match in re.finditer(r"[\[{]", text[window_start:first_key]):
            pos = window_start + match.start()
            try:
                value, _ = decoder.raw_decode(text, pos)
            except ValueError:
                continue
            for items in _job_lists(value):
                if len(items) > len(best):
                    best = items
            if best:
                break
        if best:
            break
    if not best:
        return None
    return cast(list[AtlassianJobPost], best)


class AtlassianScraper(BaseScraper):
    source = "atlassian"

    def fetch_jobs(self) -> list[Job]:
        session = make_session()
        session.headers.update(
            {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
            }
        )

        category_filter = cast(str, self.company.get("category") or "").strip().lower()
        location_filter = cast(str, self.company.get("location") or "").strip().lower()
        keyword_filter = cast(str, self.company.get("keyword") or "").strip().lower()

        log.debug("%s: fetching all-jobs page from %s", self.name, ALL_JOBS_URL)
        resp = session.get(ALL_JOBS_URL, timeout=TIMEOUT)
        resp.raise_for_status()
        resp.encoding = resp.encoding or "utf-8"
        page = resp.text

        found = extract_job_entries(page)
        links = len(set(_ICIMS_JOB_LINK.findall(page)))
        if found is None:
            # Raised, not "0 jobs": the page changed and we can't read it.
            raise ValueError(
                f"no readable job data on the Atlassian all-jobs page ({links} iCIMS job links)"
            )
        postings = found
        log.debug(
            "%s: found %d embedded postings (%d distinct iCIMS links on the page)",
            self.name,
            len(postings),
            links,
        )

        jobs: list[Job] = []
        now = datetime.now(UTC)

        for post in postings:
            title = (post.get("title") or "").strip()
            if not title:
                continue

            raw_id = post.get("id")
            if raw_id is None:
                continue
            external_id = str(raw_id).strip()

            category = (post.get("category") or "").strip()
            if category_filter and category_filter not in category.lower():
                continue

            raw_locs = post.get("locations") or []
            if location_filter:
                loc_match = any(location_filter in loc.lower() for loc in raw_locs)
                if not loc_match:
                    continue

            if keyword_filter and keyword_filter not in title.lower():
                continue

            # Clean locations
            cleaned_locs = [
                clean_atlassian_location(loc) for loc in raw_locs if loc and loc.strip()
            ]
            primary_loc = cleaned_locs[0] if cleaned_locs else "Remote"

            # URL: prefer portalUrl (canonical view), fallback to applyUrl
            portal_post = post.get("portalJobPost") or {}
            portal_url = portal_post.get("portalUrl") or post.get("applyUrl") or ""

            # Posting date
            updated_raw = portal_post.get("updatedDate")
            dt = parse_atlassian_date(updated_raw)
            posted_days: int | None = None
            posted_date: str | None = None
            posted_on: str = ""
            if dt:
                posted_date = dt.strftime("%Y-%m-%d")
                delta = (now - dt).days
                posted_days = max(0, delta)
                posted_on = relative_day_text(posted_days)

            # Assemble rich description
            desc_parts: list[str] = []
            for val in (
                post.get("overview"),
                post.get("responsibilities"),
                post.get("qualifications"),
                post.get("payRanges"),
                post.get("compensation"),
            ):
                if val and val.strip():
                    desc_parts.append(val.strip())

            raw_html_desc = "\n\n".join(desc_parts)
            plain_desc = html_to_text(raw_html_desc) if raw_html_desc else ""

            job_id = f"{self.slug}:{external_id}"
            jobs.append(
                Job(
                    id=job_id,
                    company=self.name,
                    title=title,
                    location=primary_loc,
                    locations=cleaned_locs,
                    url=portal_url,
                    posted_on=posted_on,
                    posted_days=posted_days,
                    posted_date=posted_date,
                    source=self.source,
                    description=plain_desc,
                )
            )

        log.debug("%s: successfully parsed %d jobs", self.name, len(jobs))
        return jobs
