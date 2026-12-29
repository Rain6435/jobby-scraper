#!/usr/bin/env python3
"""One-off maintenance: fix jobscraper_pool.country_code against already-
scraped data, without re-scraping or re-parsing (no LLM calls, no network
access — pure re-derivation/sync against data already on disk).

Two independent passes, each opt-in via its own flag:

--backfill-null
    Re-run resolve_country_from_location() (scraper/location_resolver.py)
    against every jobscraper_pool row whose country_code is still NULL. Only
    ever fills a gap — never touches an already-set value. Exists because
    country_code is set once, at scrape-insert time, into the canonical
    `locations` table (see scraper/location_resolver.py's
    get_or_create_locations) and is never revisited afterward; a resolver
    fix (new dot/dash-delimited shapes, the bare-city-name gazetteer table,
    etc.) only benefits newly-scraped jobs unless this is run.

--fix-mismatches
    Sync jobscraper_pool.country_code to the canonical `locations` table's
    own country_code wherever they disagree. Exists because a small number
    of jobscraper_pool rows were found (2026-09-01, prod) holding a stale
    country_code that no longer matches locations.country_code for the same
    location name — e.g. "Toronto, Ontario" stored as "US", "United States"
    stored as "CA" — evidently written under an old resolver version, never
    refreshed since. locations.name is the trusted, unique source of truth
    (confirmed unique — no ambiguous join risk); jobscraper_pool.location is
    a plain denormalized copy of it. Only ever overwrites a jobscraper_pool
    value that provably disagrees with the canonical table for the exact
    same location string — never invents a value from nothing (that's
    --backfill-null's job).

--sync-town-id
    Copy jobscraper_pool.town_id from the canonical `locations` table
    wherever jobscraper_pool's copy is still NULL and locations has a real
    value (locations.town_id is only ever populated by the separate
    scripts/backfill_town_ids.py run, never re-derived here). Same
    denormalized-copy relationship as country_code, and the same reason it
    goes stale: jobscraper_pool.town_id is set once at ingest time from
    whatever locations.town_id held then, and never revisited.

None of these passes touch `locations` itself, any other jobscraper_pool
column, or re-parse/re-score anything downstream. Safe to re-run: each pass
is idempotent (an already-correct row simply doesn't match its WHERE clause
on a second run).
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scraper.location_resolver import resolve_country_from_location


def backfill_null(conn: sqlite3.Connection) -> int:
    # Deliberately NOT scoped to parse_status = 'parsed' — country_code is a
    # location-resolution concern, set at ingest time, entirely independent
    # of whether a row has been through the separate LLM job-requirements
    # parse (parse_status). Restricting to 'parsed' here silently skipped
    # every 'pending'/'parse_failed' row — the majority of NULL rows in
    # practice — even though resolve_country_from_location() only needs
    # `location`, which every ingested row already has regardless of
    # parse_status.
    rows = conn.execute(
        "SELECT id, location FROM jobscraper_pool WHERE country_code IS NULL"
    ).fetchall()

    updated = 0
    for pool_id, location in rows:
        code = resolve_country_from_location(location)
        if code:
            conn.execute(
                "UPDATE jobscraper_pool SET country_code = ? WHERE id = ?",
                (code, pool_id),
            )
            updated += 1
    return updated


def fix_mismatches(conn: sqlite3.Connection) -> int:
    return conn.execute(
        """UPDATE jobscraper_pool
           SET country_code = (
               SELECT l.country_code FROM locations l WHERE l.name = jobscraper_pool.location
           )
           WHERE id IN (
               SELECT p.id FROM jobscraper_pool p
               JOIN locations l ON l.name = p.location
               WHERE p.country_code IS NOT NULL AND p.country_code != l.country_code
           )"""
    ).rowcount


def sync_town_id(conn: sqlite3.Connection) -> int:
    return conn.execute(
        """UPDATE jobscraper_pool
           SET town_id = (
               SELECT l.town_id FROM locations l WHERE l.name = jobscraper_pool.location
           )
           WHERE id IN (
               SELECT p.id FROM jobscraper_pool p
               JOIN locations l ON l.name = p.location
               WHERE p.town_id IS NULL AND l.town_id IS NOT NULL
           )"""
    ).rowcount


def full_sync(conn: sqlite3.Connection, dry_run: bool = False) -> dict[str, int]:
    """Repair locations and jobscraper_pool country/town attribution in one pass.

    1. Ensure jobscraper_pool.country_codes TEXT exists.
    2. Sync locations.country_code from towns.country_code when NULL and town_id set.
    3. Re-run parse_location() on locations rows where country_code is NULL or
       differs from the new non-NULL parse result; re-run resolve_town() when
       town_id is NULL or country_code changed.
    4. Sync jobscraper_pool from job_locations + locations + towns (merging all
       ordinals into country_codes + multi-delimiter location strings, falling
       back past a NULL ordinal-0, OR-ing is_remote, and falling back to
       parse_location(pool.location) for orphan pool rows).
    5. Rebuild idx_jobscraper_pool_feed_covering to include country_codes.
    """
    import re
    from collections import defaultdict

    from scraper.location_resolver import parse_location, resolve_countries_from_location
    from scraper.town_resolver import (
        _expand_saint_abbreviation,
        _fold_accents,
        _resolve_admin1_code,
    )

    multi_delim_re = re.compile(r"[;|/&]|\s+(?:and|or)\s+", re.IGNORECASE)
    stats: dict[str, int] = {
        "loc_from_town": 0,
        "loc_reparsed_null": 0,
        "loc_reparsed_flipped": 0,
        "loc_town_updated": 0,
        "pool_updated": 0,
        "pool_orphan_updated": 0,
    }
    flipped_samples: list[tuple[str, str | None, str | None]] = []

    if not dry_run:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobscraper_pool)").fetchall()}
        if "country_codes" not in cols:
            conn.execute("ALTER TABLE jobscraper_pool ADD COLUMN country_codes TEXT")

    # Step 2: locations NULL country_code with known town_id
    town_cc_rows = conn.execute(
        """SELECT l.id, l.name, t.country_code
           FROM locations l
           JOIN towns t ON t.id = l.town_id
           WHERE (l.country_code IS NULL OR l.country_code = '') AND t.country_code IS NOT NULL"""
    ).fetchall()
    stats["loc_from_town"] = len(town_cc_rows)
    if not dry_run and town_cc_rows:
        conn.executemany(
            "UPDATE locations SET country_code = ? WHERE id = ?",
            [(cc.upper(), lid) for lid, _name, cc in town_cc_rows],
        )

    # Step 3: re-parse locations using a one-time in-memory towns index (fast!)
    by_name: dict[tuple[str, str], list[tuple[int, int, str | None]]] = defaultdict(list)
    by_alt: dict[tuple[str, str], list[tuple[int, int, str | None]]] = defaultdict(list)
    for t_id, t_ascii, t_alts, t_cc, t_admin1, t_pop in conn.execute(
        "SELECT id, ascii_name, alternate_names, country_code, admin1_code, population FROM towns"
    ):
        cc_up = (t_cc or "").upper()
        pop_int = int(t_pop or 0)
        by_name[(cc_up, t_ascii.casefold())].append((pop_int, t_id, t_admin1))
        if t_alts:
            for alt in t_alts.split(","):
                alt_cf = alt.strip().casefold()
                if alt_cf:
                    by_alt[(cc_up, alt_cf)].append((pop_int, t_id, t_admin1))
    for bucket in (by_name, by_alt):
        for entries in bucket.values():
            if len(entries) > 1:
                entries.sort(reverse=True)

    def _pick_town(
        entries: list[tuple[int, int, str | None]] | None, admin1: str | None
    ) -> int | None:
        if not entries:
            return None
        if admin1 is not None:
            filtered = [e for e in entries if e[2] == admin1]
            return filtered[0][1] if len(filtered) == 1 else None
        if len(entries) == 1:
            return entries[0][1]
        if entries[0][0] >= 50_000 and entries[0][0] >= 10 * max(entries[1][0], 1):
            return entries[0][1]
        return None

    def _resolve_town_mem(city: str | None, region: str | None, cc: str | None) -> int | None:
        if not city or not cc:
            return None
        city_cf = _fold_accents(city.strip()).casefold()
        cc_up = cc.upper()
        admin1 = _resolve_admin1_code(region, cc_up) if region else None
        if admin1 is not None:
            hit = _pick_town(by_name.get((cc_up, city_cf)), admin1)
            if hit is not None:
                return hit
        hit = _pick_town(by_name.get((cc_up, city_cf)), None)
        if hit is not None:
            return hit
        hit = _pick_town(by_alt.get((cc_up, city_cf)), admin1)
        if hit is not None:
            return hit
        expanded = _expand_saint_abbreviation(city.strip())
        if expanded is not None:
            return _resolve_town_mem(expanded, region, cc_up)
        return None

    loc_rows = conn.execute(
        "SELECT id, name, city, region, country_code, town_id FROM locations"
    ).fetchall()
    loc_updates: list[tuple[str | None, str | None, str | None, int, int | None, int]] = []
    town_cc_by_id = {r[0]: r[2].upper() for r in town_cc_rows}

    for lid, name, old_city, old_reg, old_cc, old_tid in loc_rows:
        eff_old_cc = (old_cc or "").upper() or town_cc_by_id.get(lid) or None
        parsed = parse_location(name)
        new_cc = parsed.country_code
        if new_cc is None and eff_old_cc is not None:
            # Preserve existing non-NULL default_country from company config
            new_cc = eff_old_cc
        cc_changed = new_cc != eff_old_cc
        needs_update = False
        new_tid = old_tid

        if eff_old_cc is None and new_cc is not None:
            stats["loc_reparsed_null"] += 1
            needs_update = True
        elif eff_old_cc is not None and new_cc is not None and new_cc != eff_old_cc:
            stats["loc_reparsed_flipped"] += 1
            if len(flipped_samples) < 30:
                flipped_samples.append((name, eff_old_cc, new_cc))
            needs_update = True

        if (new_tid is None or cc_changed) and new_cc is not None:
            resolved_tid = _resolve_town_mem(
                parsed.city or old_city,
                parsed.region or old_reg,
                new_cc,
            )
            if resolved_tid != old_tid and (resolved_tid is not None or cc_changed):
                new_tid = resolved_tid
                stats["loc_town_updated"] += 1
                needs_update = True

        if needs_update:
            loc_updates.append(
                (
                    parsed.city or old_city,
                    parsed.region or old_reg,
                    new_cc,
                    1 if parsed.is_remote else 0,
                    new_tid,
                    lid,
                )
            )

    if not dry_run and loc_updates:
        conn.executemany(
            """UPDATE locations
               SET city = ?, region = ?, country_code = ?,
                   is_remote = MAX(is_remote, ?), town_id = ?
               WHERE id = ?""",
            loc_updates,
        )

    if flipped_samples:
        print(f"Sample flipped locations ({stats['loc_reparsed_flipped']} total):")
        for s_name, s_old, s_new in flipped_samples:
            print(f"  {s_old} -> {s_new} | {s_name!r}")

    if dry_run:
        return stats

    # Step 4: sync jobscraper_pool from job_locations + locations + towns
    countries_by_job: dict[str, set[str]] = defaultdict(set)
    remote_by_job: dict[str, bool] = defaultdict(bool)
    primary_cc_by_job: dict[str, str] = {}
    primary_town_by_job: dict[str, tuple[int, str, float, float]] = {}

    for job_id, loc_name, loc_cc, loc_rem, tid, tname, tlat, tlon, tcc in conn.execute(
        """SELECT jl.job_id, l.name, l.country_code, l.is_remote,
                  t.id, t.name, t.lat, t.lon, t.country_code
           FROM job_locations jl
           JOIN locations l ON l.id = jl.location_id
           LEFT JOIN towns t ON t.id = l.town_id
           ORDER BY jl.job_id, jl.ordinal"""
    ):
        eff_cc = (loc_cc or tcc or "").upper() or None
        if eff_cc:
            countries_by_job[job_id].add(eff_cc)
            if job_id not in primary_cc_by_job:
                primary_cc_by_job[job_id] = eff_cc
        if loc_name and multi_delim_re.search(loc_name):
            for extra in resolve_countries_from_location(loc_name):
                up = extra.upper()
                countries_by_job[job_id].add(up)
                if job_id not in primary_cc_by_job:
                    primary_cc_by_job[job_id] = up
        if loc_rem:
            remote_by_job[job_id] = True
        if tid is not None and job_id not in primary_town_by_job:
            primary_town_by_job[job_id] = (tid, tname, tlat, tlon)

    has_cc_codes_col = "country_codes" in {
        r[1] for r in conn.execute("PRAGMA table_info(jobscraper_pool)").fetchall()
    }
    select_sql = (
        "SELECT id, jobscraper_id, location, country_code, "
        + ("country_codes, " if has_cc_codes_col else "NULL, ")
        + "is_remote, town_id, town_name, town_lat, town_lon FROM jobscraper_pool"
    )
    pool_updates: list[tuple[object, ...]] = []
    for (
        pid,
        jsid,
        loc_str,
        cur_cc,
        cur_ccs,
        cur_rem,
        cur_tid,
        cur_tname,
        cur_tlat,
        cur_tlon,
    ) in conn.execute(select_sql).fetchall():
        if jsid in countries_by_job or jsid in primary_town_by_job or jsid in remote_by_job:
            new_cc = primary_cc_by_job.get(jsid) or cur_cc
            all_cc = set(countries_by_job.get(jsid, set()))
            if new_cc and not all_cc:
                all_cc.add(new_cc.upper())
            new_ccs = f",{','.join(sorted(all_cc))}," if all_cc else None
            new_rem = 1 if (remote_by_job.get(jsid, False) or cur_rem) else 0
            tid, tname, tlat, tlon = primary_town_by_job.get(
                jsid, (cur_tid, cur_tname, cur_tlat, cur_tlon)
            )
            if new_cc != cur_cc or new_ccs != cur_ccs or new_rem != cur_rem or tid != cur_tid:
                pool_updates.append((new_cc, new_ccs, new_rem, tid, tname, tlat, tlon, pid))
        else:
            # Orphan pool row without job_locations match
            parsed_cc = resolve_countries_from_location(loc_str)
            new_cc = parsed_cc[0] if parsed_cc else cur_cc
            all_cc = set(parsed_cc) if parsed_cc else ({new_cc.upper()} if new_cc else set())
            new_ccs = f",{','.join(sorted(all_cc))}," if all_cc else None
            if new_cc != cur_cc or new_ccs != cur_ccs:
                pool_updates.append(
                    (new_cc, new_ccs, cur_rem, cur_tid, cur_tname, cur_tlat, cur_tlon, pid)
                )
                stats["pool_orphan_updated"] += 1

    if pool_updates:
        conn.executemany(
            """UPDATE jobscraper_pool
               SET country_code = ?, country_codes = ?, is_remote = ?,
                   town_id = ?, town_name = ?, town_lat = ?, town_lon = ?
               WHERE id = ?""",
            pool_updates,
        )
    stats["pool_updated"] = len(pool_updates)

    # Step 5: rebuild covering index if country_codes is missing from it
    existing_idx = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_jobscraper_pool_feed_covering'"
    ).fetchone()
    if existing_idx and "country_codes" not in (existing_idx[0] or ""):
        conn.execute("DROP INDEX IF EXISTS idx_jobscraper_pool_feed_covering")
        conn.execute(
            "CREATE INDEX idx_jobscraper_pool_feed_covering "
            "ON jobscraper_pool(delisted_at, content_quality_tier, posted_date, first_seen, "
            "country_code, country_codes, town_id, is_remote, job_category, board_source, company, "
            "company_group, title, parse_status) WHERE delisted_at IS NULL"
        )

    return stats


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--database", required=True, help="Path to the shared SQLite database (e.g. ../data/app.db)"
    )
    parser.add_argument(
        "--backfill-null", action="store_true", help="Fill country_code where it's currently NULL"
    )
    parser.add_argument(
        "--fix-mismatches",
        action="store_true",
        help="Correct country_code where it disagrees with the canonical locations table",
    )
    parser.add_argument(
        "--sync-town-id",
        action="store_true",
        help="Fill town_id from the canonical locations table where jobscraper_pool's copy is NULL",
    )
    parser.add_argument(
        "--full-sync",
        action="store_true",
        help="Repair locations and sync country_code/country_codes/town fields + covering index on jobscraper_pool",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report counts without writing")
    args = parser.parse_args()

    if (
        not args.backfill_null
        and not args.fix_mismatches
        and not args.sync_town_id
        and not args.full_sync
    ):
        parser.error(
            "pass at least one of --backfill-null / --fix-mismatches / --sync-town-id / --full-sync"
        )

    db_path = Path(args.database)
    if not db_path.exists():
        parser.error(f"database not found: {db_path}")

    conn = sqlite3.connect(str(db_path))
    try:
        if args.full_sync:
            stats = full_sync(conn, dry_run=args.dry_run)
            if not args.dry_run:
                conn.commit()
            mode = "[dry-run] " if args.dry_run else ""
            print(f"{mode}--full-sync stats: {stats}")
            return
        if args.backfill_null:
            if args.dry_run:
                n = conn.execute(
                    "SELECT COUNT(*) FROM jobscraper_pool WHERE country_code IS NULL"
                ).fetchone()[0]
                print(f"[dry-run] --backfill-null would check {n} NULL rows")
            else:
                updated = backfill_null(conn)
                conn.commit()
                print(f"--backfill-null: filled country_code on {updated} rows")

        if args.fix_mismatches:
            if args.dry_run:
                n = conn.execute(
                    """SELECT COUNT(*) FROM jobscraper_pool p
                       JOIN locations l ON l.name = p.location
                       WHERE p.country_code IS NOT NULL AND p.country_code != l.country_code"""
                ).fetchone()[0]
                print(f"[dry-run] --fix-mismatches would correct {n} rows")
            else:
                corrected = fix_mismatches(conn)
                conn.commit()
                print(f"--fix-mismatches: corrected {corrected} rows")

        if args.sync_town_id:
            if args.dry_run:
                n = conn.execute(
                    """SELECT COUNT(*) FROM jobscraper_pool p
                       JOIN locations l ON l.name = p.location
                       WHERE p.town_id IS NULL AND l.town_id IS NOT NULL"""
                ).fetchone()[0]
                print(f"[dry-run] --sync-town-id would fill {n} rows")
            else:
                synced = sync_town_id(conn)
                conn.commit()
                print(f"--sync-town-id: filled town_id on {synced} rows")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
