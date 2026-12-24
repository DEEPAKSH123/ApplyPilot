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
SEARCH_PREFS_FILE = APP_DIR / "search_preferences.json"
WORKDAY_STATE_FILE = MULTI_AGENT_DIR / "workday_last_scan.json"

CLOSED_POSTING_PATTERNS = (
    "no longer accepting applications",
    "this job is no longer available",
    "this posting is no longer available",
    "job has expired",
    "posting has expired",
    "position has been filled",
    "this job is closed",
    "job posting is closed",
    "requisition is closed",
    "role has been filled",
    "closed-job",
)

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
    skills_score: int = Field(default=0, ge=0, le=40)
    project_fit_score: int = Field(default=0, ge=0, le=25)
    location_auth_score: int = Field(default=0, ge=0, le=15)
    compensation_score: int | None = Field(default=None, ge=0, le=10)
    timezone_score: int = Field(default=0, ge=0, le=10)
    timezone_note: str = ""
    salary_note: str = ""


def load_search_preferences() -> dict[str, Any]:
    """Load editable exclusions, off-target title patterns, watchlist, and comp rules."""
    defaults: dict[str, Any] = {
        "excluded_companies": [],
        "excluded_industries": [],
        "off_target_title_patterns": [],
        "watchlist_companies": [],
        "compensation": {"min_inr": 1800000, "target_inr": 2400000, "max_inr": 3000000},
        "workday_cooldown_hours": 12,
    }
    saved = load_json_safe(SEARCH_PREFS_FILE, {}) or {}
    if isinstance(saved, dict):
        defaults.update(saved)
    return defaults


def _norm_key(text: str | None) -> str:
    """Normalize company or title string for reliable duplicate matching."""
    if not text:
        return ""
    s = re.sub(r"\b(pvt|private|ltd|limited|inc|llc|corp|corporation|technologies|technology|india)\b", " ", str(text).lower())
    return re.sub(r"[^a-z0-9]+", "", s)


def _norm_url(url: str | None) -> str:
    if not url:
        return ""
    parsed = urllib.parse.urlparse(str(url).strip())
    host = parsed.netloc.lower().replace("www.", "")
    path = parsed.path.rstrip("/").lower()
    return f"{host}{path}"


