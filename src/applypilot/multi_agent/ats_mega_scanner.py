"""Open-source-grade Multi-ATS & Hidden-Job Collector (zero browser, zero auth).

Mirrors how Hiring.cafe / Simplify / open-jobs discover low-competition jobs:
1. Pulls & caches `storesignalhq/ats-job-boards` (`boards.csv`, 30,000+ boards)
   across Greenhouse (?content=true), Ashby, Lever, SmartRecruiters, Rippling,
   and Workable.
2. Uses `ats_board_health.json` for incremental diffing:
   - Skips `dead_404` boards for 7 days
   - Always scans Tier-1 / India-priority + previously active matching boards first
   - Rotates through unprobed high-open-job boards each run so coverage keeps growing
3. Also pulls free JSON hidden-job feeds:
   - `HN Who's Hiring` (Algolia API — direct founder posts & low competition)
   - `Remotive` & `Working Nomads` (reusing `applypilot.discovery.remote_boards`)
"""

from __future__ import annotations

import csv
import html as html_lib
import io
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from applypilot.config import CONFIG_DIR, DB_PATH
from applypilot.database import store_jobs_deduped
from applypilot.multi_agent.auto_pipeline import (
    HTTP_HEADERS,
    check_strict_guardrails,
    get_db_conn,
    strip_html_clean,
)
from applypilot.multi_agent.contracts import (
    MULTI_AGENT_DIR,
    atomic_write_json,
    ensure_multi_agent_dirs,
    load_json_safe,
)

log = logging.getLogger(__name__)

BOARDS_CSV_URL = "https://raw.githubusercontent.com/storesignalhq/ats-job-boards/main/boards.csv"
BOARDS_CACHE_FILE = MULTI_AGENT_DIR / "ats_boards_cache.csv"
BOARD_HEALTH_FILE = MULTI_AGENT_DIR / "ats_board_health.json"
SUPPORTED_ATS = ("greenhouse", "ashby", "lever", "smartrecruiters", "rippling", "workable")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_within_days(raw_dt: str | int | None, max_days: int) -> bool:
    if raw_dt is None or raw_dt == "":
        return True  # allow feeds without timestamps (e.g. Rippling list)
    cutoff = _utc_now() - timedelta(days=max_days)
    try:
        if isinstance(raw_dt, (int, float)):
            # Lever uses epoch milliseconds
            ts = raw_dt / 1000.0 if raw_dt > 1e11 else float(raw_dt)
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            return dt >= cutoff
        text = str(raw_dt).strip()
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt >= cutoff
    except Exception:
        return True


def _load_priority_names() -> set[str]:
    names = {
        "razorpay", "groww", "cred", "meesho", "swiggy", "zomato", "phonepe", "zepto",
        "flipkart", "cashfree", "juspay", "zerodha", "slice", "jupiter", "navi", "payu",
        "zeta", "setu", "upstox", "dream11", "sharechat", "urbancompany", "porter",
        "stripe", "databricks", "rubrik", "gitlab", "coinbase", "cloudflare", "mongodb",
        "datadog", "airbnb", "elastic", "twilio", "okta", "figma", "reddit", "pinterest",
        "postman", "rippling", "moengage", "clevertap", "confluent", "snowflake",
        "cohesity", "nutanix", "chargebee", "hevodata", "sprinto", "hasura", "tekion",
        "whatfix", "lambdatest", "browserstack", "freshworks", "sarvam", "agoda", "atlassian",
        "uber", "notion", "anthropic", "openai", "perplexity", "vercel", "supabase",
        "linear", "planetscale", "temporal", "clickhouse", "pinecone", "scale", "ramp",
        "plaid", "brex", "glean", "modal", "sentry", "posthog", "grafana", "fly",
    }
    emp_yaml = CONFIG_DIR / "employers.yaml"
    if emp_yaml.is_file():
        try:
            import yaml
            data = yaml.safe_load(emp_yaml.read_text(encoding="utf-8")) or {}
            for item in data.get("tier_1") or []:
                slug = re.sub(r"[^a-z0-9]+", "", str(item).lower())
                if len(slug) >= 3:
                    names.add(slug)
        except Exception:
            pass
    # Include curated Huntr Hidden Job Market (non-LinkedIn) direct ATS employers
    huntr_file = MULTI_AGENT_DIR / "huntr_hidden_market.json"
    if huntr_file.is_file():
        try:
            import json
            hd = json.loads(huntr_file.read_text(encoding="utf-8"))
            for item in hd.get("curated_employers") or []:
                slug = re.sub(r"[^a-z0-9]+", "", str(item.get("employer") or "").lower())
                if len(slug) >= 3:
                    names.add(slug)
        except Exception:
            pass
    return names


