"""Step 1: Automatic + Manual Job Search Runner.

Runs configured job discovery sources independently (one failing source never
breaks the others), tracks live per-source progress in `search_state.json`,
and reads discovered jobs cleanly from `applypilot.db`.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from applypilot.config import DB_PATH
from applypilot.multi_agent.contracts import (
    MULTI_AGENT_DIR,
    atomic_write_json,
    ensure_multi_agent_dirs,
    load_json_safe,
)
from applypilot.multi_agent.lifecycle_db import get_lifecycle_connection

log = logging.getLogger(__name__)

SEARCH_STATE_FILE = MULTI_AGENT_DIR / "search_state.json"

ALL_SOURCES = ("ats", "linkedin", "indeed", "workday")
SOURCE_LABELS = {
    "ats": "Direct ATS",
    "linkedin": "LinkedIn Fresh",
    "indeed": "Indeed India",
    "workday": "Workday",
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "auto_search_enabled": True,
    "auto_search_cooldown_minutes": 60,
    "linkedin_hours": 8,
    "enabled_sources": ["ats", "linkedin", "indeed", "workday"],
}

_SEARCH_LOCK = threading.Lock()
_LIVE_STATE: dict[str, Any] | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _empty_source_results() -> dict[str, dict[str, Any]]:
    return {
        src: {"label": SOURCE_LABELS[src], "status": "idle", "found": 0, "new": 0, "duration_sec": 0.0, "error": ""}
        for src in ALL_SOURCES
    }


def _load_state() -> dict[str, Any]:
    ensure_multi_agent_dirs()
    saved = load_json_safe(SEARCH_STATE_FILE, {}) or {}
    settings = {**DEFAULT_SETTINGS, **(saved.get("settings") or {})}
    source_results = _empty_source_results()
    for src, vals in (saved.get("source_results") or {}).items():
        if src in source_results and isinstance(vals, dict):
            source_results[src].update(vals)
            if source_results[src].get("status") == "running":
                source_results[src]["status"] = "idle"
    return {
        "is_running": False,
        "trigger": saved.get("trigger") or "",
        "started_at": saved.get("started_at") or "",
        "finished_at": saved.get("finished_at") or "",
        "total_found": int(saved.get("total_found") or 0),
        "total_new": int(saved.get("total_new") or 0),
        "source_results": source_results,
        "settings": settings,
        "last_error": saved.get("last_error") or "",
    }


def _get_state_ref() -> dict[str, Any]:
    global _LIVE_STATE
    if _LIVE_STATE is None:
        _LIVE_STATE = _load_state()
    return _LIVE_STATE


def get_search_state() -> dict[str, Any]:
    with _SEARCH_LOCK:
        st = _get_state_ref()
        return {
            **st,
            "settings": dict(st["settings"]),
            "source_results": {k: dict(v) for k, v in st["source_results"].items()},
        }


def update_search_settings(
    *,
    auto_search_enabled: bool | None = None,
    auto_search_cooldown_minutes: int | None = None,
    linkedin_hours: int | None = None,
    enabled_sources: list[str] | None = None,
) -> dict[str, Any]:
    with _SEARCH_LOCK:
        st = _get_state_ref()
        cfg = st["settings"]
        if auto_search_enabled is not None:
            cfg["auto_search_enabled"] = bool(auto_search_enabled)
        if auto_search_cooldown_minutes is not None:
            cfg["auto_search_cooldown_minutes"] = max(5, min(int(auto_search_cooldown_minutes), 1440))
        if linkedin_hours is not None:
            cfg["linkedin_hours"] = max(1, min(int(linkedin_hours), 72))
        if enabled_sources is not None:
            valid = [s for s in enabled_sources if s in ALL_SOURCES]
            cfg["enabled_sources"] = valid or list(ALL_SOURCES)
        atomic_write_json(SEARCH_STATE_FILE, st)
        return dict(cfg)


def _should_auto_search(state: dict[str, Any]) -> bool:
    cfg = state.get("settings") or {}
    if not cfg.get("auto_search_enabled", True):
        return False
    if state.get("is_running"):
        return False
    finished = (state.get("finished_at") or "").strip()
    if not finished:
        return True
    try:
        dt = datetime.fromisoformat(finished.replace("Z", "+00:00"))
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        age_min = (datetime.now(timezone.utc) - dt).total_seconds() / 60.0
        return age_min >= float(cfg.get("auto_search_cooldown_minutes", 60))
    except ValueError:
        return True


def _run_source_default(src: str, linkedin_hours: int) -> dict[str, Any]:
    if src == "ats":
        from applypilot.discovery.ats import run_ats_discovery
        res = run_ats_discovery(workers=4)
        return {"found": int(res.get("found") or 0), "new": int(res.get("new") or 0)}
    if src == "linkedin":
        from applypilot.networking.linkedin import scan_linkedin_incognito_recent_jobs
        res = scan_linkedin_incognito_recent_jobs(
            hours_old=linkedin_hours, max_pages=2, max_applicants=200
        )
        return {
            "found": int(res.get("total_found") or res.get("found") or 0),
            "new": int(res.get("new_jobs_added") or res.get("new") or 0),
        }
    if src == "indeed":
        from applypilot.discovery.indeed_incognito import scan_indeed_incognito_recent_jobs
        res = scan_indeed_incognito_recent_jobs(fromage_days=1, max_pages_per_query=2)
        return {
            "found": int(res.get("total_found") or res.get("found") or 0),
            "new": int(res.get("new_jobs_added") or res.get("new") or 0),
        }
    if src == "workday":
        from applypilot.discovery.workday import run_workday_discovery
        res = run_workday_discovery(workers=4)
        return {"found": int(res.get("found") or 0), "new": int(res.get("new") or 0)}
    raise ValueError(f"Unknown source: {src}")


def start_search_run(
    *,
    trigger: str = "manual",
    sources: list[str] | None = None,
    linkedin_hours: int | None = None,
    source_runner: Callable[[str, int], dict[str, Any]] | None = None,
    blocking: bool = False,
) -> tuple[bool, str]:
    """Start a background (or blocking, for tests) job search across enabled sources."""
    with _SEARCH_LOCK:
        st = _get_state_ref()
        if st["is_running"]:
            return False, "Job search is already running."

        if trigger == "auto" and not _should_auto_search(st):
            return False, "Auto-search skipped (recent run still fresh or disabled)."

        chosen = [s for s in (sources or st["settings"].get("enabled_sources") or ALL_SOURCES) if s in ALL_SOURCES]
        if not chosen:
            return False, "Select at least one job source."

        hours = int(linkedin_hours or st["settings"].get("linkedin_hours") or 8)
        st["is_running"] = True
        st["trigger"] = trigger
        st["started_at"] = _utc_now_iso()
        st["finished_at"] = ""
        st["total_found"] = 0
        st["total_new"] = 0
        st["last_error"] = ""
        for src in ALL_SOURCES:
            st["source_results"][src] = {
                "label": SOURCE_LABELS[src],
                "status": "running" if src in chosen else "skipped",
                "found": 0,
                "new": 0,
                "duration_sec": 0.0,
                "error": "",
            }
        atomic_write_json(SEARCH_STATE_FILE, st)

    runner_fn = source_runner or _run_source_default

    def _execute() -> None:
        total_found = 0
        total_new = 0
        errors: list[str] = []
        for src in chosen:
            t0 = time.monotonic()
            try:
                res = runner_fn(src, hours)
                found = int(res.get("found") or 0)
                new = int(res.get("new") or 0)
                elapsed = round(time.monotonic() - t0, 1)
                total_found += found
                total_new += new
                with _SEARCH_LOCK:
                    st = _get_state_ref()
                    st["source_results"][src] = {
                        "label": SOURCE_LABELS[src],
                        "status": "ok",
                        "found": found,
                        "new": new,
                        "duration_sec": elapsed,
                        "error": "",
                    }
                    st["total_found"] = total_found
                    st["total_new"] = total_new
                    atomic_write_json(SEARCH_STATE_FILE, st)
            except Exception as exc:
                elapsed = round(time.monotonic() - t0, 1)
                err_msg = str(exc)[:220]
                errors.append(f"{src}: {err_msg}")
                log.warning("Search source '%s' failed: %s", src, err_msg)
                with _SEARCH_LOCK:
                    st = _get_state_ref()
                    st["source_results"][src] = {
                        "label": SOURCE_LABELS[src],
                        "status": "error",
                        "found": 0,
                        "new": 0,
                        "duration_sec": elapsed,
                        "error": err_msg,
                    }
                    atomic_write_json(SEARCH_STATE_FILE, st)

        with _SEARCH_LOCK:
            st = _get_state_ref()
            st["is_running"] = False
            st["finished_at"] = _utc_now_iso()
            st["total_found"] = total_found
            st["total_new"] = total_new
            st["last_error"] = " | ".join(errors)
            atomic_write_json(SEARCH_STATE_FILE, st)

    if blocking:
        _execute()
    else:
        threading.Thread(target=_execute, daemon=True, name="simple-job-search").start()

    return True, f"Started {trigger} search ({', '.join(SOURCE_LABELS[s] for s in chosen)})"


def maybe_trigger_auto_search() -> dict[str, Any]:
    """Called when the UI opens — triggers a background search only if cooldown elapsed."""
    ok, msg = start_search_run(trigger="auto")
    return {"triggered": ok, "message": msg}


def list_recent_jobs(
    db_path: Path | str | None = None,
    *,
    limit: int = 80,
    source: str = "",
    query: str = "",
    only_with_jd: bool = False,
    include_applied: bool = False,
    max_age_days: int = 7,
) -> dict[str, Any]:
    """Return clean discovered jobs (default: last 7 days, unapplied) from `applypilot.db`."""
    from datetime import timedelta

    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    conn = get_lifecycle_connection(db_path or DB_PATH)
    try:
        has_jobs = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone()
        if not has_jobs:
            return {"summary": {"total_jobs": 0, "with_jd": 0, "rated": 0, "tailored": 0, "applied": 0}, "jobs": []}

        summary_row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN lower(COALESCE(apply_status, '')) != 'applied' AND length(trim(COALESCE(applied_at, ''))) = 0 THEN 1 ELSE 0 END) AS total_jobs,
                SUM(CASE WHEN length(trim(COALESCE(full_description, description, ''))) >= 120 AND lower(COALESCE(apply_status, '')) != 'applied' AND length(trim(COALESCE(applied_at, ''))) = 0 THEN 1 ELSE 0 END) AS with_jd,
                SUM(CASE WHEN fit_score IS NOT NULL AND fit_score > 0 AND lower(COALESCE(apply_status, '')) != 'applied' AND length(trim(COALESCE(applied_at, ''))) = 0 THEN 1 ELSE 0 END) AS rated,
                SUM(CASE WHEN tailored_resume_path IS NOT NULL AND length(trim(tailored_resume_path)) > 0 AND lower(COALESCE(apply_status, '')) != 'applied' AND length(trim(COALESCE(applied_at, ''))) = 0 THEN 1 ELSE 0 END) AS tailored,
                SUM(CASE WHEN lower(COALESCE(apply_status, '')) = 'applied' OR length(trim(COALESCE(applied_at, ''))) > 0 THEN 1 ELSE 0 END) AS applied
            FROM jobs
            """
        ).fetchone()

        clauses = [
            "(COALESCE(application_url, url, '') LIKE 'http://%' OR COALESCE(application_url, url, '') LIKE 'https://%')",
            "lower(COALESCE(apply_status, '')) NOT IN ('ignored', 'no_url')",
        ]
        params: list[Any] = []
        if not include_applied:
            clauses.append("lower(COALESCE(apply_status, '')) != 'applied'")
            clauses.append("length(trim(COALESCE(applied_at, ''))) = 0")
            clauses.append("COALESCE(date_posted, discovered_at, '') >= ?")
            params.append(cutoff_iso[:10])
        if source.strip():
            clauses.append("lower(COALESCE(strategy, '')) LIKE ?")
            params.append(f"%{source.strip().lower()}%")
        if query.strip():
            like = f"%{query.strip().lower()}%"
            clauses.append("(lower(COALESCE(title, '')) LIKE ? OR lower(COALESCE(site, '')) LIKE ? OR lower(COALESCE(location, '')) LIKE ?)")
            params.extend([like, like, like])
        if only_with_jd:
            clauses.append("length(trim(COALESCE(full_description, description, ''))) >= 120")

        params.append(max(1, min(int(limit), 250)))
        rows = conn.execute(
            f"""
            SELECT
                rowid, title, site, location, url, application_url, strategy,
                discovered_at, date_posted, num_applicants, fit_score,
                tailored_resume_path, apply_status, applied_at, referral_status,
                length(trim(COALESCE(full_description, description, ''))) AS jd_len
            FROM jobs
            WHERE {' AND '.join(clauses)}
            ORDER BY COALESCE(discovered_at, '') DESC, rowid DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    jobs: list[dict[str, Any]] = []
    for r in rows:
        target_url = (r["application_url"] or r["url"] or "").strip()
        if not (target_url.startswith("http://") or target_url.startswith("https://")):
            continue
        jd_len = int(r["jd_len"] or 0)
        jobs.append(
            {
                "rowid": int(r["rowid"]),
                "title": (r["title"] or "Untitled Role").strip(),
                "company": (r["site"] or "").strip(),
                "location": (r["location"] or "").strip(),
                "url": target_url,
                "strategy": (r["strategy"] or "").strip(),
                "discovered_at": (r["discovered_at"] or r["date_posted"] or "").strip(),
                "num_applicants": r["num_applicants"],
                "jd_len": jd_len,
                "has_jd": jd_len >= 120,
                "fit_score": r["fit_score"],
                "has_tailored_resume": bool((r["tailored_resume_path"] or "").strip()),
                "apply_status": (r["apply_status"] or "").strip(),
                "applied_at": (r["applied_at"] or "").strip(),
                "referral_status": (r["referral_status"] or "").strip(),
            }
        )

    return {
        "summary": {
            "total_jobs": int(summary_row["total_jobs"] or 0),
            "with_jd": int(summary_row["with_jd"] or 0),
            "rated": int(summary_row["rated"] or 0),
            "tailored": int(summary_row["tailored"] or 0),
            "applied": int(summary_row["applied"] or 0),
        },
        "jobs": jobs,
    }
