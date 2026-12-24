"""Single low-dependency automated job pipeline for ApplyPilot.

Mirrors the reliability design of `D:\\Youtube agents\\pipeline_orchestrator.py`:
- PID lockfile (stale-aware) preventing overlapping runs
- Rotating structured log (`data/multi_agent/logs/auto_pipeline.log`)
- Machine-readable status file (`data/multi_agent/logs/last_auto_run.json`)
- Zero Google Sheets / OAuth / Drive dependencies — pure SQLite + local PDFs + HTTP

Pipeline steps (all run automatically, no clicking between steps):
  1. prune   — delete unapplied jobs older than 7 days (keeps applied history)
  2. scan    — Direct ATS + Workday + resilient LinkedIn Fresh (each isolated)
  3. filter  — strict India/Worldwide remote, backend/SDE, <= 4 YOE guardrail
  4. fetch   — pure-HTTP full JD fetcher (Greenhouse, Lever, SmartRecruiters, HTML JSON-LD)
  5. rate    — Gemini structured /10 rating + Good Fit/Maybe/Not a Fit + reason + referral DM
  6. tailor  — auto-tailor resume PDF for jobs scoring >= tailor_threshold (default 7)
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from applypilot.config import APP_DIR, DB_PATH, RESUME_PATH, load_env
from applypilot.multi_agent.agent_scout import (
    check_experience_exceeds,
    extract_matched_skills,
    is_bad_company_name,
    is_valid_http_url,
)
from applypilot.multi_agent.contracts import (
    MULTI_AGENT_DIR,
    MULTI_AGENT_LOGS_DIR,
    atomic_write_json,
    call_gemini_structured,
    ensure_multi_agent_dirs,
    get_genai_client,
    load_json_safe,
)
from applypilot.multi_agent.orchestrator import PipelineLock

load_env()

AUTO_LOCK_FILE = MULTI_AGENT_DIR / "auto_pipeline.lock"
AUTO_CONFIG_FILE = MULTI_AGENT_DIR / "auto_pipeline_config.json"
AUTO_STATUS_FILE = MULTI_AGENT_LOGS_DIR / "last_auto_run.json"
AUTO_LOG_FILE = MULTI_AGENT_LOGS_DIR / "auto_pipeline.log"

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

DEFAULT_CONFIG: dict[str, Any] = {
    "max_age_days": 7,
    "tailor_threshold": 7,
    "max_tailor_per_run": 5,
    "max_rate_per_run": 25,
    "linkedin_hours": 24,
    "rate_pace_seconds": 4.2,
    "max_mega_boards": 500,
    "enabled_sources": ["funding_news", "yc_startups", "mega_ats", "hn_hiring", "remote_boards", "ats", "workday", "linkedin"],
}

# Strict title exclusions (matches Deepak's 0-4 YOE backend target)
EXTRA_BANNED_TITLE_PATTERNS = (
    r"\bsenior\b",
    r"\bsr\.?\b",
    r"\blead\b",
    r"\bstaff\b",
    r"\bprincipal\b",
    r"\bmanager\b",
    r"\bmgr\b",
    r"\bdirector\b",
    r"\bvp\b",
    r"\bvice president\b",
    r"\bhead of\b",
    r"\barchitect\b",
    r"\bdistinguished\b",
    r"\bsales\b",
    r"\bpresales\b",
    r"\bpre-sales\b",
    r"\bcustomer engineer\b",
    r"\bcustomer success\b",
    r"\bsolutions? architect\b",
    r"\bsolutions? engineer\b",
    r"\bfinance\b",
    r"\bfunctional sme\b",
    r"\bsme\b",
    r"\bthreat research\b",
    r"\bsecurity\b",
    r"\bcompliance\b",
    r"\brecruiter\b",
    r"\bfrontend\b",
    r"\bfront[\s-]end\b",
    r"\bandroid\b",
    r"\bios\b",
    r"\bmobile\b",
    r"\bflutter\b",
    r"\breact native\b",
    r"\bqa\b",
    r"\bsdet\b",
    r"\bquality assurance\b",
    r"\btest engineer\b",
    r"\bdevops\b",
    r"\bsite reliability\b",
    r"\bsre\b",
    r"\bdata scientist\b",
    r"\bdata analyst\b",
    r"\bdata engineer\b",
    r"\bintern\b",
    r"\binternship\b",
    r"\bapprentice\b",
    r"\btrainee\b",
    r"\bshared target job\b",
    r"\bproduct manager\b",
    r"\bmarketing\b",
    r"\baccount executive\b",
    r"\boperations\b",
)

BAD_LOCATION_PATTERNS = (
    "united states",
    "usa",
    "us-remote",
    "us remote",
    "us - remote",
    "remote-us",
    "remote - us",
    "united kingdom",
    "remote, uk",
    "remote - uk",
    "london",
    "poland",
    "germany",
    "france",
    "netherlands",
    "ireland",
    "spain",
    "italy",
    "brisbane",
    "australia",
    "sydney",
    "singapore",
    "japan",
    "tokyo",
    "korea",
    "denver",
    "las vegas",
    "utah",
    "san francisco",
    "seattle",
    "new york",
    "california",
    "texas",
    "chicago",
    "boston",
    "austin",
    "canada",
    "toronto",
    "ontario",
    "quebec",
    "mexico",
    "brazil",
    "ksa",
    "saudi",
    "dubai",
    "uae",
    "emea",
    "apac only",
    "europe only",
    "eu only",
    "latam",
)

GOOD_LOCATION_PATTERNS = (
    "bengaluru",
    "bangalore",
    "pune",
    "hyderabad",
    "mumbai",
    "chennai",
    "noida",
    "gurgaon",
    "gurugram",
    "delhi",
    "india",
    "worldwide",
    "anywhere",
    "global remote",
)

TARGET_ROLE_PATTERNS = (
    "backend",
    "back-end",
    "back end",
    "software engineer",
    "software development engineer",
    "sde",
    "java",
    "spring boot",
    "golang",
    "go developer",
    "go engineer",
    "full stack",
    "fullstack",
    "full-stack",
    "platform engineer",
    "api engineer",
    "distributed",
    "microservices",
    "ai engineer",
    "llm",
    "agentic",
    "forward deployed",
)


class JobFitRating(BaseModel):
    fit_score: int = Field(ge=1, le=10)
    verdict: Literal["Good Fit", "Maybe", "Not a Fit"]
    reason: str
    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)


def _setup_logger() -> logging.Logger:
    ensure_multi_agent_dirs()
    log = logging.getLogger("applypilot.auto_pipeline")
    log.setLevel(logging.INFO)
    if not log.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        fh = RotatingFileHandler(AUTO_LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=4, encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(fh)
        log.addHandler(sh)
    return log


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_config() -> dict[str, Any]:
    ensure_multi_agent_dirs()
    saved = load_json_safe(AUTO_CONFIG_FILE, {}) or {}
    cfg = {**DEFAULT_CONFIG, **saved}
    cfg["tailor_threshold"] = max(5, min(int(cfg.get("tailor_threshold") or 7), 10))
    cfg["max_age_days"] = max(1, min(int(cfg.get("max_age_days") or 7), 30))
    cfg["max_tailor_per_run"] = max(1, min(int(cfg.get("max_tailor_per_run") or 5), 15))
    cfg["max_rate_per_run"] = max(1, min(int(cfg.get("max_rate_per_run") or 25), 60))
    return cfg


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    cfg = get_config()
    for key in ("tailor_threshold", "max_age_days", "max_tailor_per_run", "max_rate_per_run", "linkedin_hours"):
        if key in updates and updates[key] is not None:
            cfg[key] = int(updates[key])
    if "enabled_sources" in updates and isinstance(updates["enabled_sources"], list):
        valid = [s for s in updates["enabled_sources"] if s in ("funding_news", "yc_startups", "mega_ats", "hn_hiring", "remote_boards", "ats", "workday", "linkedin", "indeed")]
        if valid:
            cfg["enabled_sources"] = valid
    cfg["tailor_threshold"] = max(5, min(int(cfg["tailor_threshold"]), 10))
    atomic_write_json(AUTO_CONFIG_FILE, cfg)
    return cfg


def get_db_conn(db_path: Path | str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    ensure_auto_schema(conn)
    return conn


def ensure_auto_schema(conn: sqlite3.Connection) -> None:
    """Create lightweight additive table for fit verdict, skills, and referral tracking."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS job_rating_details (
            job_rowid INTEGER PRIMARY KEY,
            verdict TEXT,
            matched_skills_json TEXT,
            missing_skills_json TEXT,
            referral_message TEXT,
            referral_status TEXT DEFAULT 'not_asked',
            referral_contact TEXT DEFAULT '',
            referral_notes TEXT DEFAULT '',
            updated_at TEXT
        )
        """
    )
    conn.commit()


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(text[: len(fmt) + 2].strip(), fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def strip_html_clean(raw_html: str) -> str:
    if not raw_html:
        return ""
    unescaped = html_lib.unescape(str(raw_html))
    unescaped = re.sub(r"<(br|p|div|li|tr|h[1-6])[^>]*>", "\n", unescaped, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", unescaped)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def build_referral_message(title: str, company: str, matched_skills: list[str] | None = None) -> str:
    """Build a crisp, grounded LinkedIn referral DM (<= 300 chars)."""
    comp = (company or "your team").strip()
    role = (title or "Backend Engineer").strip()
    skills = ", ".join((matched_skills or ["Java", "Go", "Kafka"])[:3])
    msg = (
        f"Hi! I'm Deepak (SDE-I Backend at Meesho, ~2 yrs in {skills}). "
        f"Saw the {role} role at {comp} — recently cut Go reconciliation ~95% & scaled 150K+ orders/day APIs. "
        f"Would love a referral if it fits!"
    )
    return msg[:295].rstrip()


def build_linkedin_people_url(company: str) -> str:
    q = urllib.parse.quote(f"{company} software engineer OR recruiter".strip())
    return f"https://www.linkedin.com/search/results/people/?keywords={q}"


def check_strict_guardrails(
    title: str | None,
    company: str | None,
    location: str | None,
    url: str | None,
    description: str = "",
    *,
    max_years: int = 4,
) -> tuple[bool, str]:
    """Strict filter keeping ONLY relevant 0-4 YOE India/Worldwide-remote engineering roles."""
    if not is_valid_http_url(url):
        return False, "invalid_url"
    if is_bad_company_name(company):
        return False, "bad_company"

    t = (title or "").strip()
    if not t:
        return False, "empty_title"
    for pat in EXTRA_BANNED_TITLE_PATTERNS:
        m = re.search(pat, t, re.I)
        if m:
            return False, f"banned_title:{m.group(0)}"

    tl = t.lower()
    if not any(k in tl for k in TARGET_ROLE_PATTERNS):
        return False, "non_target_role"

    loc = (location or "").strip().lower()
    if not loc:
        return False, "missing_location"
    # Use word boundary so "Indiana" never matches "India"
    has_india = bool(re.search(r"\bindia\b", loc))
    if not has_india:
        for bad in BAD_LOCATION_PATTERNS:
            if bad in loc:
                return False, f"restricted_location:{bad}"
    if not any(bool(re.search(rf"\b{re.escape(ok)}\b", loc)) for ok in GOOD_LOCATION_PATTERNS):
        return False, f"non_target_location:{loc[:30]}"

    if description:
        over_yoe, reason = check_experience_exceeds(f"{t}. {description[:3500]}", max_years=max_years)
        if over_yoe:
            return False, f"over_yoe:{reason}"
    else:
        over_yoe, reason = check_experience_exceeds(t, max_years=max_years)
        if over_yoe:
            return False, f"over_yoe:{reason}"

    return True, ""


# ---------------------------------------------------------------------------
# Step 1: Prune stale unapplied jobs (> max_age_days)
# ---------------------------------------------------------------------------

def prune_stale_jobs(db_path: Path | str | None = None, max_age_days: int = 7) -> int:
    """Delete unapplied jobs older than `max_age_days`; preserve all applied records."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    conn = get_db_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT rowid, date_posted, discovered_at, apply_status, applied_at FROM jobs"
        ).fetchall()
        to_del = []
        for r in rows:
            is_applied = (r["apply_status"] or "").lower() == "applied" or bool((r["applied_at"] or "").strip())
            if is_applied:
                continue
            dt = _parse_iso(r["date_posted"]) or _parse_iso(r["discovered_at"])
            if dt is not None and dt < cutoff:
                to_del.append((int(r["rowid"]),))
        if to_del:
            conn.executemany("DELETE FROM jobs WHERE rowid = ?", to_del)
            conn.execute("DELETE FROM job_rating_details WHERE job_rowid NOT IN (SELECT rowid FROM jobs)")
            has_ajl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_job_lifecycle'"
            ).fetchone()
            if has_ajl:
                conn.execute("DELETE FROM agent_job_lifecycle WHERE job_rowid NOT IN (SELECT rowid FROM jobs)")
            conn.commit()
        return len(to_del)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Step 2: Scan fresh jobs (each source isolated)