def ensure_boards_cache(max_age_days: int = 7) -> list[dict[str, str]]:
    """Download/cache `storesignalhq/ats-job-boards/boards.csv` cleanly."""
    ensure_multi_agent_dirs()
    should_fetch = not BOARDS_CACHE_FILE.is_file()
    if not should_fetch:
        age_sec = time.time() - BOARDS_CACHE_FILE.stat().st_mtime
        if age_sec > max_age_days * 86400:
            should_fetch = True

    if should_fetch:
        try:
            r = httpx.get(BOARDS_CSV_URL, headers=HTTP_HEADERS, timeout=25.0, follow_redirects=True)
            if r.status_code == 200 and len(r.content) > 100_000:
                tmp = BOARDS_CACHE_FILE.with_suffix(".csv.tmp")
                tmp.write_bytes(r.content)
                tmp.replace(BOARDS_CACHE_FILE)
        except Exception as exc:
            log.warning("Could not refresh ATS boards CSV (%s); using cache if present.", exc)

    if not BOARDS_CACHE_FILE.is_file():
        return []

    rows: list[dict[str, str]] = []
    with BOARDS_CACHE_FILE.open("r", encoding="utf-8", errors="replace", newline="") as f:
        for row in csv.DictReader(f):
            ats = (row.get("ats") or "").strip().lower()
            slug = (row.get("slug") or "").strip()
            if ats in SUPPORTED_ATS and slug:
                rows.append(row)
    return rows


def _select_boards(
    all_boards: list[dict[str, str]],
    health: dict[str, dict[str, Any]],
    *,
    max_boards: int = 220,
) -> list[dict[str, str]]:
    priority_names = _load_priority_names()
    now_ts = time.time()

    tier_active: list[dict[str, str]] = []
    tier_priority: list[dict[str, str]] = []
    tier_unprobed: list[dict[str, str]] = []
    tier_stale: list[dict[str, str]] = []

    for row in all_boards:
        ats = row["ats"].strip().lower()
        slug = row["slug"].strip()
        key = f"{ats}:{slug.lower()}"
        h = health.get(key)
        status = (h or {}).get("status", "")
        checked_at = float((h or {}).get("ts") or 0)

        # Skip dead 404 boards for 7 days
        if status == "dead_404" and (now_ts - checked_at) < 7 * 86400:
            continue

        comp_norm = re.sub(r"[^a-z0-9]+", "", (row.get("company_name") or slug).lower())
        slug_norm = re.sub(r"[^a-z0-9]+", "", slug.lower())

        if status == "active_match":
            tier_active.append(row)
        elif any(p == slug_norm or p == comp_norm or (len(p) >= 5 and p in comp_norm) for p in priority_names):
            if not h or (now_ts - checked_at) > 6 * 3600:
                tier_priority.append(row)
        elif not h:
            tier_unprobed.append(row)
        elif (now_ts - checked_at) > 3 * 86400:
            tier_stale.append(row)

    def _open_jobs(r: dict[str, str]) -> int:
        try:
            return int(r.get("open_jobs") or 0)
        except ValueError:
            return 0

    tier_priority.sort(key=_open_jobs, reverse=True)
    tier_unprobed.sort(key=_open_jobs, reverse=True)
    tier_stale.sort(key=_open_jobs, reverse=True)

    # Always include active + priority, fill remaining budget with rotating unprobed/stale
    selected: list[dict[str, str]] = []
    seen: set[str] = set()
    for bucket in (tier_active, tier_priority, tier_unprobed, tier_stale):
        for r in bucket:
            key = f"{r['ats'].lower()}:{r['slug'].lower()}"
            if key in seen:
                continue
            seen.add(key)
            selected.append(r)
            if len(selected) >= max_boards:
                return selected
    return selected