def _format_freshness_label(date_posted: str | None, discovered_at: str | None) -> str:
    """Return honest freshness label — never pretend discovered_at is posted date."""
    dp = _parse_iso(date_posted)
    now = datetime.now(timezone.utc)
    if dp is not None:
        age_sec = max(0.0, (now - dp).total_seconds())
        if age_sec < 3600:
            return f"Posted {max(1, int(age_sec // 60))}m ago"
        if age_sec < 86400:
            return f"Posted {int(age_sec // 3600)}h ago"
        return f"Posted {int(age_sec // 86400)}d ago"
    disc = _parse_iso(discovered_at)
    if disc is not None:
        days = max(0, int((now - disc).total_seconds() // 86400))
        return "Post date unverified (seen today)" if days == 0 else f"Post date unverified (seen {days}d ago)"
    return "Post date unknown"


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
    """Create/migrate lightweight additive tables for rubric ratings, snapshots, and company research."""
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
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(job_rating_details)").fetchall()}
    add_cols = (
        ("skills_score", "INTEGER"),
        ("project_fit_score", "INTEGER"),
        ("location_auth_score", "INTEGER"),
        ("compensation_score", "INTEGER"),
        ("timezone_score", "INTEGER"),
        ("timezone_note", "TEXT DEFAULT ''"),
        ("salary_note", "TEXT DEFAULT ''"),
        ("rubric_json", "TEXT"),
        ("last_liveness_check_at", "TEXT"),
        ("liveness_status", "TEXT DEFAULT ''"),
        ("prior_company_note", "TEXT DEFAULT ''"),
    )
    for col, col_type in add_cols:
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE job_rating_details ADD COLUMN {col} {col_type}")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS resume_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_rowid INTEGER,
            company TEXT,
            role_title TEXT,
            pdf_path TEXT,
            tex_path TEXT,
            downloads_pdf_path TEXT,
            sha256 TEXT,
            jd_excerpt TEXT,
            created_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS company_research_notes (
            company_key TEXT PRIMARY KEY,
            company TEXT,
            role_title TEXT,
            domain TEXT,
            business_model TEXT,
            leadership TEXT,
            competitors TEXT,
            compensation_notes TEXT,
            hiring_process TEXT,
            pack_path TEXT,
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

    prefs = load_search_preferences()
    comp_norm = _norm_key(company)
    for ex_c in prefs.get("excluded_companies") or []:
        ex_norm = _norm_key(ex_c)
        if ex_norm and (ex_norm == comp_norm or (len(ex_norm) >= 6 and ex_norm in comp_norm)):
            return False, f"excluded_company:{ex_c}"

    t = (title or "").strip()
    if not t:
        return False, "empty_title"
    for pat in (*EXTRA_BANNED_TITLE_PATTERNS, *(prefs.get("off_target_title_patterns") or [])):
        try:
            m = re.search(pat, t, re.I)
        except re.error:
            continue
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
                prefs = load_search_preferences()
                cooldown_h = float(prefs.get("workday_cooldown_hours") or 12)
                wd_state = load_json_safe(WORKDAY_STATE_FILE, {}) or {}
                last_wd = _parse_iso(wd_state.get("last_run_at"))
                if last_wd and (datetime.now(timezone.utc) - last_wd).total_seconds() < cooldown_h * 3600:
                    elapsed_h = round((datetime.now(timezone.utc) - last_wd).total_seconds() / 3600, 1)
                    results[src] = {"status": "skipped_cooldown", "found": 0, "new": 0, "sec": 0.0, "note": f"Ran {elapsed_h}h ago (cooldown {cooldown_h}h)"}
                    logger.info("[scan:workday] skipped (cooldown %.1fh / %.1fh)", elapsed_h, cooldown_h)
                    continue
                from applypilot.discovery.workday import run_workday_discovery
                # workers=1 prevents Workday HTTP 429 bursts
                out = run_workday_discovery(workers=1)
                found, new = int(out.get("found") or 0), int(out.get("new") or 0)
                atomic_write_json(WORKDAY_STATE_FILE, {"last_run_at": _utc_now_iso(), "found": found, "new": new})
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


def mark_duplicate_applied_jobs(db_path: Path | str | None = None) -> dict[str, int]:
    """Cross-check active unapplied jobs against applied jobs & Gmail application_responses.

    - Exact match on normalized (company, title) OR normalized URL -> mark ignored (auto:duplicate_applied).
    - Company-only match (different title) -> preserve job, attach `prior_company_note` warning chip.
    """
    conn = get_db_conn(db_path)
    now = _utc_now_iso()
    deduped = 0
    noted = 0
    try:
        applied_pairs: set[tuple[str, str]] = set()
        applied_urls: set[str] = set()
        applied_companies: dict[str, str] = {}

        applied_rows = conn.execute(
            """
            SELECT site, title, url, application_url, applied_at
            FROM jobs
            WHERE lower(COALESCE(apply_status, '')) = 'applied'
               OR length(trim(COALESCE(applied_at, ''))) > 0
            """
        ).fetchall()
        for r in applied_rows:
            cn, tn = _norm_key(r["site"]), _norm_key(r["title"])
            if cn and tn:
                applied_pairs.add((cn, tn))
            if cn:
                applied_companies.setdefault(cn, f"Already applied ({(r['applied_at'] or '')[:10] or 'prior'})")
            for u in (r["application_url"], r["url"]):
                nu = _norm_url(u)
                if nu:
                    applied_urls.add(nu)

        has_resp = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_responses'"
        ).fetchone()
        resp_pairs: set[tuple[str, str]] = set()
        if has_resp:
            for r in conn.execute("SELECT company, role_title, category FROM application_responses").fetchall():
                cn, tn = _norm_key(r["company"]), _norm_key(r["role_title"])
                cat = (r["category"] or "response").strip()
                if cn and tn:
                    resp_pairs.add((cn, tn))
                if cn:
                    applied_companies.setdefault(cn, f"Prior Gmail: {cat}")

        active_rows = conn.execute(
            """
            SELECT rowid, site, title, url, application_url
            FROM jobs
            WHERE lower(COALESCE(apply_status, '')) NOT IN ('applied', 'ignored', 'skipped')
              AND length(trim(COALESCE(applied_at, ''))) = 0
            """
        ).fetchall()
        for r in active_rows:
            rowid = int(r["rowid"])
            cn, tn = _norm_key(r["site"]), _norm_key(r["title"])
            nu_app = _norm_url(r["application_url"])
            nu_raw = _norm_url(r["url"])
            dup_reason = ""
            if (nu_app and nu_app in applied_urls) or (nu_raw and nu_raw in applied_urls):
                dup_reason = "auto:duplicate_applied_url"
            elif cn and tn and (cn, tn) in applied_pairs:
                dup_reason = "auto:duplicate_applied_role"
            elif cn and tn and (cn, tn) in resp_pairs:
                dup_reason = "auto:duplicate_gmail_ack"

            if dup_reason:
                conn.execute(
                    "UPDATE jobs SET apply_status = 'ignored', ignore_reason = ? WHERE rowid = ?",
                    (dup_reason, rowid),
                )
                deduped += 1
            elif cn and cn in applied_companies:
                conn.execute(
                    """
                    INSERT INTO job_rating_details (job_rowid, prior_company_note, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(job_rowid) DO UPDATE SET
                        prior_company_note = excluded.prior_company_note,
                        updated_at = excluded.updated_at
                    """,
                    (rowid, applied_companies[cn], now),
                )
                noted += 1
        conn.commit()
        return {"deduped": deduped, "company_notes": noted}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Step 4: Pure-HTTP full JD fetcher + Liveness check (zero Playwright dependency)
# ---------------------------------------------------------------------------

def _is_closed_text(text: str) -> bool:
    low = (text or "").lower()
    return any(p in low for p in CLOSED_POSTING_PATTERNS)


def fetch_job_description_http(url: str, company: str = "", client: httpx.Client | None = None) -> str:
    """Fetch full JD text via official ATS JSON APIs (incl. Workday CXS, Rippling, Workable) or HTML JSON-LD."""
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

        # 3c. Workday CXS API
        m_wd = re.match(r"^([^.]+\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)/job/(.+)$", f"{host}{parsed.path}")
        if m_wd:
            wd_host, wd_site, wd_path = m_wd.group(1), m_wd.group(2), m_wd.group(3)
            tenant = wd_host.split(".")[0]
            cxs_url = f"https://{wd_host}/wday/cxs/{tenant}/{wd_site}/job/{wd_path}"
            r = http.get(cxs_url, headers={**HTTP_HEADERS, "Accept": "application/json"})
            if r.status_code == 200:
                info = (r.json() or {}).get("jobPostingInfo") or {}
                text = strip_html_clean(info.get("jobDescription") or "")
                if len(text) >= 120:
                    return text[:12000]

        # 3d. Rippling ATS v2 API
        m_rip = re.search(r"ats\.rippling\.com/([^/]+)/jobs/([a-f0-9-]+)", url, re.I)
        if m_rip:
            slug, jid = m_rip.group(1), m_rip.group(2)
            r = http.get(f"https://api.rippling.com/platform/api/ats/v2/board/{slug}/jobs/{jid}")
            if r.status_code == 200:
                d = r.json()
                raw_desc = d.get("description") or {}
                if isinstance(raw_desc, dict):
                    raw_desc = "\n\n".join(str(v) for v in raw_desc.values() if isinstance(v, str))
                text = strip_html_clean(str(raw_desc))
                if len(text) >= 120:
                    return text[:12000]

        # 3e. Workable shortcode (strip /apply so we hit public job page)
        fetch_url = re.sub(r"/apply/?$", "", url, flags=re.I) if "apply.workable.com/j/" in host + parsed.path else url

        # 4. LinkedIn guest API fallback
        if "linkedin.com" in host:
            m_li = re.search(r"/jobs/view/.*?(\d{8,})", url)
            if m_li:
                r = http.get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m_li.group(1)}")
                if r.status_code == 200 and not _is_closed_text(r.text):
                    # Focus on the description container when present
                    m_desc = re.search(r'show-more-less-html__markup[^>]*>(.*?)</div>', r.text, re.I | re.S)
                    raw_chunk = m_desc.group(1) if m_desc else r.text
                    text = strip_html_clean(raw_chunk)
                    if len(text) >= 150:
                        return text[:12000]
                return ""

        r = http.get(fetch_url)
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


def check_url_liveness_http(url: str, company: str = "", client: httpx.Client | None = None) -> str:
    """Return 'live', 'expired', or 'unknown' (never flags auth-walled 403/429/999 as expired)."""
    if not is_valid_http_url(url):
        return "expired"
    owns_client = client is None
    http = client or httpx.Client(headers=HTTP_HEADERS, timeout=9.0, follow_redirects=True)
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.netloc.lower()
        qs = urllib.parse.parse_qs(parsed.query)

        m_gh = re.search(r"greenhouse\.io/([^/]+)/jobs/(\d+)", url, re.I)
        if m_gh:
            r = http.get(f"https://boards-api.greenhouse.io/v1/boards/{m_gh.group(1)}/jobs/{m_gh.group(2)}")
            return "expired" if r.status_code in (404, 410) else ("live" if r.status_code == 200 else "unknown")

        m_lev = re.search(r"jobs\.lever\.co/([^/]+)/([a-f0-9-]+)", url, re.I)
        if m_lev:
            r = http.get(f"https://api.lever.co/v0/postings/{m_lev.group(1)}/{m_lev.group(2)}")
            if r.status_code in (404, 410):
                r2 = http.get(f"https://api.eu.lever.co/v0/postings/{m_lev.group(1)}/{m_lev.group(2)}")
                return "expired" if r2.status_code in (404, 410) else ("live" if r2.status_code == 200 else "unknown")
            return "live" if r.status_code == 200 else "unknown"

        m_sr = re.search(r"jobs\.smartrecruiters\.com/([^/]+)/(\d+)", url, re.I)
        if m_sr:
            r = http.get(f"https://api.smartrecruiters.com/v1/companies/{m_sr.group(1)}/postings/{m_sr.group(2)}")
            return "expired" if r.status_code in (404, 410) else ("live" if r.status_code == 200 else "unknown")

        m_rip = re.search(r"ats\.rippling\.com/([^/]+)/jobs/([a-f0-9-]+)", url, re.I)
        if m_rip:
            r = http.get(f"https://api.rippling.com/platform/api/ats/v2/board/{m_rip.group(1)}/jobs/{m_rip.group(2)}")
            return "expired" if r.status_code in (404, 410) else ("live" if r.status_code == 200 else "unknown")

        m_wd = re.match(r"^([^.]+\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)/job/(.+)$", f"{host}{parsed.path}")
        if m_wd:
            wd_host, wd_site, wd_path = m_wd.group(1), m_wd.group(2), m_wd.group(3)
            r = http.get(f"https://{wd_host}/wday/cxs/{wd_host.split('.')[0]}/{wd_site}/job/{wd_path}")
            if r.status_code in (404, 410):
                return "expired"
            if r.status_code == 200:
                info = (r.json() or {}).get("jobPostingInfo") or {}
                if info.get("canApply") is False:
                    return "expired"
                return "live"
            return "unknown"

        if "linkedin.com" in host:
            m_li = re.search(r"/jobs/view/.*?(\d{8,})", url)
            if m_li:
                r = http.get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m_li.group(1)}")
                if r.status_code in (404, 410):
                    return "expired"
                if r.status_code == 200:
                    return "expired" if _is_closed_text(r.text) else "live"
            return "unknown"

        r = http.get(re.sub(r"/apply/?$", "", url, flags=re.I) if "workable.com/j/" in url else url)
        if r.status_code in (404, 410):
            return "expired"
        if r.status_code == 200:
            return "expired" if _is_closed_text(r.text[:40000]) else "live"
        return "unknown"
    except Exception:
        return "unknown"
    finally:
        if owns_client:
            http.close()