# ---------------------------------------------------------------------------

def scan_sources(enabled_sources: list[str], linkedin_hours: int, logger: logging.Logger) -> dict[str, Any]:
    results: dict[str, dict[str, Any]] = {}
    total_new = 0
    total_found = 0

    for src in enabled_sources:
        t0 = time.monotonic()
        try:
            if src == "funding_news":
                from applypilot.multi_agent.seed_funding_scanner import run_seed_funding_scan
                out = run_seed_funding_scan(max_age_days=14, use_llm=False)
                found, new = int(out.get("found") or 0), int(out.get("new") or 0)
            elif src == "yc_startups":
                from applypilot.multi_agent.yc_scanner import run_yc_india_scan
                out = run_yc_india_scan(probe_ats=True, max_days=int(get_config().get("max_age_days") or 7))
                found, new = int(out.get("found") or 0), int(out.get("new") or 0)
            elif src == "mega_ats":
                from applypilot.multi_agent.ats_mega_scanner import run_mega_ats_discovery
                cfg = get_config()
                out = run_mega_ats_discovery(max_boards=int(cfg.get("max_mega_boards") or 220), workers=12, max_days=int(cfg.get("max_age_days") or 7))
                found, new = int(out.get("found") or 0), int(out.get("new") or 0)
            elif src == "hn_hiring":
                from applypilot.multi_agent.ats_mega_scanner import scan_hn_whos_hiring
                out = scan_hn_whos_hiring(max_comments=200)
                found, new = int(out.get("found") or 0), int(out.get("new") or 0)
            elif src == "remote_boards":
                from applypilot.multi_agent.ats_mega_scanner import scan_remote_json_feeds
                out = scan_remote_json_feeds(max_days=7)
                found, new = int(out.get("found") or 0), int(out.get("new") or 0)
            elif src == "ats":
                from applypilot.discovery.ats import run_ats_discovery
                out = run_ats_discovery(workers=4)
                found, new = int(out.get("found") or 0), int(out.get("new") or 0)
            elif src == "workday":
                from applypilot.discovery.workday import run_workday_discovery
                # workers=1 prevents Workday HTTP 429 bursts
                out = run_workday_discovery(workers=1)
                found, new = int(out.get("found") or 0), int(out.get("new") or 0)
            elif src == "linkedin":
                from applypilot.networking.linkedin import scan_linkedin_incognito_recent_jobs
                out = scan_linkedin_incognito_recent_jobs(
                    hours_old=linkedin_hours, max_pages=2, max_applicants=200
                )
                found = int(out.get("total_found") or out.get("found") or 0)
                new = int(out.get("new_jobs_added") or out.get("new") or 0)
            elif src == "indeed":
                from applypilot.discovery.indeed_incognito import scan_indeed_incognito_recent_jobs
                out = scan_indeed_incognito_recent_jobs(fromage_days=1, max_pages_per_query=2)
                found = int(out.get("total_found") or out.get("found") or 0)
                new = int(out.get("new_jobs_added") or out.get("new") or 0)
            else:
                continue
            elapsed = round(time.monotonic() - t0, 1)
            total_found += found
            total_new += new
            results[src] = {"status": "ok", "found": found, "new": new, "sec": elapsed}
            logger.info("[scan:%s] ok — found=%d new=%d (%.1fs)", src, found, new, elapsed)
        except Exception as exc:
            elapsed = round(time.monotonic() - t0, 1)
            results[src] = {"status": "error", "found": 0, "new": 0, "sec": elapsed, "error": str(exc)[:180]}
            logger.warning("[scan:%s] failed (%.1fs): %s", src, elapsed, exc)

    return {"sources": results, "total_found": total_found, "total_new": total_new}