def _fetch_one_board(row: dict[str, str], max_days: int = 7) -> tuple[str, str, list[dict[str, Any]]]:
    ats = row["ats"].strip().lower()
    slug = row["slug"].strip()
    key = f"{ats}:{slug.lower()}"
    comp_fallback = (row.get("company_name") or slug).strip()
    matched: list[dict[str, Any]] = []

    try:
        with httpx.Client(headers=HTTP_HEADERS, timeout=7.5, follow_redirects=True) as client:
            if ats == "greenhouse":
                url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
                r = client.get(url)
                if r.status_code == 404:
                    return key, "dead_404", []
                if r.status_code != 200:
                    return key, "err", []
                for j in (r.json().get("jobs") or []):
                    if not _is_within_days(j.get("updated_at") or j.get("first_published"), max_days):
                        continue
                    title = (j.get("title") or "").strip()
                    loc_obj = j.get("location") or {}
                    loc = loc_obj.get("name", "") if isinstance(loc_obj, dict) else str(loc_obj)
                    apply_url = (j.get("absolute_url") or "").strip()
                    desc = strip_html_clean(j.get("content") or "")
                    ok, _ = check_strict_guardrails(title, comp_fallback, loc, apply_url, desc, max_years=4)
                    if ok:
                        matched.append({
                            "title": title,
                            "site": comp_fallback,
                            "location": loc,
                            "url": apply_url,
                            "application_url": apply_url,
                            "full_description": desc[:12000] if desc else None,
                            "description": desc[:500] if desc else title,
                            "strategy": "greenhouse_mega",
                            "date_posted": str(j.get("updated_at") or j.get("first_published") or "")[:10] or None,
                        })

            elif ats == "ashby":
                url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
                r = client.get(url)
                if r.status_code == 404:
                    return key, "dead_404", []
                if r.status_code != 200:
                    return key, "err", []
                for j in (r.json().get("jobs") or []):
                    if j.get("isListed") is False:
                        continue
                    if not _is_within_days(j.get("publishedAt"), max_days):
                        continue
                    title = (j.get("title") or "").strip()
                    loc = str(j.get("location") or "")
                    if j.get("isRemote") and "remote" not in loc.lower():
                        loc = f"{loc} (Remote)".strip()
                    apply_url = (j.get("jobUrl") or j.get("applyUrl") or "").strip()
                    desc = (j.get("descriptionPlain") or strip_html_clean(j.get("descriptionHtml") or "")).strip()
                    ok, _ = check_strict_guardrails(title, comp_fallback, loc, apply_url, desc, max_years=4)
                    if ok:
                        matched.append({
                            "title": title,
                            "site": comp_fallback,
                            "location": loc,
                            "url": apply_url,
                            "application_url": apply_url,
                            "full_description": desc[:12000] if desc else None,
                            "description": desc[:500] if desc else title,
                            "strategy": "ashby_mega",
                            "date_posted": str(j.get("publishedAt") or "")[:10] or None,
                        })

            elif ats == "lever":
                url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
                r = client.get(url)
                if r.status_code == 404:
                    r = client.get(f"https://api.eu.lever.co/v0/postings/{slug}?mode=json")
                if r.status_code == 404:
                    return key, "dead_404", []
                if r.status_code != 200 or not isinstance(r.json(), list):
                    return key, "err", []
                for j in r.json():
                    if not _is_within_days(j.get("createdAt"), max_days):
                        continue
                    title = (j.get("text") or "").strip()
                    cats = j.get("categories") or {}
                    loc = str(cats.get("location") or j.get("workplaceType") or "")
                    apply_url = (j.get("hostedUrl") or j.get("applyUrl") or "").strip()
                    parts = [j.get("descriptionPlain") or strip_html_clean(j.get("description") or "")]
                    for lst in (j.get("lists") or []):
                        parts.append(str(lst.get("text") or ""))
                        parts.append(strip_html_clean(str(lst.get("content") or "")))
                    desc = "\n\n".join(p for p in parts if p).strip()
                    ok, _ = check_strict_guardrails(title, comp_fallback, loc, apply_url, desc, max_years=4)
                    if ok:
                        matched.append({
                            "title": title,
                            "site": comp_fallback,
                            "location": loc,
                            "url": apply_url,
                            "application_url": apply_url,
                            "full_description": desc[:12000] if desc else None,
                            "description": desc[:500] if desc else title,
                            "strategy": "lever_mega",
                        })

            elif ats == "smartrecruiters":
                url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100"
                r = client.get(url)
                if r.status_code == 404:
                    return key, "dead_404", []
                if r.status_code != 200:
                    return key, "err", []
                for j in (r.json().get("content") or []):
                    if not _is_within_days(j.get("releasedDate"), max_days):
                        continue
                    title = (j.get("name") or "").strip()
                    lo = j.get("location") or {}
                    loc = ", ".join(x for x in (lo.get("city"), lo.get("region"), lo.get("country")) if x)
                    if lo.get("remote"):
                        loc = f"{loc} (Remote)".strip()
                    jid = j.get("id") or ""
                    apply_url = f"https://jobs.smartrecruiters.com/{slug}/{jid}" if jid else ""
                    comp_name = ((j.get("company") or {}).get("name") or comp_fallback).strip()
                    ok, _ = check_strict_guardrails(title, comp_name, loc, apply_url, "", max_years=4)
                    if ok:
                        matched.append({
                            "title": title,
                            "site": comp_name,
                            "location": loc,
                            "url": apply_url,
                            "application_url": apply_url,
                            "full_description": None,
                            "description": title,
                            "strategy": "smartrecruiters_mega",
                            "date_posted": str(j.get("releasedDate") or "")[:10] or None,
                        })

            elif ats == "rippling":
                url = f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs"
                r = client.get(url)
                if r.status_code == 404:
                    return key, "dead_404", []
                if r.status_code != 200 or not isinstance(r.json(), list):
                    return key, "err", []
                for j in r.json():
                    title = (j.get("name") or "").strip()
                    wl = j.get("workLocation") or {}
                    loc = str(wl.get("label") or "") if isinstance(wl, dict) else str(wl)
                    apply_url = (j.get("url") or "").strip()
                    ok, _ = check_strict_guardrails(title, comp_fallback, loc, apply_url, "", max_years=4)
                    if ok:
                        matched.append({
                            "title": title,
                            "site": comp_fallback,
                            "location": loc,
                            "url": apply_url,
                            "application_url": apply_url,
                            "full_description": None,
                            "description": title,
                            "strategy": "rippling_mega",
                        })

            elif ats == "workable":
                url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}"
                r = client.get(url)
                if r.status_code == 404:
                    return key, "dead_404", []
                if r.status_code != 200:
                    return key, "err", []
                body = r.json()
                comp_name = (body.get("name") or comp_fallback).strip()
                for j in (body.get("jobs") or []):
                    if not _is_within_days(j.get("published_on") or j.get("created_at"), max_days):
                        continue
                    title = (j.get("title") or "").strip()
                    loc = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
                    if j.get("telecommuting"):
                        loc = f"{loc} (Remote)".strip()
                    apply_url = (j.get("application_url") or j.get("url") or j.get("shortlink") or "").strip()
                    ok, _ = check_strict_guardrails(title, comp_name, loc, apply_url, "", max_years=4)
                    if ok:
                        matched.append({
                            "title": title,
                            "site": comp_name,
                            "location": loc,
                            "url": apply_url,
                            "application_url": apply_url,
                            "full_description": None,
                            "description": title,
                            "strategy": "workable_mega",
                            "date_posted": str(j.get("published_on") or "")[:10] or None,
                        })
    except Exception:
        return key, "err", []

    return key, ("active_match" if matched else "live_empty"), matched


