"""Direct ATS Job Discovery: Greenhouse, Lever, SmartRecruiters, Ashby boards.

Directly queries official public job board APIs for verified employers.
Zero browser automation, pure HTTP/JSON.
"""

import html
import logging
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
import httpx

from applypilot import config
from applypilot.config import CONFIG_DIR
from applypilot.database import get_connection, init_db, store_jobs_deduped
from applypilot.discovery.workday import _location_ok, _posted_within_days, _title_ok, strip_html
from applypilot.networking.linkedin import check_experience_exceeds, is_company_excluded

log = logging.getLogger(__name__)

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


# ── Load ATS Employers ───────────────────────────────────────────────────

def load_ats_employers() -> dict:
    """Load employers using direct ATS boards (Greenhouse, Lever, SmartRecruiters, Ashby)."""
    import yaml
    path = CONFIG_DIR / "employers.yaml"
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    employers = data.get("employers", {})
    return {k: v for k, v in employers.items() if v.get("ats") in ("greenhouse", "lever", "smartrecruiters", "ashby")}


# ── Individual ATS Fetchers ───────────────────────────────────────────────

def _scrape_greenhouse(employer_key: str, emp: dict, accept_locs: list[str], reject_locs: list[str],
                        max_days_old: int, exclude_titles: list[str]) -> list[dict]:
    """Fetch and filter jobs from a Greenhouse board (bulk content in 1 call)."""
    slug = emp.get("slug")
    name = emp.get("name", employer_key)
    is_exc, _ = is_company_excluded(name)
    if is_exc or is_company_excluded(slug)[0]:
        return []
    api_url = emp.get("api_url") or f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    if "content=true" not in api_url:
        api_url += ("&" if "?" in api_url else "?") + "content=true"

    try:
        with httpx.Client(headers=HEADERS, timeout=6) as client:
            r = client.get(api_url)
        if r.status_code != 200:
            log.warning("Greenhouse [%s] HTTP %d", name, r.status_code)
            return []
        data = r.json()
        raw_jobs = data.get("jobs", [])
    except Exception as e:
        log.error("Greenhouse [%s] error: %s", name, e)
        return []

    matched = []
    for j in raw_jobs:
        if j.get("isListed") is False:
            continue
        title = j.get("title", "")
        if not _title_ok(title, exclude_titles):
            continue

        loc_obj = j.get("location", {})
        loc = loc_obj.get("name", "") if isinstance(loc_obj, dict) else str(loc_obj)
        if not _location_ok(loc, accept_locs, reject_locs):
            continue

        updated = j.get("updated_at") or j.get("first_published")
        if max_days_old > 0 and not _posted_within_days(updated, max_days_old):
            continue

        apply_url = j.get("absolute_url", "")
        raw_content = j.get("content", "")
        if raw_content:
            raw_content = html.unescape(raw_content)
            full_desc = strip_html(raw_content)
        else:
            full_desc = ""

        is_over_exp, exp_reason = check_experience_exceeds(f"{title} {full_desc}", max_years=3)
        if is_over_exp:
            continue

        matched.append({
            "title": title,
            "site": name,
            "location": loc,
            "url": apply_url,
            "application_url": apply_url,
            "full_description": full_desc if full_desc else None,
            "description": full_desc[:500] if full_desc else title,
            "strategy": "greenhouse_api",
        })

    return matched