# ---------------------------------------------------------------------------
# Step 3: Strict guardrail filter on unapplied jobs
# ---------------------------------------------------------------------------

def apply_strict_filter(db_path: Path | str | None = None, max_years: int = 4) -> dict[str, int]:
    conn = get_db_conn(db_path)
    try:
        rows = conn.execute(
            """
            SELECT rowid, title, site, location, application_url, url, full_description, description, apply_status, applied_at
            FROM jobs
            WHERE lower(COALESCE(apply_status, '')) NOT IN ('applied', 'ignored', 'skipped')
              AND length(trim(COALESCE(applied_at, ''))) = 0
            """
        ).fetchall()
        kept = 0
        filtered_out = 0
        for r in rows:
            target = (r["application_url"] or r["url"] or "").strip()
            desc = (r["full_description"] or r["description"] or "").strip()
            ok, reason = check_strict_guardrails(
                r["title"], r["site"], r["location"], target, desc, max_years=max_years
            )
            if ok:
                kept += 1
            else:
                conn.execute(
                    "UPDATE jobs SET apply_status = 'ignored', ignore_reason = ? WHERE rowid = ?",
                    (f"auto:{reason}", int(r["rowid"])),
                )
                filtered_out += 1
        conn.commit()
        return {"kept": kept, "filtered_out": filtered_out}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Step 4: Pure-HTTP full JD fetcher (zero Playwright dependency)