def run_mega_ats_discovery(
    *,
    db_path: Path | str | None = None,
    max_boards: int = 200,
    workers: int = 12,
    max_days: int = 7,
) -> dict[str, Any]:
    """Scan up to `max_boards` verified ATS boards from `storesignalhq/ats-job-boards`."""
    all_boards = ensure_boards_cache(max_age_days=7)
    if not all_boards:
        return {"boards_scanned": 0, "found": 0, "new": 0, "dead_404": 0}

    health: dict[str, dict[str, Any]] = load_json_safe(BOARD_HEALTH_FILE, {}) or {}
    selected = _select_boards(all_boards, health, max_boards=max_boards)

    all_jobs: list[dict[str, Any]] = []
    dead_count = 0
    active_count = 0
    now_ts = time.time()

    with ThreadPoolExecutor(max_workers=max(1, min(workers, 16))) as pool:
        futures = [pool.submit(_fetch_one_board, row, max_days) for row in selected]
        for f in as_completed(futures):
            key, status, jobs = f.result()
            health[key] = {"status": status, "ts": now_ts, "matches": len(jobs)}
            if status == "dead_404":
                dead_count += 1
            elif status == "active_match":
                active_count += 1
                all_jobs.extend(jobs)

    atomic_write_json(BOARD_HEALTH_FILE, health)

    new_count = 0
    if all_jobs:
        conn = get_db_conn(db_path or DB_PATH)
        try:
            for job in all_jobs:
                n, _, _ = store_jobs_deduped(conn, [job], job["site"], job["strategy"])
                new_count += n
        finally:
            conn.close()

    return {
        "boards_catalog_size": len(all_boards),
        "boards_scanned": len(selected),
        "active_boards": active_count,
        "dead_404": dead_count,
        "found": len(all_jobs),
        "new": new_count,
    }