def _scrape_lever(employer_key: str, emp: dict, accept_locs: list[str], reject_locs: list[str],
                  max_days_old: int, exclude_titles: list[str]) -> list[dict]:
    """Fetch and filter jobs from a Lever board (bulk content in 1 call)."""
    slug = emp.get("slug")
    name = emp.get("name", employer_key)
    is_exc, _ = is_company_excluded(name)
    if is_exc or is_company_excluded(slug)[0]:
        return []
    api_url = emp.get("api_url") or f"https://api.lever.co/v0/postings/{slug}?mode=json"

    try:
        with httpx.Client(headers=HEADERS, timeout=6) as client:
            r = client.get(api_url)
            if r.status_code == 404:
                eu_url = f"https://api.eu.lever.co/v0/postings/{slug}?mode=json"
                r = client.get(eu_url)
        if r.status_code != 200:
            log.warning("Lever [%s] HTTP %d", name, r.status_code)
            return []
        raw_jobs = r.json()
        if not isinstance(raw_jobs, list):
            return []
    except Exception as e:
        log.error("Lever [%s] error: %s", name, e)
        return []

    matched = []
    for j in raw_jobs:
        title = j.get("text", "")
        if not _title_ok(title, exclude_titles):
            continue

        cats = j.get("categories", {})
        loc = cats.get("location", "") or (cats.get("allLocations", [""])[0] if isinstance(cats.get("allLocations"), list) and cats.get("allLocations") else "")
        if not _location_ok(loc, accept_locs, reject_locs):
            continue

        created_ms = j.get("createdAt")
        if created_ms and max_days_old > 0:
            days = (time.time() - (created_ms / 1000)) / 86400
            if days > max_days_old:
                continue

        apply_url = j.get("hostedUrl", "")
        desc = j.get("descriptionPlain", "") or strip_html(j.get("description", ""))

        is_over_exp, exp_reason = check_experience_exceeds(f"{title} {desc}", max_years=3)
        if is_over_exp:
            continue

        matched.append({
            "title": title,
            "site": name,
            "location": loc,
            "url": apply_url,
            "application_url": apply_url,
            "full_description": desc if desc else None,
            "description": desc[:500] if desc else title,
            "strategy": "lever_api",
        })

    return matched


def _scrape_smartrecruiters(employer_key: str, emp: dict, accept_locs: list[str], reject_locs: list[str],
                            max_days_old: int, exclude_titles: list[str]) -> list[dict]:
    """Fetch and filter jobs from a SmartRecruiters board."""
    slug = emp.get("slug")
    name = emp.get("name", employer_key)
    is_exc, _ = is_company_excluded(name)
    if is_exc or is_company_excluded(slug)[0]:
        return []
    api_url = emp.get("api_url") or f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"

    try:
        with httpx.Client(headers=HEADERS, timeout=6) as client:
            r = client.get(api_url)
        if r.status_code != 200:
            log.warning("SmartRecruiters [%s] HTTP %d", name, r.status_code)
            return []
        raw_jobs = r.json().get("content", [])
    except Exception as e:
        log.error("SmartRecruiters [%s] error: %s", name, e)
        return []

    matched = []
    for j in raw_jobs:
        title = j.get("name", "")
        if not _title_ok(title, exclude_titles):
            continue

        loc_obj = j.get("location", {})
        city = loc_obj.get("city", "")
        country = loc_obj.get("country", "")
        loc = f"{city}, {country}".strip(", ")
        if not _location_ok(loc, accept_locs, reject_locs):
            continue

        released = j.get("releasedDate")
        if max_days_old > 0 and not _posted_within_days(released, max_days_old):
            continue

        job_id = j.get("id")
        apply_url = f"https://jobs.smartrecruiters.com/{slug}/{job_id}"

        matched.append({
            "title": title,
            "site": name,
            "location": loc,
            "url": apply_url,
            "application_url": apply_url,
            "full_description": None,
            "description": title,
            "strategy": "smartrecruiters_api",
        })

    return matched