# ---------------------------------------------------------------------------

def fetch_job_description_http(url: str, company: str = "", client: httpx.Client | None = None) -> str:
    """Fetch full JD text via official ATS JSON APIs or HTML JSON-LD fallback."""
    if not is_valid_http_url(url):
        return ""

    owns_client = client is None
    http = client or httpx.Client(headers=HTTP_HEADERS, timeout=12.0, follow_redirects=True)
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.netloc.lower()
        qs = urllib.parse.parse_qs(parsed.query)

        # 1. Greenhouse API (direct boards URL OR ?gh_jid=... on company domain)
        gh_id = (qs.get("gh_jid") or [None])[0]
        gh_slug = None
        m_gh_board = re.search(r"greenhouse\.io/([^/]+)/jobs/(\d+)", url, re.I)
        if m_gh_board:
            gh_slug, gh_id = m_gh_board.group(1), m_gh_board.group(2)
        elif gh_id and company:
            gh_slug = re.sub(r"[^a-z0-9]+", "", company.lower())
        if gh_slug and gh_id:
            r = http.get(f"https://boards-api.greenhouse.io/v1/boards/{gh_slug}/jobs/{gh_id}")
            if r.status_code == 200:
                content = r.json().get("content") or ""
                text = strip_html_clean(content)
                if len(text) >= 120:
                    return text[:12000]

        # 2. Lever API
        m_lev = re.search(r"jobs\.lever\.co/([^/]+)/([a-f0-9-]+)", url, re.I)
        if m_lev:
            slug, jid = m_lev.group(1), m_lev.group(2)
            for base in ("https://api.lever.co", "https://api.eu.lever.co"):
                r = http.get(f"{base}/v0/postings/{slug}/{jid}")
                if r.status_code == 200:
                    data = r.json()
                    parts = [data.get("descriptionPlain") or strip_html_clean(data.get("description") or "")]
                    for lst in data.get("lists") or []:
                        parts.append(str(lst.get("text") or ""))
                        parts.append(strip_html_clean(str(lst.get("content") or "")))
                    text = "\n\n".join(p for p in parts if p).strip()
                    if len(text) >= 120:
                        return text[:12000]

        # 3. SmartRecruiters API
        m_sr = re.search(r"jobs\.smartrecruiters\.com/([^/]+)/(\d+)", url, re.I)
        if m_sr:
            comp_slug, jid = m_sr.group(1), m_sr.group(2)
            r = http.get(f"https://api.smartrecruiters.com/v1/companies/{comp_slug}/postings/{jid}")
            if r.status_code == 200:
                sections = (r.json().get("jobAd") or {}).get("sections") or {}
                parts = []
                for sec in sections.values():
                    if isinstance(sec, dict) and sec.get("text"):
                        parts.append(strip_html_clean(sec["text"]))
                text = "\n\n".join(p for p in parts if p).strip()
                if len(text) >= 120:
                    return text[:12000]

        # 3b. Ashby API
        m_ash = re.search(r"jobs\.ashbyhq\.com/([^/]+)/([a-f0-9-]+)", url, re.I)
        if m_ash:
            slug, jid = m_ash.group(1), m_ash.group(2)
            r = http.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
            if r.status_code == 200:
                for j in (r.json().get("jobs") or []):
                    if str(j.get("id")) == jid:
                        text = (j.get("descriptionPlain") or strip_html_clean(j.get("descriptionHtml") or "")).strip()
                        if len(text) >= 120:
                            return text[:12000]

        # 4. Generic HTML JSON-LD JobPosting fallback (works on Workday/Ashby/LinkedIn guest/career sites)
        if "linkedin.com" in host:
            m_li = re.search(r"/jobs/view/.*?(\d{8,})", url)
            if m_li:
                r = http.get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m_li.group(1)}")
                if r.status_code == 200:
                    text = strip_html_clean(r.text)
                    if len(text) >= 150:
                        return text[:12000]

        r = http.get(url)
        if r.status_code == 200 and r.text:
            for m_ld in re.finditer(
                r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                r.text,
                re.I | re.S,
            ):
                try:
                    blob = json.loads(m_ld.group(1).strip())
                    items = blob if isinstance(blob, list) else [blob]
                    for it in items:
                        if isinstance(it, dict) and "JobPosting" in str(it.get("@type") or ""):
                            desc = strip_html_clean(it.get("description") or "")
                            if len(desc) >= 120:
                                return desc[:12000]
                except Exception:
                    continue
    except Exception as exc:
        log.debug("JD fetch error for %s: %s", url, exc)
    finally:
        if owns_client:
            http.close()
    return ""