def scan_hn_whos_hiring(
    *,
    db_path: Path | str | None = None,
    max_comments: int = 180,
) -> dict[str, Any]:
    """Fetch India / worldwide-remote backend roles from latest `Ask HN: Who is hiring?` via Algolia API."""
    found_jobs: list[dict[str, Any]] = []
    try:
        with httpx.Client(headers=HTTP_HEADERS, timeout=12.0, follow_redirects=True) as client:
            sr = client.get(
                "https://hn.algolia.com/api/v1/search_by_date?query=%22Who%20is%20hiring%22&tags=story,author_whoishiring&hitsPerPage=1"
            )
            hits = (sr.json() if sr.status_code == 200 else {}).get("hits") or []
            if not hits:
                return {"found": 0, "new": 0, "story": ""}
            story = hits[0]
            story_id = story["objectID"]
            story_title = story.get("title") or ""

            cr = client.get(
                f"https://hn.algolia.com/api/v1/search?tags=comment,story_{story_id}&hitsPerPage={max_comments}"
            )
            comments = (cr.json() if cr.status_code == 200 else {}).get("hits") or []
    except Exception as exc:
        log.warning("HN Who's Hiring error: %s", exc)
        return {"found": 0, "new": 0, "error": str(exc)[:180]}

    for c in comments:
        raw = c.get("comment_text") or ""
        text = strip_html_clean(html_lib.unescape(raw))
        if len(text) < 80:
            continue
        first_line = text.splitlines()[0].strip()
        if "|" not in first_line:
            continue
        parts = [p.strip() for p in first_line.split("|")]
        company = parts[0][:45]
        loc_hint = " ".join(parts[1:])
        tl = text.lower()

        # Keep only India or explicit worldwide/anywhere remote backend posts
        is_geo_ok = any(k in loc_hint.lower() for k in ("india", "bengaluru", "bangalore", "pune", "hyderabad", "worldwide", "anywhere", "global"))
        if not is_geo_ok:
            continue
        is_backend_ok = any(k in tl for k in ("backend", "go ", "golang", "java", "distributed", "software engineer", "full stack", "fullstack", "ai engineer"))
        if not is_backend_ok:
            continue

        # Grab first direct URL in post, else HN comment URL
        m_url = re.search(r"https?://[^\s<>\")]+", raw)
        target_url = m_url.group(0).rstrip(".,;)") if m_url else f"https://news.ycombinator.com/item?id={c.get('objectID')}"
        title = next((p for p in parts[1:] if any(w in p.lower() for w in ("engineer", "developer", "backend", "sde", "full stack"))), "Backend Software Engineer")[:90]
        m_email = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)

        ok, _ = check_strict_guardrails(title, company, loc_hint[:80], target_url, text, max_years=4)
        if not ok:
            continue
        found_jobs.append({
            "title": title,
            "site": company,
            "location": loc_hint[:80],
            "url": target_url,
            "application_url": target_url,
            "full_description": text[:10000],
            "description": text[:500],
            "recruiter_email": m_email.group(0) if m_email else None,
            "strategy": "hn_whos_hiring",
            "date_posted": str(c.get("created_at") or "")[:10] or None,
        })

    new_count = 0
    if found_jobs:
        conn = get_db_conn(db_path or DB_PATH)
        try:
            for job in found_jobs:
                n, _, _ = store_jobs_deduped(conn, [job], job["site"], job["strategy"])
                new_count += n
        finally:
            conn.close()

    return {"story": story_title, "found": len(found_jobs), "new": new_count}


def scan_remote_json_feeds(*, db_path: Path | str | None = None, max_days: int = 7) -> dict[str, Any]:
    """Pull free JSON remote feeds (Remotive & Working Nomads) with strict India/worldwide guardrails."""
    from applypilot.discovery.remote_boards import scrape_remotive, scrape_working_nomads

    raw_jobs: list[dict[str, Any]] = []
    raw_jobs.extend(scrape_remotive(["India", "Worldwide", "Anywhere"], [], max_days_old=max_days))
    raw_jobs.extend(scrape_working_nomads(["India", "Worldwide", "Anywhere"], [], max_days_old=max_days))

    clean_jobs = []
    for j in raw_jobs:
        ok, _ = check_strict_guardrails(
            j.get("title"), j.get("site"), j.get("location"),
            j.get("application_url") or j.get("url"),
            j.get("full_description") or "",
            max_years=4,
        )
        if ok:
            clean_jobs.append(j)

    new_count = 0
    if clean_jobs:
        conn = get_db_conn(db_path or DB_PATH)
        try:
            for job in clean_jobs:
                n, _, _ = store_jobs_deduped(conn, [job], job["site"], job["strategy"])
                new_count += n
        finally:
            conn.close()

    return {"found": len(clean_jobs), "new": new_count}