def verify_active_jobs_liveness(db_path: Path | str | None = None, *, limit: int = 25) -> dict[str, int]:
    """Probe top unapplied jobs older than 12h since last check; ignore confirmed expired postings."""
    conn = get_db_conn(db_path)
    try:
        rows = conn.execute(
            """
            SELECT j.rowid, j.site, j.application_url, j.url, d.last_liveness_check_at
            FROM jobs j
            LEFT JOIN job_rating_details d ON d.job_rowid = j.rowid
            WHERE lower(COALESCE(j.apply_status, '')) NOT IN ('applied', 'ignored', 'skipped')
              AND length(trim(COALESCE(j.applied_at, ''))) = 0
            ORDER BY COALESCE(d.last_liveness_check_at, '') ASC, COALESCE(j.fit_score, 0) DESC, j.rowid DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()

    checked = 0
    expired = 0
    live = 0
    now = _utc_now_iso()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=12)

    with httpx.Client(headers=HTTP_HEADERS, timeout=9.0, follow_redirects=True) as http:
        conn = get_db_conn(db_path)
        try:
            for r in rows:
                prev = _parse_iso(r["last_liveness_check_at"])
                if prev and prev > cutoff:
                    continue
                target = (r["application_url"] or r["url"] or "").strip()
                if "linkedin.com" in target.lower():
                    time.sleep(0.35)
                st = check_url_liveness_http(target, r["site"] or "", client=http)
                checked += 1
                conn.execute(
                    """
                    INSERT INTO job_rating_details (job_rowid, last_liveness_check_at, liveness_status, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(job_rowid) DO UPDATE SET
                        last_liveness_check_at = excluded.last_liveness_check_at,
                        liveness_status = excluded.liveness_status,
                        updated_at = excluded.updated_at
                    """,
                    (int(r["rowid"]), now, st, now),
                )
                if st == "expired":
                    conn.execute(
                        "UPDATE jobs SET apply_status = 'ignored', ignore_reason = 'auto:expired_posting' WHERE rowid = ?",
                        (int(r["rowid"]),),
                    )
                    expired += 1
                elif st == "live":
                    live += 1
            conn.commit()
        finally:
            conn.close()
    return {"checked": checked, "live": live, "expired": expired}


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
                if "linkedin.com" in target.lower():
                    time.sleep(0.35)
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

def _deterministic_fit_rating(title: str, location: str, desc: str, salary: str = "") -> JobFitRating:
    from applypilot.candidate_profile import find_disallowed_skills
    matched = extract_matched_skills(f"{title} {desc}")
    core_hits = [s for s in matched if s in ("Go", "Java", "Spring Boot", "Kafka", "Redis", "MySQL", "Distributed Systems", "Microservices")]
    missing = find_disallowed_skills(desc)[:5]
    skills_score = min(40, 12 + len(core_hits) * 6)
    project_hits = sum(1 for k in ("payment", "lending", "bnpl", "reconcil", "settlement", "ledger", "fintech", "checkout", "concurrency", "rate limit") if k in (f"{title} {desc}").lower())
    project_fit = min(25, 10 + project_hits * 5)
    loc_l = (location or "").lower()
    if "bengaluru" in loc_l or "bangalore" in loc_l or "remote india" in loc_l or "india (remote)" in loc_l:
        loc_score, tz_score, tz_note = 15, 10, "IST compatible"
    elif re.search(r"\bindia\b|pune|hyderabad|mumbai|noida|gurgaon|gurugram|chennai", loc_l):
        loc_score, tz_score, tz_note = 12, 10, "IST (relocation/hybrid check)"
    elif any(k in (desc or "").lower() for k in ("us hours", "est overlap", "pst overlap", "eastern time", "pacific time")):
        loc_score, tz_score, tz_note = 10, 4, "US timezone overlap required"
    else:
        loc_score, tz_score, tz_note = 10, 7, "Timezone unspecified (remote)"
    comp_score: int | None = None
    sal_note = "Not listed"
    if salary and str(salary).strip():
        sal_note = str(salary).strip()[:60]
        comp_score = 7
    total_pts = skills_score + project_fit + loc_score + tz_score + (comp_score if comp_score is not None else 5)
    score = max(1, min(10, round(total_pts / 10)))
    verdict: Literal["Good Fit", "Maybe", "Not a Fit"] = (
        "Good Fit" if score >= 7 else ("Maybe" if score >= 5 else "Not a Fit")
    )
    reason = (
        f"Matched skills: {', '.join(matched[:5]) if matched else 'general backend overlap'}. "
        f"Rubric fallback (LLM unavailable)."
    )
    return JobFitRating(
        fit_score=score,
        verdict=verdict,
        reason=reason,
        matched_skills=matched[:6],
        missing_skills=missing,
        skills_score=skills_score,
        project_fit_score=project_fit,
        location_auth_score=loc_score,
        compensation_score=comp_score,
        timezone_score=tz_score,
        timezone_note=tz_note,
        salary_note=sal_note,
    )


def rate_unscored_jobs(
    db_path: Path | str | None = None,
    *,
    limit: int = 25,
    use_llm: bool = True,
    pace_seconds: float = 4.2,
    logger: logging.Logger | None = None,
) -> dict[str, int]:
    from applypilot.candidate_profile import build_candidate_grounding_prompt
    grounding = build_candidate_grounding_prompt(include_concepts=False)
    conn = get_db_conn(db_path)
    try:
        job_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        salary_expr = "salary" if "salary" in job_cols else "'' AS salary"
        rows = conn.execute(
            f"""
            SELECT rowid, title, site, location, {salary_expr}, full_description, description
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
            salary = (r["salary"] or "").strip()
            desc = (r["full_description"] or r["description"] or "").strip()

            rating: JobFitRating | None = None
            if client is not None:
                if idx > 0 and pace_seconds > 0:
                    time.sleep(pace_seconds)
                prompt = (
                    "Evaluate this job strictly against Deepak's canonical profile and limitations.\n"
                    "Score the 5 rubric dimensions honestly:\n"
                    "- skills_score (0-40): overlap with Go/Java/Spring Boot/Kafka/Redis/MySQL (penalize heavily if core stack is in LIMITATIONS).\n"
                    "- project_fit_score (0-25): relevance to reconciliation, payments, lending, high-throughput APIs, distributed systems.\n"
                    "- location_auth_score (0-15): 15 for Bengaluru/Remote India, 12 for Pune/Hyd/other India, 10 for worldwide remote, 0 if restricted.\n"
                    "- compensation_score (0-10 or null): leave null and salary_note='Not listed' if no salary appears in JD/metadata. Compare against 18-30 LPA target if listed.\n"
                    "- timezone_score (0-10): 10 for IST/India, 7 for async worldwide, 3-5 if US EST/PST synchronous night overlap required.\n"
                    "- fit_score (1-10) reflecting overall fit (Good Fit >=7, Maybe 5-6, Not a Fit <=4).\n"
                    "- missing_skills: list genuine gaps from the JD (especially items from LIMITATIONS).\n"
                    "- Keep reason to 2 crisp, honest sentences.\n\n"
                    f"CANDIDATE MASTER PROFILE:\n{grounding}\n\n"
                    f"JOB:\nTitle: {title}\nCompany: {comp}\nLocation: {loc}\nSalary field: {salary or 'Not listed'}\nDescription:\n{desc[:6000]}"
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
                rating = _deterministic_fit_rating(title, loc, desc, salary=salary)

            ref_msg = build_referral_message(title, comp, rating.matched_skills)
            rubric_payload = {
                "skills": rating.skills_score,
                "project_fit": rating.project_fit_score,
                "location_auth": rating.location_auth_score,
                "compensation": rating.compensation_score,
                "timezone": rating.timezone_score,
                "timezone_note": rating.timezone_note,
                "salary_note": rating.salary_note,
            }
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
                    job_rowid, verdict, matched_skills_json, missing_skills_json,
                    referral_message, skills_score, project_fit_score, location_auth_score,
                    compensation_score, timezone_score, timezone_note, salary_note, rubric_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_rowid) DO UPDATE SET
                    verdict = excluded.verdict,
                    matched_skills_json = excluded.matched_skills_json,
                    missing_skills_json = excluded.missing_skills_json,
                    referral_message = excluded.referral_message,
                    skills_score = excluded.skills_score,
                    project_fit_score = excluded.project_fit_score,
                    location_auth_score = excluded.location_auth_score,
                    compensation_score = excluded.compensation_score,
                    timezone_score = excluded.timezone_score,
                    timezone_note = excluded.timezone_note,
                    salary_note = excluded.salary_note,
                    rubric_json = excluded.rubric_json,
                    updated_at = excluded.updated_at
                """,
                (
                    int(r["rowid"]),
                    rating.verdict,
                    json.dumps(rating.matched_skills),
                    json.dumps(rating.missing_skills),
                    ref_msg,
                    rating.skills_score,
                    rating.project_fit_score,
                    rating.location_auth_score,
                    rating.compensation_score,
                    rating.timezone_score,
                    rating.timezone_note,
                    rating.salary_note,
                    json.dumps(rubric_payload),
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

            dup_res = mark_duplicate_applied_jobs(db_path)
            steps["dedup"] = {"status": "ok", **dup_res}
            logger.info("[dedup] Ignored=%d duplicates, company_notes=%d", dup_res["deduped"], dup_res["company_notes"])

            live_res = verify_active_jobs_liveness(db_path, limit=25)
            steps["verify_live"] = {"status": "ok", **live_res}
            logger.info("[verify_live] checked=%d live=%d expired=%d", live_res["checked"], live_res["live"], live_res["expired"])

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
                d.skills_score, d.project_fit_score, d.location_auth_score,
                d.compensation_score, d.timezone_score, d.timezone_note,
                d.salary_note, d.liveness_status, d.prior_company_note,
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
                "discovered_at": (r["discovered_at"] or "").strip(),
                "date_posted": (r["date_posted"] or "").strip(),
                "freshness_label": _format_freshness_label(r["date_posted"], r["discovered_at"]),
                "num_applicants": r["num_applicants"],
                "jd_len": int(r["jd_len"] or 0),
                "has_jd": int(r["jd_len"] or 0) >= 120,
                "fit_score": score if score > 0 else None,
                "verdict": verdict,
                "reason": (r["score_reasoning"] or "").strip(),
                "matched_skills": matched[:5] if isinstance(matched, list) else [],
                "missing_skills": missing[:4] if isinstance(missing, list) else [],
                "rubric": {
                    "skills": r["skills_score"],
                    "project_fit": r["project_fit_score"],
                    "location_auth": r["location_auth_score"],
                    "compensation": r["compensation_score"],
                    "timezone": r["timezone_score"],
                } if r["skills_score"] is not None else None,
                "timezone_note": (r["timezone_note"] or "").strip(),
                "salary_note": (r["salary_note"] or "").strip(),
                "liveness_status": (r["liveness_status"] or "").strip(),
                "prior_company_note": (r["prior_company_note"] or "").strip(),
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