def _scrape_ashby(employer_key: str, emp: dict, accept_locs: list[str], reject_locs: list[str],
                   max_days_old: int, exclude_titles: list[str]) -> list[dict]:
    """Fetch and filter jobs from Ashby public posting API."""
    slug = emp.get("slug")
    name = emp.get("name", employer_key)
    is_exc, _ = is_company_excluded(name)
    if is_exc or is_company_excluded(slug)[0]:
        return []
    api_url = emp.get("api_url") or f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"

    try:
        with httpx.Client(headers=HEADERS, timeout=8) as client:
            r = client.get(api_url)
        if r.status_code != 200:
            log.warning("Ashby [%s] HTTP %d", name, r.status_code)
            return []
        data = r.json()
        raw_jobs = data.get("jobs", [])
    except Exception as e:
        log.error("Ashby [%s] error: %s", name, e)
        return []

    matched = []
    for j in raw_jobs:
        if j.get("isListed") is False:
            continue
        title = j.get("title", "")
        if not _title_ok(title, exclude_titles):
            continue

        loc = j.get("location", "") or ""
        sec_locs = j.get("secondaryLocations", [])
        if sec_locs and isinstance(sec_locs, list):
            loc += " " + " ".join(str(s) for s in sec_locs)

        if not _location_ok(loc, accept_locs, reject_locs):
            continue

        pub = j.get("publishedAt")
        if pub and max_days_old > 0 and not _posted_within_days(pub, max_days_old):
            continue

        apply_url = j.get("applyUrl") or j.get("jobUrl") or f"https://jobs.ashbyhq.com/{slug}/{j.get('id')}"
        desc = j.get("descriptionPlain") or strip_html(j.get("descriptionHtml", ""))

        is_over_exp, exp_reason = check_experience_exceeds(f"{title} {desc}", max_years=3)
        if is_over_exp:
            continue

        matched.append({
            "title": title,
            "site": name,
            "location": loc.strip(),
            "url": apply_url,
            "application_url": apply_url,
            "full_description": desc if desc else None,
            "description": desc[:500] if desc else title,
            "strategy": "ashby_api",
        })

    return matched




def _scrape_personio(employer_key: str, emp: dict, accept_locs: list[str], reject_locs: list[str],
                      max_days_old: int, exclude_titles: list[str]) -> list[dict]:
    """Fetch and filter jobs from Personio XML feed."""
    slug = emp.get("slug")
    name = emp.get("name", employer_key)
    is_exc, _ = is_company_excluded(name)
    if is_exc or is_company_excluded(slug)[0]:
        return []
    api_url = emp.get("api_url") or f"https://{slug}.jobs.personio.de/xml"

    try:
        with httpx.Client(headers=HEADERS, timeout=8) as client:
            r = client.get(api_url)
        if r.status_code != 200:
            log.warning("Personio [%s] HTTP %d", name, r.status_code)
            return []
        root = ET.fromstring(r.content)
    except Exception as e:
        log.error("Personio [%s] error: %s", name, e)
        return []

    matched = []
    for pos in root.findall(".//position"):
        title_el = pos.find("name")
        title = title_el.text if title_el is not None and title_el.text else ""
        if not _title_ok(title, exclude_titles):
            continue

        office_el = pos.find("office")
        loc = office_el.text if office_el is not None and office_el.text else ""
        if not _location_ok(loc, accept_locs, reject_locs):
            continue

        job_id_el = pos.find("id")
        job_id = job_id_el.text if job_id_el is not None else ""
        apply_url = f"https://{slug}.jobs.personio.de/job/{job_id}"

        matched.append({
            "title": title,
            "site": name,
            "location": loc,
            "url": apply_url,
            "application_url": apply_url,
            "full_description": None,
            "description": title,
            "strategy": "personio_xml",
        })
    return matched