def fetch_missing_jds(db_path: Path | str | None = None, *, limit: int = 40, max_years: int = 4) -> dict[str, int]:
    conn = get_db_conn(db_path)
    try:
        rows = conn.execute(
            """
            SELECT rowid, title, site, location, application_url, url
            FROM jobs
            WHERE lower(COALESCE(apply_status, '')) NOT IN ('applied', 'ignored', 'skipped')
              AND length(trim(COALESCE(applied_at, ''))) = 0
              AND length(trim(COALESCE(full_description, ''))) < 120
            ORDER BY COALESCE(discovered_at, '') DESC, rowid DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()

    fetched = 0
    rejected_yoe = 0
    failed = 0
    now = _utc_now_iso()

    with httpx.Client(headers=HTTP_HEADERS, timeout=12.0, follow_redirects=True) as http:
        conn = get_db_conn(db_path)
        try:
            for r in rows:
                target = (r["application_url"] or r["url"] or "").strip()
                text = fetch_job_description_http(target, r["site"] or "", client=http)
                if len(text) >= 120:
                    over_yoe, yoe_reason = check_experience_exceeds(f"{r['title']}. {text[:4000]}", max_years=max_years)
                    if over_yoe:
                        conn.execute(
                            "UPDATE jobs SET full_description = ?, description = ?, detail_scraped_at = ?, apply_status = 'ignored', ignore_reason = ? WHERE rowid = ?",
                            (text, text[:500], now, f"auto:over_yoe:{yoe_reason}", int(r["rowid"])),
                        )
                        rejected_yoe += 1
                    else:
                        conn.execute(
                            "UPDATE jobs SET full_description = ?, description = ?, detail_scraped_at = ? WHERE rowid = ?",
                            (text, text[:500], now, int(r["rowid"])),
                        )
                        fetched += 1
                else:
                    failed += 1
            conn.commit()
        finally:
            conn.close()

    return {"checked": len(rows), "fetched": fetched, "rejected_yoe": rejected_yoe, "failed": failed}


# ---------------------------------------------------------------------------
# Step 5: Rate Fit /10 + Verdict + Reason + Referral Message
# ---------------------------------------------------------------------------

def _deterministic_fit_rating(title: str, location: str, desc: str) -> JobFitRating:
    matched = extract_matched_skills(f"{title} {desc}")
    core_hits = [s for s in matched if s in ("Go", "Java", "Spring Boot", "Kafka", "Redis", "MySQL", "Distributed Systems", "Microservices")]
    score = 4 + min(len(core_hits), 5)
    if any(k in (title or "").lower() for k in ("backend", "sde", "java", "go", "golang")):
        score = min(10, score + 1)
    if "bengaluru" in (location or "").lower() or "bangalore" in (location or "").lower():
        score = min(10, score)
    score = max(1, min(10, score))
    verdict: Literal["Good Fit", "Maybe", "Not a Fit"] = (
        "Good Fit" if score >= 7 else ("Maybe" if score >= 5 else "Not a Fit")
    )
    reason = (
        f"Matched skills: {', '.join(matched[:5]) if matched else 'general backend overlap'}. "
        f"Fallback heuristic score (LLM unavailable or rate-limited)."
    )
    return JobFitRating(
        fit_score=score,
        verdict=verdict,
        reason=reason,
        matched_skills=matched[:6],
        missing_skills=[],
    )


def rate_unscored_jobs(
    db_path: Path | str | None = None,
    *,
    limit: int = 25,
    use_llm: bool = True,
    pace_seconds: float = 4.2,
    logger: logging.Logger | None = None,
) -> dict[str, int]:
    resume_text = RESUME_PATH.read_text(encoding="utf-8") if RESUME_PATH.is_file() else ""
    conn = get_db_conn(db_path)
    try:
        rows = conn.execute(
            """
            SELECT rowid, title, site, location, full_description, description
            FROM jobs
            WHERE lower(COALESCE(apply_status, '')) NOT IN ('applied', 'ignored', 'skipped')
              AND length(trim(COALESCE(applied_at, ''))) = 0
              AND length(trim(COALESCE(full_description, description, ''))) >= 120
              AND (fit_score IS NULL OR fit_score = 0)
            ORDER BY COALESCE(discovered_at, '') DESC, rowid DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()

    client = get_genai_client() if use_llm else None
    rated = 0
    good_fit = 0
    now = _utc_now_iso()

    conn = get_db_conn(db_path)
    try:
        for idx, r in enumerate(rows):
            title = (r["title"] or "").strip()
            comp = (r["site"] or "").strip()
            loc = (r["location"] or "").strip()
            desc = (r["full_description"] or r["description"] or "").strip()

            rating: JobFitRating | None = None
            if client is not None:
                if idx > 0 and pace_seconds > 0:
                    time.sleep(pace_seconds)
                prompt = (
                    "Evaluate this job strictly against the candidate resume for a 2-YOE Backend Engineer (Meesho).\n"
                    "Score 1-10:\n"
                    "- 9-10: Strong backend/payments/lending/distributed match (Java/Go/Spring Boot/Kafka/Redis), 0-4 YOE.\n"
                    "- 7-8: Good Fit — most required skills match, reasonable gaps.\n"
                    "- 5-6: Maybe — partial match or missing key stack/domain.\n"
                    "- 1-4: Not a Fit — wrong stack, too senior (>4 YOE), or non-backend.\n"
                    "verdict MUST be 'Good Fit' (>=7), 'Maybe' (5-6), or 'Not a Fit' (<=4).\n"
                    "Keep reason to 2 crisp, concrete sentences.\n\n"
                    f"RESUME:\n{resume_text[:4500]}\n\n"
                    f"JOB:\nTitle: {title}\nCompany: {comp}\nLocation: {loc}\nDescription:\n{desc[:6000]}"
                )
                try:
                    rating = call_gemini_structured(client, prompt, JobFitRating, temperature=0.15)
                    rating.verdict = (
                        "Good Fit" if rating.fit_score >= 7 else ("Maybe" if rating.fit_score >= 5 else "Not a Fit")
                    )
                except Exception as exc:
                    if logger:
                        logger.warning("[rate] LLM fallback for rowid=%s (%s): %s", r["rowid"], title, exc)

            if rating is None:
                rating = _deterministic_fit_rating(title, loc, desc)

            ref_msg = build_referral_message(title, comp, rating.matched_skills)
            conn.execute(
                """
                UPDATE jobs
                SET fit_score = ?, score_reasoning = ?, scored_at = ?, required_skills = ?
                WHERE rowid = ?
                """,
                (
                    rating.fit_score,
                    rating.reason.strip(),
                    now,
                    json.dumps(rating.matched_skills),
                    int(r["rowid"]),
                ),
            )
            conn.execute(
                """
                INSERT INTO job_rating_details (
                    job_rowid, verdict, matched_skills_json, missing_skills_json, referral_message, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_rowid) DO UPDATE SET
                    verdict = excluded.verdict,
                    matched_skills_json = excluded.matched_skills_json,
                    missing_skills_json = excluded.missing_skills_json,
                    referral_message = excluded.referral_message,
                    updated_at = excluded.updated_at
                """,
                (
                    int(r["rowid"]),
                    rating.verdict,
                    json.dumps(rating.matched_skills),
                    json.dumps(rating.missing_skills),
                    ref_msg,
                    now,
                ),
            )
            conn.commit()
            rated += 1
            if rating.fit_score >= 7:
                good_fit += 1
    finally:
        conn.close()

    return {"rated": rated, "good_fit": good_fit}


# ---------------------------------------------------------------------------
# Step 6: Auto-tailor resume PDF for jobs scoring >= threshold
# ---------------------------------------------------------------------------

def auto_tailor_high_fit(
    db_path: Path | str | None = None,
    *,
    threshold: int = 7,
    max_per_run: int = 5,
    logger: logging.Logger | None = None,
) -> dict[str, int]:
    conn = get_db_conn(db_path)
    try:
        rows = conn.execute(
            """
            SELECT rowid, title, site, fit_score, tailored_resume_path
            FROM jobs
            WHERE lower(COALESCE(apply_status, '')) NOT IN ('applied', 'ignored', 'skipped')
              AND length(trim(COALESCE(applied_at, ''))) = 0
              AND COALESCE(fit_score, 0) >= ?
              AND length(trim(COALESCE(full_description, ''))) >= 120
              AND (tailored_resume_path IS NULL OR length(trim(tailored_resume_path)) = 0)
            ORDER BY fit_score DESC, COALESCE(discovered_at, '') DESC
            LIMIT ?
            """,
            (threshold, max_per_run),
        ).fetchall()
    finally:
        conn.close()

    tailored = 0
    failed = 0
    from applypilot.scoring.jit_tailor import tailor_single_job

    for r in rows:
        rowid = int(r["rowid"])
        try:
            res = tailor_single_job(rowid)
            if res.get("status") == "ok" and res.get("tailored_resume_path"):
                tailored += 1
                if logger:
                    logger.info("[tailor] ok rowid=%d (%s @ %s) -> %s", rowid, r["title"], r["site"], res["tailored_resume_path"])
            else:
                failed += 1
                if logger:
                    logger.warning("[tailor] failed rowid=%d: %s", rowid, res.get("message"))
        except Exception as exc:
            failed += 1
            if logger:
                logger.warning("[tailor] error rowid=%d: %s", rowid, exc)

    return {"checked": len(rows), "tailored": tailored, "failed": failed}


# ---------------------------------------------------------------------------
# Full unattended run
# ---------------------------------------------------------------------------

def run_auto_pipeline(
    *,
    db_path: Path | str | None = None,
    skip_scan: bool = False,
    skip_tailor: bool = False,
    use_llm: bool = True,
    tailor_threshold: int | None = None,
    sources_override: list[str] | None = None,
) -> dict[str, Any]:
    logger = _setup_logger()
    cfg = get_config()
    threshold = int(tailor_threshold or cfg["tailor_threshold"])
    sources = sources_override or cfg["enabled_sources"]
    started_at = _utc_now_iso()
    steps: dict[str, Any] = {}

    try:
        with PipelineLock(path=AUTO_LOCK_FILE, stale_seconds=1800):
            logger.info("=== ApplyPilot Auto Pipeline started (threshold>=%d, sources=%s) ===", threshold, sources)

            pruned = prune_stale_jobs(db_path, max_age_days=cfg["max_age_days"])
            steps["prune"] = {"status": "ok", "deleted_old": pruned}
            logger.info("[prune] Deleted %d unapplied jobs older than %d days", pruned, cfg["max_age_days"])

            if not skip_scan:
                scan_res = scan_sources(sources, int(cfg["linkedin_hours"]), logger)
                steps["scan"] = {"status": "ok", **scan_res}
            else:
                steps["scan"] = {"status": "skipped", "total_found": 0, "total_new": 0}

            filt = apply_strict_filter(db_path, max_years=4)
            steps["filter"] = {"status": "ok", **filt}
            logger.info("[filter] Kept=%d, filtered_out=%d", filt["kept"], filt["filtered_out"])

            jd_res = fetch_missing_jds(db_path, limit=50, max_years=4)
            steps["fetch_jd"] = {"status": "ok", **jd_res}
            logger.info("[fetch_jd] checked=%d fetched=%d over_yoe=%d failed=%d", jd_res["checked"], jd_res["fetched"], jd_res["rejected_yoe"], jd_res["failed"])

            rate_res = rate_unscored_jobs(
                db_path,
                limit=int(cfg["max_rate_per_run"]),
                use_llm=use_llm,
                pace_seconds=float(cfg["rate_pace_seconds"]),
                logger=logger,
            )
            steps["rate"] = {"status": "ok", **rate_res}
            logger.info("[rate] rated=%d good_fit=%d", rate_res["rated"], rate_res["good_fit"])

            if not skip_tailor:
                tailor_res = auto_tailor_high_fit(
                    db_path,
                    threshold=threshold,
                    max_per_run=int(cfg["max_tailor_per_run"]),
                    logger=logger,
                )
                steps["tailor"] = {"status": "ok", **tailor_res}
                logger.info("[tailor] checked=%d tailored=%d failed=%d", tailor_res["checked"], tailor_res["tailored"], tailor_res["failed"])
            else:
                steps["tailor"] = {"status": "skipped", "tailored": 0}

            summary = {
                "status": "ok",
                "started_at": started_at,
                "finished_at": _utc_now_iso(),
                "tailor_threshold": threshold,
                "steps": steps,
            }
            atomic_write_json(AUTO_STATUS_FILE, summary)
            logger.info("=== ApplyPilot Auto Pipeline finished cleanly ===")
            return summary
    except RuntimeError as exc:
        logger.warning("Auto pipeline skipped: %s", exc)
        return {"status": "busy", "message": str(exc), "finished_at": _utc_now_iso(), "steps": steps}
    except Exception as exc:
        logger.exception("Auto pipeline error: %s", exc)
        summary = {
            "status": "failed",
            "started_at": started_at,
            "finished_at": _utc_now_iso(),
            "error": str(exc)[:300],
            "steps": steps,
        }
        atomic_write_json(AUTO_STATUS_FILE, summary)
        return summary


# ---------------------------------------------------------------------------
# UI Query Helpers
# ---------------------------------------------------------------------------

def list_pipeline_jobs(
    db_path: Path | str | None = None,
    *,
    view: str = "all",
    query: str = "",
    limit: int = 100,
    threshold: int = 7,
) -> dict[str, Any]:
    conn = get_db_conn(db_path)
    try:
        has_jobs = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
        if not has_jobs:
            return {"summary": {}, "jobs": []}

        summary = conn.execute(
            """
            SELECT
                SUM(CASE WHEN lower(COALESCE(j.apply_status, '')) NOT IN ('applied', 'ignored', 'skipped') AND length(trim(COALESCE(j.applied_at, ''))) = 0 THEN 1 ELSE 0 END) AS recent,
                SUM(CASE WHEN lower(COALESCE(j.apply_status, '')) NOT IN ('applied', 'ignored', 'skipped') AND length(trim(COALESCE(j.applied_at, ''))) = 0 AND COALESCE(j.fit_score, 0) >= ? THEN 1 ELSE 0 END) AS good_fit,
                SUM(CASE WHEN lower(COALESCE(j.apply_status, '')) NOT IN ('applied', 'ignored', 'skipped') AND length(trim(COALESCE(j.applied_at, ''))) = 0 AND length(trim(COALESCE(j.tailored_resume_path, ''))) > 0 THEN 1 ELSE 0 END) AS pdf_ready,
                SUM(CASE WHEN lower(COALESCE(j.apply_status, '')) = 'applied' OR length(trim(COALESCE(j.applied_at, ''))) > 0 THEN 1 ELSE 0 END) AS applied,
                SUM(CASE WHEN lower(COALESCE(j.apply_status, '')) NOT IN ('applied', 'ignored', 'skipped') AND length(trim(COALESCE(j.applied_at, ''))) = 0 AND j.num_applicants IS NOT NULL AND j.num_applicants <= 10 THEN 1 ELSE 0 END) AS under_10,
                SUM(CASE WHEN COALESCE(d.referral_status, j.referral_status, 'not_asked') IN ('dm_sent', 'replied', 'referred') THEN 1 ELSE 0 END) AS referrals_asked
            FROM jobs j
            LEFT JOIN job_rating_details d ON d.job_rowid = j.rowid
            """,
            (threshold,),
        ).fetchone()

        clauses = ["(COALESCE(j.application_url, j.url, '') LIKE 'http://%' OR COALESCE(j.application_url, j.url, '') LIKE 'https://%')"]
        params: list[Any] = []
        if view == "applied":
            clauses.append("(lower(COALESCE(j.apply_status, '')) = 'applied' OR length(trim(COALESCE(j.applied_at, ''))) > 0)")
        else:
            clauses.append("lower(COALESCE(j.apply_status, '')) NOT IN ('applied', 'ignored', 'skipped')")
            clauses.append("length(trim(COALESCE(j.applied_at, ''))) = 0")
            if view == "good_fit":
                clauses.append("COALESCE(j.fit_score, 0) >= ?")
                params.append(threshold)
            elif view == "pdf_ready":
                clauses.append("length(trim(COALESCE(j.tailored_resume_path, ''))) > 0")
            elif view == "under_10":
                clauses.append("j.num_applicants IS NOT NULL AND j.num_applicants <= 10")
            elif view == "hide_bad":
                clauses.append("(j.fit_score IS NULL OR j.fit_score = 0 OR j.fit_score >= 5)")

        if query.strip():
            like = f"%{query.strip().lower()}%"
            clauses.append("(lower(COALESCE(j.title, '')) LIKE ? OR lower(COALESCE(j.site, '')) LIKE ? OR lower(COALESCE(j.location, '')) LIKE ?)")
            params.extend([like, like, like])

        params.append(max(1, min(int(limit), 200)))
        rows = conn.execute(
            f"""
            SELECT
                j.rowid, j.title, j.site, j.location, j.url, j.application_url, j.strategy,
                j.discovered_at, j.date_posted, j.num_applicants,
                j.fit_score, j.score_reasoning, j.required_skills,
                j.tailored_resume_path, j.apply_status, j.applied_at,
                length(trim(COALESCE(j.full_description, j.description, ''))) AS jd_len,
                d.verdict, d.matched_skills_json, d.missing_skills_json,
                d.referral_message, COALESCE(d.referral_status, j.referral_status, 'not_asked') AS ref_status,
                COALESCE(d.referral_contact, '') AS ref_contact,
                COALESCE(d.referral_notes, '') AS ref_notes
            FROM jobs j
            LEFT JOIN job_rating_details d ON d.job_rowid = j.rowid
            WHERE {' AND '.join(clauses)}
            ORDER BY
                CASE WHEN j.num_applicants IS NOT NULL AND j.num_applicants <= 10 THEN 0 ELSE 1 END,
                COALESCE(j.fit_score, 0) DESC,
                COALESCE(j.discovered_at, '') DESC,
                j.rowid DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    items: list[dict[str, Any]] = []
    for r in rows:
        target_url = (r["application_url"] or r["url"] or "").strip()
        try:
            matched = json.loads(r["matched_skills_json"] or r["required_skills"] or "[]")
        except Exception:
            matched = []
        try:
            missing = json.loads(r["missing_skills_json"] or "[]")
        except Exception:
            missing = []

        raw_pdf = (r["tailored_resume_path"] or "").strip()
        pdf_exists = False
        if raw_pdf:
            p = Path(raw_pdf)
            pdf_abs = p if p.is_absolute() else (APP_DIR / p)
            pdf_exists = pdf_abs.is_file()

        score = int(r["fit_score"] or 0)
        verdict = (r["verdict"] or "").strip()
        if not verdict and score > 0:
            verdict = "Good Fit" if score >= 7 else ("Maybe" if score >= 5 else "Not a Fit")

        ref_msg = (r["referral_message"] or "").strip() or build_referral_message(
            r["title"] or "", r["site"] or "", matched
        )
        items.append(
            {
                "rowid": int(r["rowid"]),
                "title": (r["title"] or "Untitled").strip(),
                "company": (r["site"] or "").strip(),
                "location": (r["location"] or "").strip(),
                "url": target_url,
                "strategy": (r["strategy"] or "").strip(),
                "discovered_at": (r["discovered_at"] or r["date_posted"] or "").strip(),
                "num_applicants": r["num_applicants"],
                "jd_len": int(r["jd_len"] or 0),
                "has_jd": int(r["jd_len"] or 0) >= 120,
                "fit_score": score if score > 0 else None,
                "verdict": verdict,
                "reason": (r["score_reasoning"] or "").strip(),
                "matched_skills": matched[:5] if isinstance(matched, list) else [],
                "missing_skills": missing[:4] if isinstance(missing, list) else [],
                "has_pdf": pdf_exists,
                "apply_status": (r["apply_status"] or "not_applied").strip().lower() or "not_applied",
                "applied_at": (r["applied_at"] or "").strip(),
                "referral_status": (r["ref_status"] or "not_asked").strip().lower(),
                "referral_contact": r["ref_contact"] or "",
                "referral_notes": r["ref_notes"] or "",
                "referral_message": ref_msg,
                "linkedin_people_url": build_linkedin_people_url(r["site"] or ""),
            }
        )

    return {
        "summary": {
            "recent": int(summary["recent"] or 0),
            "good_fit": int(summary["good_fit"] or 0),
            "pdf_ready": int(summary["pdf_ready"] or 0),
            "under_10": int(summary["under_10"] or 0),
            "applied": int(summary["applied"] or 0),
            "referrals_asked": int(summary["referrals_asked"] or 0),
        },
        "jobs": items,
    }


def update_apply_status(rowid: int, status: str, db_path: Path | str | None = None) -> bool:
    if status not in ("not_applied", "applied", "skipped"):
        raise ValueError(f"Invalid apply status: {status}")
    conn = get_db_conn(db_path)
    try:
        if status == "applied":
            cur = conn.execute(
                "UPDATE jobs SET apply_status = 'applied', applied_at = ? WHERE rowid = ?",
                (_utc_now_iso(), rowid),
            )
        elif status == "skipped":
            cur = conn.execute(
                "UPDATE jobs SET apply_status = 'skipped' WHERE rowid = ?",
                (rowid,),
            )
        else:
            cur = conn.execute(
                "UPDATE jobs SET apply_status = NULL, applied_at = NULL WHERE rowid = ?",
                (rowid,),
            )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def update_referral_tracking(
    rowid: int,
    *,
    referral_status: str | None = None,
    referral_contact: str | None = None,
    referral_notes: str | None = None,
    db_path: Path | str | None = None,
) -> bool:
    valid = ("not_asked", "dm_sent", "replied", "referred")
    if referral_status is not None and referral_status not in valid:
        raise ValueError(f"Invalid referral_status: {referral_status}")
    now = _utc_now_iso()
    conn = get_db_conn(db_path)
    try:
        exists = conn.execute("SELECT 1 FROM jobs WHERE rowid = ?", (rowid,)).fetchone()
        if not exists:
            return False
        conn.execute(
            """
            INSERT INTO job_rating_details (job_rowid, referral_status, referral_contact, referral_notes, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(job_rowid) DO UPDATE SET
                referral_status = COALESCE(excluded.referral_status, job_rating_details.referral_status),
                referral_contact = COALESCE(excluded.referral_contact, job_rating_details.referral_contact),
                referral_notes = COALESCE(excluded.referral_notes, job_rating_details.referral_notes),
                updated_at = excluded.updated_at
            """,
            (
                rowid,
                referral_status or "not_asked",
                referral_contact if referral_contact is not None else "",
                referral_notes if referral_notes is not None else "",
                now,
            ),
        )
        if referral_status is not None:
            conn.execute("UPDATE jobs SET referral_status = ? WHERE rowid = ?", (referral_status, rowid))
        conn.commit()
        return True
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ApplyPilot Automated Background Job Pipeline")
    parser.add_argument("--skip-scan", action="store_true")
    parser.add_argument("--skip-tailor", action="store_true")
    parser.add_argument("--no-llm", action="store_true")
    parser.add_argument("--threshold", type=int, default=None)
    args = parser.parse_args(argv)

    res = run_auto_pipeline(
        skip_scan=args.skip_scan,
        skip_tailor=args.skip_tailor,
        use_llm=not args.no_llm,
        tailor_threshold=args.threshold,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("status") in ("ok", "busy") else 1


if __name__ == "__main__":
    raise SystemExit(main())
