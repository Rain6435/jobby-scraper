"""Unit tests for the Paradox.ai sitemap + JSON-LD scraper."""

from __future__ import annotations

import json

from scraper.boards.paradox import (
    parse_job_posting_ld,
    parse_sitemap_index,
    parse_sitemap_jobs,
)


def test_parse_sitemap_index_skips_content() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://careers.shoppersdrugmart.ca/sitemap-31957fc0-en.xml</loc></sitemap>
      <sitemap><loc>https://careers.shoppersdrugmart.ca/sitemap-content.xml</loc></sitemap>
    </sitemapindex>
    """
    assert parse_sitemap_index(xml) == [
        "https://careers.shoppersdrugmart.ca/sitemap-31957fc0-en.xml"
    ]


def test_parse_sitemap_jobs_filters_and_sorts_newest_first() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url>
        <loc>https://careers.shoppersdrugmart.ca/jobs</loc>
        <lastmod>2026-12-28</lastmod>
      </url>
      <url>
        <loc>https://careers.shoppersdrugmart.ca/cashier/job/R2000000001</loc>
        <lastmod>2026-10-01</lastmod>
      </url>
      <url>
        <loc>https://careers.shoppersdrugmart.ca/pharmacist/job/R2000000002</loc>
        <lastmod>2026-12-20</lastmod>
      </url>
    </urlset>
    """
    assert parse_sitemap_jobs(xml) == [
        ("https://careers.shoppersdrugmart.ca/pharmacist/job/R2000000002", "2026-12-20"),
        ("https://careers.shoppersdrugmart.ca/cashier/job/R2000000001", "2026-10-01"),
    ]


def test_parse_job_posting_ld_extracts_fields() -> None:
    ld: dict[str, object] = json.loads(
        json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "JobPosting",
                "url": "https://careers.shoppersdrugmart.ca/pharmacist/job/R2000717186",
                "title": "Pharmacist, Hourly Part Time Evening",
                "description": "<div class='description'><p>Join a locally owned store.</p></div>",
                "identifier": {
                    "@type": "PropertyValue",
                    "name": "Job Req ID",
                    "value": "R2000717186",
                },
                "datePosted": "2026-10-14T16:34:17.542188+00:00",
                "hiringOrganization": {"@type": "Organization", "name": "Shoppers Drug Mart"},
                "jobLocation": [
                    {
                        "@type": "Place",
                        "address": {
                            "@type": "PostalAddress",
                            "addressLocality": "North Vancouver",
                            "addressRegion": "BC",
                            "addressCountry": "CA",
                        },
                    }
                ],
            }
        )
    )
    job = parse_job_posting_ld(
        ld,
        fallback_url="https://careers.shoppersdrugmart.ca/pharmacist/job/R2000717186",
        slug="shoppers-drug-mart",
        default_company="Shoppers Drug Mart",
    )
    assert job is not None
    assert job.id == "shoppers-drug-mart:R2000717186"
    assert job.title == "Pharmacist, Hourly Part Time Evening"
    assert job.company == "Shoppers Drug Mart"
    assert job.locations == ["North Vancouver, BC, CA"]
    assert "Join a locally owned store." in job.description
    assert job.source == "paradox"
