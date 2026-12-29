from __future__ import annotations

import json

import pytest
import requests
import responses

from scraper.boards import SCRAPERS
from scraper.boards.quebec_emploi import (
    SITEMAP_URL,
    QuebecEmploiScraper,
    extract_job_posting_ld,
    parse_sitemap_jobs,
)
from scraper.config_types import QuebecEmploiConfig
from scraper.models import Job

COMPANY: QuebecEmploiConfig = {"name": "Québec emploi", "board": "quebec_emploi"}

URL_1 = (
    "https://www.quebecemploi.gouv.qc.ca/"
    "0001ba02-50e8-414b-9e5b-19db1d3c31e9-developpeur-full-stack-montreal/visualisation-de-l-offre"
)
URL_2 = (
    "https://www.quebecemploi.gouv.qc.ca/"
    "1111ba02-50e8-414b-9e5b-19db1d3c31e9-analyste-informatique-quebec/visualisation-de-l-offre"
)

SAMPLE_SITEMAP = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://www.quebecemploi.gouv.qc.ca/</loc>
    <changefreq>weekly</changefreq>
  </url>
  <url>
    <loc>{URL_1}</loc>
    <lastmod>2026-12-20T10:00:00+00:00</lastmod>
  </url>
  <url>
    <loc>{URL_2}</loc>
    <lastmod>2026-12-23T12:00:00+00:00</lastmod>
  </url>
</urlset>
"""


def _posting_html(
    job_id: str,
    title: str,
    org: str,
    city: str,
    description: str,
    date_posted: str,
    url: str,
) -> str:
    payload = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": title,
        "description": description,
        "datePosted": date_posted,
        "identifier": {"@type": "PropertyValue", "name": "Québec emploi", "value": job_id},
        "hiringOrganization": {"@type": "Organization", "name": org},
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress",
                "addressLocality": city,
                "addressRegion": "QC",
                "addressCountry": "CA",
            },
        },
        "url": url,
    }
    return (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(payload)}</script>'
        "</head><body></body></html>"
    )


def test_registry_resolution() -> None:
    assert SCRAPERS["quebec_emploi"] is QuebecEmploiScraper
    assert SCRAPERS["emploi_quebec"] is QuebecEmploiScraper


def test_init_accepts_settings_and_previous() -> None:
    scraper = QuebecEmploiScraper(COMPANY, {}, previous={})
    assert scraper.settings == {}
    assert scraper.previous == {}


def test_parse_sitemap_jobs_filters_and_sorts_newest_first() -> None:
    entries = parse_sitemap_jobs(SAMPLE_SITEMAP.encode("utf-8"))
    assert entries == [
        (URL_2, "2026-12-23T12:00:00+00:00"),
        (URL_1, "2026-12-20T10:00:00+00:00"),
    ]


def test_parse_sitemap_jobs_raises_on_invalid_xml() -> None:
    with pytest.raises(ValueError, match="failed to parse Quebec emploi sitemap XML"):
        parse_sitemap_jobs(b"<not valid xml")


def test_extract_job_posting_ld_handles_list() -> None:
    html = (
        '<script type="application/ld+json">'
        '[{"@type": "BreadcrumbList"}, {"@type": "JobPosting", "title": "Ingénieur"}]'
        "</script>"
    )
    ld = extract_job_posting_ld(html)
    assert ld is not None
    assert ld["title"] == "Ingénieur"


@responses.activate
def test_fetch_jobs_from_sitemap_and_json_ld() -> None:
    responses.add(responses.GET, SITEMAP_URL, body=SAMPLE_SITEMAP, status=200)
    responses.add(
        responses.GET,
        URL_1,
        body=_posting_html(
            "548320",
            "Développeur Full Stack",
            "Tech Solutions Inc.",
            "Montréal",
            "<p>Nous recherchons un développeur Full Stack.</p>",
            "2026-12-20T00:00:00.000Z",
            URL_1,
        ),
        status=200,
    )
    responses.add(
        responses.GET,
        URL_2,
        body=_posting_html(
            "548321",
            "Analyste en informatique",
            "Gouvernement du Québec",
            "Québec",
            "<p>Poste d'analyste en informatique.</p>",
            "2026-12-23T00:00:00.000Z",
            URL_2,
        ),
        status=200,
    )

    jobs = QuebecEmploiScraper(COMPANY).fetch_jobs()
    assert len(jobs) == 2

    by_id = {j.id: j for j in jobs}
    j1 = by_id["quebec-emploi:548320"]
    assert j1.company == "Tech Solutions Inc."
    assert j1.title == "Développeur Full Stack"
    assert j1.location == "Montréal, QC"
    assert j1.locations == ["Montréal, QC"]
    assert j1.url == URL_1
    assert j1.posted_date == "2026-12-20"
    assert j1.source == "quebec_emploi"
    assert "développeur Full Stack" in j1.description

    j2 = by_id["quebec-emploi:548321"]
    assert j2.company == "Gouvernement du Québec"
    assert j2.location == "Québec, QC"


@responses.activate
def test_fetch_jobs_reuses_previous_by_url_and_respects_max_jobs() -> None:
    cached_job = Job(
        id="quebec-emploi:548321",
        company="Gouvernement du Québec",
        title="Analyste en informatique",
        location="Québec, QC",
        locations=["Québec, QC"],
        url=URL_2,
        posted_on="2d ago",
        posted_days=2,
        posted_date="2026-12-23",
        source="quebec_emploi",
        description="Cached description.",
    )
    responses.add(responses.GET, SITEMAP_URL, body=SAMPLE_SITEMAP, status=200)
    responses.add(
        responses.GET,
        URL_1,
        body=_posting_html(
            "548320",
            "Développeur Full Stack",
            "Tech Solutions Inc.",
            "Montréal",
            "<p>Fresh description.</p>",
            "2026-12-20T00:00:00.000Z",
            URL_1,
        ),
        status=200,
    )

    cfg: QuebecEmploiConfig = {"name": "Québec emploi", "board": "quebec_emploi", "max_jobs": 1}
    jobs = QuebecEmploiScraper(cfg, previous={cached_job.id: cached_job}).fetch_jobs()

    assert len(jobs) == 2
    by_id = {j.id: j for j in jobs}
    assert by_id["quebec-emploi:548321"].description == "Cached description."
    assert by_id["quebec-emploi:548320"].description == "Fresh description."
    assert len(responses.calls) == 2


@responses.activate
def test_fetch_jobs_sitemap_failure_raises() -> None:
    responses.add(responses.GET, SITEMAP_URL, status=500)
    with pytest.raises(RuntimeError, match="Quebec emploi sitemap request failed"):
        QuebecEmploiScraper(COMPANY).fetch_jobs()


@responses.activate
def test_fetch_jobs_all_postings_unparseable_raises() -> None:
    responses.add(responses.GET, SITEMAP_URL, body=SAMPLE_SITEMAP, status=200)
    responses.add(responses.GET, URL_1, body="<html>no ld+json</html>", status=200)
    responses.add(responses.GET, URL_2, body="<html>no ld+json</html>", status=200)

    with pytest.raises(RuntimeError, match="failed to parse any of 2 fetched postings"):
        QuebecEmploiScraper(COMPANY).fetch_jobs()


@responses.activate
def test_fetch_jobs_network_error_on_sitemap_raises() -> None:
    responses.add(responses.GET, SITEMAP_URL, body=requests.ConnectionError("down"))
    with pytest.raises(RuntimeError, match="Quebec emploi sitemap request failed"):
        QuebecEmploiScraper(COMPANY).fetch_jobs()
