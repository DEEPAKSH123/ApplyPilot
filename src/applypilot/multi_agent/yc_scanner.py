"""Y Combinator India Startup Scanner (`yc-oss/api` -> ATS jobs + Founder Outreach tracker).

Zero-auth, daily-updated feed (`https://yc-oss.github.io/api/companies/hiring.json`):
1. Filters hiring YC startups with India locations (excluding Deepak's current employer, Meesho).
2. Probes each company's exact YC slug (and `boards.csv` match when reliable) against
   Greenhouse (?content=true), Ashby, Lever, and Rippling for live backend openings.
3. Saves matching open jobs into `jobs` (`strategy='yc_<ats>'`) so `auto_pipeline.py`
   automatically fetches JDs, rates Fit /10, and auto-tailors PDFs.
4. Saves all hiring YC India companies into `yc_india_companies` sorted by newest batch
   first, with Work at a Startup / YC links, founder LinkedIn search, and a crisp
   4-line founder cold email template (preserving any user status/notes on re-sync).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sqlite3
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from applypilot.config import DB_PATH
from applypilot.database import store_jobs_deduped
from applypilot.multi_agent.ats_mega_scanner import BOARDS_CACHE_FILE, _fetch_one_board
from applypilot.multi_agent.auto_pipeline import (
    HTTP_HEADERS,
    check_strict_guardrails,
    get_db_conn,
)

log = logging.getLogger(__name__)

YC_HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"
INDIA_TOKENS = (
    "india", "bengaluru", "bangalore", "pune", "hyderabad", "mumbai",
    "gurugram", "gurgaon", "noida", "delhi", "chennai", "kolkata",
)
EXCLUDED_COMPANIES = {"meesho"}  # current employer
VALID_OUTREACH_STATUSES = ("not_contacted", "emailed", "dm_sent", "replied", "interview", "skipped")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_yc_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS yc_india_companies (
            slug TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            batch TEXT DEFAULT '',
            batch_sort INTEGER NOT NULL DEFAULT 0,
            locations TEXT DEFAULT '',
            one_liner TEXT DEFAULT '',
            website TEXT DEFAULT '',
            yc_jobs_url TEXT DEFAULT '',
            founder_search_url TEXT DEFAULT '',
            team_size INTEGER,
            ats_type TEXT DEFAULT '',
            ats_slug TEXT DEFAULT '',
            open_backend_jobs INTEGER NOT NULL DEFAULT 0,
            cold_email_subject TEXT DEFAULT '',
            cold_email_body TEXT DEFAULT '',
            outreach_status TEXT NOT NULL DEFAULT 'not_contacted',
            notes TEXT DEFAULT '',
            synced_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def _parse_batch_sort(batch: str | None) -> int:
    """Convert YC batch strings like 'Winter 2026', 'Summer 2025', 'Fall 2025' to sortable int."""
    b = (batch or "").strip().lower()
    m = re.search(r"(20\d{2}|19\d{2})", b)
    if not m:
        return 0
    year = int(m.group(1))
    season_order = 1
    if "spring" in b:
        season_order = 2
    elif "summer" in b or b.startswith("s"):
        season_order = 3
    elif "fall" in b or "autumn" in b or b.startswith("f"):
        season_order = 4
    elif "winter" in b:
        season_order = 1
    return year * 10 + season_order


def is_india_yc_company(company: dict[str, Any]) -> bool:
    name_l = (company.get("name") or "").strip().lower()
    if name_l in EXCLUDED_COMPANIES:
        return False
    loc_text = f"{company.get('all_locations') or ''}".lower()
    return any(re.search(rf"\b{re.escape(tok)}\b", loc_text) for tok in INDIA_TOKENS)


def build_founder_cold_email(company: dict[str, Any]) -> tuple[str, str]:
    """Generate a short, direct, non-AI-sounding `tldr;` founder cold email (strictly verified facts)."""
    name = (company.get("name") or "your team").strip()
    batch = (company.get("batch") or "YC").strip()
    one_liner = (company.get("one_liner") or "your product").strip().rstrip(".")
    subject = f"backend eng (meesho) — {name} ({batch})"[:85]
    body = (
        f"tldr;\n"
        f"I'm a backend eng at Meesho (~2 yrs, Go/Java/Kafka/Redis). Really like what {name} is building ({one_liner}). "
        f"Want to join a lean team and ship fast — happy to do a 10-min call or build something small to prove it.\n\n"
        f"Hey {name} team,\n\n"
        f"Saw you're hiring on YC ({batch}) — writing directly instead of dropping into a queue.\n\n"
        f"At Meesho I work on Pay Later lending and financial reconciliation: re-architected our Go reconciliation pipeline "
        f"(goroutines + adaptive RPS control) from 50-60h down to 2-3h (~95%), built BNPL/EMI APIs serving 150K+ orders/day, "
        f"and cut onboarding DB lookups by 40% under a 300 ms SLA.\n\n"
        f"Resume PDF attached. Happy to chat if you need someone who owns backend end-to-end.\n\n"
        f"Best,\nDeepak S H | github.com/Deepak-S-H | linkedin.com/in/deepak-s-h-82b772254"
    )
    return subject, body


def _build_founder_search_url(company_name: str) -> str:
    q = urllib.parse.quote(f'"{company_name}" (founder OR co-founder OR CTO OR "engineering lead")')
    return f"https://www.linkedin.com/search/results/people/?keywords={q}"


def _probe_yc_company_ats(
    company: dict[str, Any],
    *,
    boards_by_slug: dict[str, tuple[str, str]] | None = None,
    max_days: int = 14,
) -> tuple[str, str, str, list[dict[str, Any]]]:
    """Probe exact YC slug across Greenhouse/Ashby/Lever/Rippling for live backend jobs."""
    yc_slug = (company.get("slug") or "").strip().lower()
    name = (company.get("name") or yc_slug).strip()
    candidates: list[tuple[str, str]] = []

    if boards_by_slug and yc_slug in boards_by_slug:
        candidates.append(boards_by_slug[yc_slug])

    clean_slug = re.sub(r"[^a-z0-9\-]+", "", yc_slug)
    if clean_slug:
        for ats in ("greenhouse", "ashby", "lever", "rippling"):
            pair = (ats, clean_slug)
            if pair not in candidates:
                candidates.append(pair)

    for ats, slug in candidates[:4]:
        row = {"ats": ats, "slug": slug, "company_name": name}
        _, status, jobs = _fetch_one_board(row, max_days=max_days)
        if status in ("active_match", "live_empty"):
            # Re-tag strategy clearly as yc_<ats>
            yc_jobs = []
            for j in jobs:
                j_copy = dict(j)
                j_copy["strategy"] = f"yc_{ats}"
                ok, _ = check_strict_guardrails(
                    j_copy.get("title"), name, j_copy.get("location"),
                    j_copy.get("application_url") or j_copy.get("url"),
                    j_copy.get("full_description") or "",
                    max_years=4,
                )
                if ok:
                    yc_jobs.append(j_copy)
            return yc_slug, ats, slug, yc_jobs

    return yc_slug, "", "", []


def _load_boards_exact_slug_map() -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    if not BOARDS_CACHE_FILE.is_file():
        return out
    supported = ("greenhouse", "ashby", "lever", "smartrecruiters", "rippling", "workable")
    try:
        with BOARDS_CACHE_FILE.open("r", encoding="utf-8", errors="replace", newline="") as f:
            for r in csv.DictReader(f):
                ats = (r.get("ats") or "").strip().lower()
                slug = (r.get("slug") or "").strip()
                if ats in supported and slug:
                    out[slug.lower()] = (ats, slug)
    except Exception:
        pass
    return out


def save_yc_companies(
    conn: sqlite3.Connection,
    companies: list[dict[str, Any]],
    ats_results: dict[str, tuple[str, str, list[dict[str, Any]]]] | None = None,
) -> dict[str, int]:
    """Upsert India hiring YC startups preserving user `outreach_status` & `notes`."""
    ensure_yc_schema(conn)
    now_iso = _utc_now_iso()
    stored = 0
    jobs_inserted = 0
    boards_found = 0

    for c in companies:
        slug = (c.get("slug") or "").strip().lower()
        name = (c.get("name") or slug).strip()
        if not slug or not name:
            continue
        batch = (c.get("batch") or "").strip()
        locs = (c.get("all_locations") or "").strip()
        one_liner = (c.get("one_liner") or "").strip()
        website = (c.get("website") or "").strip()
        yc_url = (c.get("url") or f"https://www.ycombinator.com/companies/{slug}").rstrip("/") + "/jobs"
        team_size = c.get("team_size")
        try:
            team_size = int(team_size) if team_size is not None else None
        except (TypeError, ValueError):
            team_size = None

        ats_type, ats_slug, yc_jobs = (ats_results or {}).get(slug, ("", "", []))
        if ats_type:
            boards_found += 1

        subj, body = build_founder_cold_email(c)
        conn.execute(
            """
            INSERT INTO yc_india_companies (
                slug, name, batch, batch_sort, locations, one_liner, website,
                yc_jobs_url, founder_search_url, team_size, ats_type, ats_slug,
                open_backend_jobs, cold_email_subject, cold_email_body,
                outreach_status, notes, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'not_contacted', '', ?)
            ON CONFLICT(slug) DO UPDATE SET
                name = excluded.name,
                batch = excluded.batch,
                batch_sort = excluded.batch_sort,
                locations = excluded.locations,
                one_liner = excluded.one_liner,
                website = excluded.website,
                yc_jobs_url = excluded.yc_jobs_url,
                founder_search_url = excluded.founder_search_url,
                team_size = excluded.team_size,
                ats_type = CASE WHEN excluded.ats_type != '' THEN excluded.ats_type ELSE yc_india_companies.ats_type END,
                ats_slug = CASE WHEN excluded.ats_slug != '' THEN excluded.ats_slug ELSE yc_india_companies.ats_slug END,
                open_backend_jobs = excluded.open_backend_jobs,
                cold_email_subject = excluded.cold_email_subject,
                cold_email_body = excluded.cold_email_body,
                synced_at = excluded.synced_at
            """,
            (
                slug, name, batch, _parse_batch_sort(batch), locs, one_liner, website,
                yc_url, _build_founder_search_url(name), team_size, ats_type, ats_slug,
                len(yc_jobs), subj, body, now_iso,
            ),
        )
        stored += 1

        has_jobs = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
        if has_jobs and yc_jobs:
            for job in yc_jobs:
                n, _, _ = store_jobs_deduped(conn, [job], job["site"], job["strategy"])
                jobs_inserted += n

    conn.commit()
    return {"companies_saved": stored, "ats_boards_found": boards_found, "new_jobs": jobs_inserted}


def run_yc_india_scan(
    *,
    db_path: Path | str | None = None,
    probe_ats: bool = True,
    max_days: int = 14,
    workers: int = 10,
) -> dict[str, Any]:
    """Fetch `yc-oss/api/companies/hiring.json`, filter India, probe ATS boards, persist."""
    try:
        r = httpx.get(YC_HIRING_URL, headers=HTTP_HEADERS, timeout=20.0, follow_redirects=True)
        if r.status_code != 200:
            return {"status": "error", "message": f"yc-oss HTTP {r.status_code}", "companies": 0, "new": 0, "found": 0}
        all_hiring = r.json()
        if not isinstance(all_hiring, list):
            return {"status": "error", "message": "Unexpected yc-oss payload", "companies": 0, "new": 0, "found": 0}
    except Exception as exc:
        return {"status": "error", "message": str(exc)[:180], "companies": 0, "new": 0, "found": 0}

    india_cos = [c for c in all_hiring if isinstance(c, dict) and is_india_yc_company(c)]
    india_cos.sort(key=lambda c: (-_parse_batch_sort(c.get("batch")), -(int(c.get("team_size") or 0))))

    ats_results: dict[str, tuple[str, str, list[dict[str, Any]]]] = {}
    total_found_jobs = 0
    if probe_ats and india_cos:
        boards_map = _load_boards_exact_slug_map()
        with ThreadPoolExecutor(max_workers=max(1, min(workers, 12))) as pool:
            futs = [
                pool.submit(_probe_yc_company_ats, c, boards_by_slug=boards_map, max_days=max_days)
                for c in india_cos
            ]
            for f in as_completed(futs):
                yc_slug, ats_type, ats_slug, jobs = f.result()
                ats_results[yc_slug] = (ats_type, ats_slug, jobs)
                total_found_jobs += len(jobs)

    conn = get_db_conn(db_path or DB_PATH)
    try:
        stats = save_yc_companies(conn, india_cos, ats_results)
    finally:
        conn.close()

    return {
        "status": "ok",
        "total_yc_hiring": len(all_hiring),
        "india_yc_hiring": len(india_cos),
        "found": total_found_jobs,
        "new": stats["new_jobs"],
        **stats,
    }


def list_yc_companies(
    db_path: Path | str | None = None,
    *,
    status_filter: str = "",
    query: str = "",
) -> dict[str, Any]:
    conn = get_db_conn(db_path or DB_PATH)
    try:
        ensure_yc_schema(conn)
        clauses = ["1=1"]
        params: list[Any] = []
        if status_filter.strip() and status_filter in VALID_OUTREACH_STATUSES:
            clauses.append("outreach_status = ?")
            params.append(status_filter.strip())
        if query.strip():
            like = f"%{query.strip().lower()}%"
            clauses.append("(lower(name) LIKE ? OR lower(one_liner) LIKE ? OR lower(batch) LIKE ? OR lower(locations) LIKE ?)")
            params.extend([like, like, like, like])

        rows = conn.execute(
            f"""
            SELECT * FROM yc_india_companies
            WHERE {' AND '.join(clauses)}
            ORDER BY
                CASE WHEN open_backend_jobs > 0 THEN 0 ELSE 1 END,
                batch_sort DESC,
                name ASC
            """,
            params,
        ).fetchall()
        counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN ats_type != '' THEN 1 ELSE 0 END) AS with_ats,
                SUM(CASE WHEN open_backend_jobs > 0 THEN 1 ELSE 0 END) AS with_open_jobs,
                SUM(CASE WHEN outreach_status IN ('emailed', 'dm_sent', 'replied', 'interview') THEN 1 ELSE 0 END) AS contacted
            FROM yc_india_companies
            """
        ).fetchone()
    finally:
        conn.close()

    return {
        "summary": {
            "total": int(counts["total"] or 0),
            "with_ats": int(counts["with_ats"] or 0),
            "with_open_jobs": int(counts["with_open_jobs"] or 0),
            "contacted": int(counts["contacted"] or 0),
        },
        "items": [dict(r) for r in rows],
    }


def update_yc_outreach(
    slug: str,
    *,
    outreach_status: str | None = None,
    notes: str | None = None,
    db_path: Path | str | None = None,
) -> bool:
    if outreach_status is not None and outreach_status not in VALID_OUTREACH_STATUSES:
        raise ValueError(f"Invalid outreach_status: {outreach_status}")
    conn = get_db_conn(db_path or DB_PATH)
    try:
        ensure_yc_schema(conn)
        updates = []
        params: list[Any] = []
        if outreach_status is not None:
            updates.append("outreach_status = ?")
            params.append(outreach_status)
        if notes is not None:
            updates.append("notes = ?")
            params.append(notes)
        if not updates:
            return False
        params.append(slug.strip().lower())
        cur = conn.execute(
            f"UPDATE yc_india_companies SET {', '.join(updates)} WHERE slug = ?",
            params,
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan hiring YC startups in India via yc-oss/api")
    parser.add_argument("--no-ats", action="store_true")
    parser.add_argument("--days", type=int, default=14)
    args = parser.parse_args(argv)

    res = run_yc_india_scan(probe_ats=not args.no_ats, max_days=args.days)
    print(json.dumps(res, indent=2))
    return 0 if res.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