def _scrape_recruitee(employer_key: str, emp: dict, accept_locs: list[str], reject_locs: list[str],
                       max_days_old: int, exclude_titles: list[str]) -> list[dict]:
    """Fetch and filter jobs from Recruitee JSON API."""
    slug = emp.get("slug")
    name = emp.get("name", employer_key)
    is_exc, _ = is_company_excluded(name)
    if is_exc or is_company_excluded(slug)[0]:
        return []
    api_url = emp.get("api_url") or f"https://{slug}.recruitee.com/api/offers/"

    try:
        with httpx.Client(headers=HEADERS, timeout=8) as client:
            r = client.get(api_url)
        if r.status_code != 200:
            log.warning("Recruitee [%s] HTTP %d", name, r.status_code)
            return []
        data = r.json()
        offers = data.get("offers", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    except Exception as e:
        log.error("Recruitee [%s] error: %s", name, e)
        return []

    matched = []
    for o in offers:
        title = o.get("title", "")
        if not _title_ok(title, exclude_titles):
            continue

        loc = o.get("location", "") or o.get("city", "")
        if not _location_ok(loc, accept_locs, reject_locs):
            continue

        apply_url = o.get("careers_url") or f"https://{slug}.recruitee.com/o/{o.get('slug')}"
        desc = strip_html(o.get("description", ""))

        matched.append({
            "title": title,
            "site": name,
            "location": loc,
            "url": apply_url,
            "application_url": apply_url,
            "full_description": desc if desc else None,
            "description": desc[:500] if desc else title,
            "strategy": "recruitee_api",
        })
    return matched


def detect_ats_board(company_slug: str) -> dict | None:
    """Probe Greenhouse, Lever, and Ashby in order for a company slug.
    Returns dict like {'provider': 'greenhouse', 'slug': slug, 'url': ...} or None.
    """
    slug = company_slug.strip().lower()
    if not slug:
        return None

    try:
        with httpx.Client(headers=HEADERS, timeout=5) as client:
            # 1. Greenhouse
            gh_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false"
            try:
                r = client.get(gh_url)
                if r.status_code == 200 and len(r.json().get("jobs", [])) > 0:
                    return {"provider": "greenhouse", "slug": slug, "url": gh_url}
            except Exception:
                pass

            # 2. Lever
            lever_url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
            try:
                r = client.get(lever_url)
                if r.status_code == 200 and isinstance(r.json(), list) and len(r.json()) > 0:
                    return {"provider": "lever", "slug": slug, "url": lever_url}
            except Exception:
                pass

            # 3. Ashby
            ashby_url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
            try:
                r = client.get(ashby_url)
                if r.status_code == 200 and len(r.json().get("jobs", [])) > 0:
                    return {"provider": "ashby", "slug": slug, "url": ashby_url}
            except Exception:
                pass
    except Exception as e:
        log.debug("detect_ats_board probe error for %s: %s", slug, e)

    return None

# ── Main ATS Runner ───────────────────────────────────────────────────────

def run_ats_discovery(workers: int = 4) -> dict:
    """Discover jobs across all configured direct ATS employers (Greenhouse, Lever, SmartRecruiters)."""
    employers = load_ats_employers()
    if not employers:
        log.info("No direct ATS employers configured.")
        return {"found": 0, "new": 0, "existing": 0}

    search_cfg = config.load_search_config()
    from applypilot.discovery.workday import _load_location_filter
    accept_locs, reject_locs = _load_location_filter(search_cfg)
    max_days_old = search_cfg.get("max_posted_days", 10)
    exclude_titles = search_cfg.get("exclude_titles", [])

    log.info("Direct ATS discovery: %d employers (workers=%d)", len(employers), workers)

    def _process_emp(item):
        key, emp = item
        ats = emp.get("ats")
        if ats == "greenhouse":
            return _scrape_greenhouse(key, emp, accept_locs, reject_locs, max_days_old, exclude_titles)
        elif ats == "lever":
            return _scrape_lever(key, emp, accept_locs, reject_locs, max_days_old, exclude_titles)
        elif ats == "smartrecruiters":
            return _scrape_smartrecruiters(key, emp, accept_locs, reject_locs, max_days_old, exclude_titles)
        elif ats == "ashby":
            return _scrape_ashby(key, emp, accept_locs, reject_locs, max_days_old, exclude_titles)
        return []

    all_matched = []
    with ThreadPoolExecutor(max_workers=min(workers, len(employers))) as pool:
        futures = [pool.submit(_process_emp, item) for item in employers.items()]
        for f in as_completed(futures):
            try:
                res = f.result()
                all_matched.extend(res)
            except Exception as e:
                log.error("ATS worker error: %s", e)

    log.info("Direct ATS discovery found %d matching jobs across %d employers", len(all_matched), len(employers))

    conn = get_connection()
    new_count = 0
    dupe_count = 0
    cross_dupe_count = 0

    now = datetime.now(timezone.utc).isoformat()
    for job in all_matched:
        # Cross-source deduplication
        n, e, c = store_jobs_deduped(conn, [job], job["site"], job["strategy"])
        new_count += n
        dupe_count += e
        cross_dupe_count += c

    log.info("ATS stored: %d new, %d URL dupes, %d cross-source dupes", new_count, dupe_count, cross_dupe_count)
    return {"found": len(all_matched), "new": new_count, "existing": dupe_count, "cross_dupes": cross_dupe_count}
