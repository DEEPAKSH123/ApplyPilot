"""Agent 2: Fresh Job Scout.

Mirrors `D:\\Youtube agents\\agent_trending.py` -> `trending_candidates.json`.
Reads `candidate_strategy_profile.json` written by Agent 1, enforces Deepak's
strict hard guardrails (0–4 YOE, India/Worldwide remote, backend stack, clean URL
and company name), ranks fresh high-fit outliers, and writes atomic JSON + DB rows.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from applypilot.config import APP_DIR, DB_PATH
from applypilot.multi_agent.contracts import (
    SCOUTED_CANDIDATES_FILE,
    STRATEGY_PROFILE_FILE,
    ScoutedJob,
    atomic_write_json,
    ensure_multi_agent_dirs,
    load_json_safe,
)
from applypilot.multi_agent.lifecycle_db import (
    get_lifecycle_connection,
    upsert_job_lifecycle,
)
from applypilot.scoring.router import classify_channel_bucket, classify_profile

log = logging.getLogger(__name__)

BANNED_TITLE_PATTERNS = (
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
    r"\bsre\b",
    r"\bdata scientist\b",
    r"\bdata engineer\b",
    r"\bintern\b",
    r"\binternship\b",
    r"\bapprentice\b",
    r"\btrainee\b",
    r"\bshared target job\b",
)

BAD_COMPANY_TOKENS = {
    "",
    "none",
    "null",
    "unknown",
    "company",
    "department:",
    "department",
    "linkedin",
    "indeed",
    "glassdoor",
    "n/a",
    "na",
}

REJECT_LOCATION_MARKERS = (
    "united states",
    "usa",
    "us-remote",
    "us remote",
    "us - remote",
    "remote-us",
    "remote - us",
    "remote, usa",
    "remote - usa",
    "united states only",
    "uk only",
    "europe only",
    "canada",
    "ontario",
    "quebec",
    "san francisco",
    "seattle",
    "new york",
    "california",
    "texas",
    "chicago",
    "boston",
    "austin",
    "mexico",
    "brazil",
    "germany only",
    "london",
)

ACCEPT_LOCATION_MARKERS = (
    "bengaluru",
    "bangalore",
    "pune",
    "hyderabad",
    "india",
    "remote",
    "worldwide",
    "anywhere",
    "mumbai",
    "gurgaon",
    "gurugram",
    "noida",
    "chennai",
    "delhi",
)

BACKEND_TARGET_KEYWORDS = (
    "backend",
    "back-end",
    "back end",
    "java",
    "spring boot",
    "springboot",
    "golang",
    "go ",
    "go developer",
    "software engineer",
    "software development engineer",
    "sde",
    "full stack",
    "fullstack",
    "full-stack",
    "distributed",
    "microservices",
    "kafka",
    "redis",
    "platform engineer",
    "api engineer",
    "ai engineer",
    "llm",
    "agentic",
    "forward deployed",
)

REFERRAL_STRATEGIES = {"kadegree_community", "whatsapp_community", "telegram_channel", "linkedin_post"}

_YOE_RANGE_RE = re.compile(
    r"\b(\d{1,2})\s*(?:\+|to|-|–|—)\s*(\d{1,2})?\s*(?:years?|yrs?)(?:\s+of)?(?:\s+experience)?",
    re.I,
)
_YOE_MIN_RE = re.compile(
    r"\b(?:minimum|min\.?|at least|over|more than)\s+(\d{1,2})\+?\s*(?:years?|yrs?)",
    re.I,
)


def is_valid_http_url(url: str | None) -> bool:
    if not url:
        return False
    cleaned = str(url).strip()
    if cleaned.lower() in ("none", "null", "", "http://none/", "http://none", "none/"):
        return False
    return cleaned.startswith("http://") or cleaned.startswith("https://")


def check_experience_exceeds(text: str | None, max_years: int = 4) -> tuple[bool, str]:
    """Return `(exceeds, reason)` if text explicitly requires more than `max_years` YOE."""
    if not text:
        return False, ""
    for m in _YOE_RANGE_RE.finditer(text):
        lo = int(m.group(1))
        if max_years < lo <= 20:
            return True, f"Requires {m.group(0).strip()} (> {max_years} YOE limit)"
    for m in _YOE_MIN_RE.finditer(text):
        lo = int(m.group(1))
        if max_years < lo <= 20:
            return True, f"Requires {m.group(0).strip()} (> {max_years} YOE limit)"
    return False, ""


def is_bad_company_name(company: str | None) -> bool:
    c = (company or "").strip().lower()
    if c in BAD_COMPANY_TOKENS:
        return True
    if c.endswith(":") or len(c) < 2:
        return True
    return False


def is_title_banned(title: str | None) -> tuple[bool, str]:
    t = (title or "").strip()
    if not t:
        return True, "Empty job title"
    for pat in BANNED_TITLE_PATTERNS:
        m = re.search(pat, t, re.I)
        if m:
            return True, f"Banned title token '{m.group(0)}'"
    return False, ""


def is_location_allowed(location: str | None) -> tuple[bool, str]:
    loc = (location or "").strip().lower()
    if not loc:
        return False, "Missing location"
    for bad in REJECT_LOCATION_MARKERS:
        if bad in loc and "india" not in loc:
            return False, f"Restricted location '{location}'"
    for ok in ACCEPT_LOCATION_MARKERS:
        if ok in loc:
            return True, ""
    return False, f"Location outside target regions ('{location}')"


def is_backend_role(title: str | None, description: str | None = "") -> bool:
    title_l = (title or "").lower()
    if any(k in title_l for k in BACKEND_TARGET_KEYWORDS):
        return True
    desc_l = (description or "").lower()
    hits = sum(1 for k in ("java", "golang", "spring boot", "kafka", "redis", "microservices", "distributed systems") if k in desc_l)
    return hits >= 2


def extract_matched_skills(text: str) -> list[str]:
    canonical = (
        "Go", "Java", "Spring Boot", "Kafka", "Redis", "MySQL",
        "Distributed Systems", "Microservices", "GCP", "BigQuery",
        "Docker", "Python", "SQL", "REST APIs", "Concurrency",
    )
    low = (text or "").lower()
    found = []
    for sk in canonical:
        needle = sk.lower()
        if sk == "Go":
            if re.search(r"\b(go|golang)\b", low):
                found.append("Go")
        elif needle in low:
            found.append(sk)
    return found


def evaluate_job_guardrails(row: dict[str, Any], max_years: int = 4) -> tuple[bool, list[str]]:
    """Run all deterministic candidate guardrails against a job dict."""
    reasons: list[str] = []
    target_url = (row.get("application_url") or row.get("url") or "").strip()
    if not is_valid_http_url(target_url):
        reasons.append("Invalid or missing URL")

    if is_bad_company_name(row.get("site")):
        reasons.append(f"Invalid company name '{row.get('site')}'")

    banned, b_reason = is_title_banned(row.get("title"))
    if banned:
        reasons.append(b_reason)

    loc_ok, l_reason = is_location_allowed(row.get("location"))
    if not loc_ok:
        reasons.append(l_reason)

    desc = f"{row.get('full_description') or ''} {row.get('description') or ''}"
    exp_bad, e_reason = check_experience_exceeds(f"{row.get('title') or ''}. {desc[:2500]}", max_years=max_years)
    if exp_bad:
        reasons.append(e_reason)

    if not is_backend_role(row.get("title"), desc):
        reasons.append("Does not match backend / Java / Go / SDE / AI engineering focus")

    return (len(reasons) == 0), reasons


def _resolve_existing_file(raw_path: str | None) -> str:
    if not raw_path:
        return ""
    p = Path(str(raw_path))
    if p.is_absolute() and p.is_file():
        return str(p)
    cand = APP_DIR / p
    if cand.is_file():
        return str(cand)
    return ""


def _freshness_bonus(discovered_at: str | None) -> float:
    if not discovered_at:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(discovered_at).replace("Z", "+00:00"))
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
        if hours <= 4:
            return 1.5
        if hours <= 24:
            return 1.0
        if hours <= 72:
            return 0.5
        return 0.0
    except Exception:
        return 0.0


def scout_jobs(
    *,
    db_path: Path | str | None = None,
    strategy_profile: dict[str, Any] | None = None,
    limit: int = 15,
    max_years: int = 4,
    include_community: bool = True,
) -> list[ScoutedJob]:
    """Select and rank clean, guardrail-verified job candidates from `applypilot.db`."""
    winning_sources = {str(s).lower() for s in (strategy_profile or {}).get("winning_sources", [])}
    avoid_sources = {str(s).lower() for s in (strategy_profile or {}).get("avoid_sources", [])}

    conn = get_lifecycle_connection(db_path or DB_PATH)
    try:
        has_jobs = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone()
        if not has_jobs:
            return []

        rejected_ids = {
            int(r[0])
            for r in conn.execute(
                "SELECT job_rowid FROM agent_job_lifecycle WHERE hitl_status = 'rejected' OR state = 'applied'"
            ).fetchall()
        }

        rows = conn.execute(
            """
            SELECT rowid, url, application_url, title, site, location, strategy,
                   discovered_at, fit_score, description, full_description,
                   tailored_resume_path, cover_letter_path, apply_status, applied_at,
                   num_applicants, matched_profile, channel_bucket
            FROM jobs
            WHERE (applied_at IS NULL OR length(trim(applied_at)) = 0)
              AND (apply_status IS NULL OR lower(apply_status) NOT IN ('applied', 'ignored', 'declined', 'rejected', 'no_url'))
            ORDER BY COALESCE(fit_score, 0) DESC, discovered_at DESC, rowid DESC
            LIMIT 600
            """
        ).fetchall()
    finally:
        conn.close()

    candidates: list[ScoutedJob] = []
    seen_fingerprints: set[tuple[str, str]] = set()

    for r in rows:
        rowid = int(r["rowid"])
        if rowid in rejected_ids:
            continue
        row_dict = dict(r)
        strategy_l = (row_dict.get("strategy") or "").lower()
        is_comm = strategy_l in REFERRAL_STRATEGIES or "kadegree.in/openings" in (row_dict.get("application_url") or row_dict.get("url") or "").lower()
        if is_comm and not include_community:
            continue

        ok, _ = evaluate_job_guardrails(row_dict, max_years=max_years)
        if not ok:
            continue

        comp = str(row_dict.get("site") or "").strip()
        title = str(row_dict.get("title") or "").strip()
        fp = (comp.lower(), re.sub(r"[^a-z0-9]+", "", title.lower())[:32])
        if fp in seen_fingerprints:
            continue
        seen_fingerprints.add(fp)

        desc = str(row_dict.get("full_description") or row_dict.get("description") or "")
        matched_skills = extract_matched_skills(f"{title} {desc}")
        fit = int(row_dict.get("fit_score") or 0)
        num_app = row_dict.get("num_applicants")
        try:
            num_app = int(num_app) if num_app is not None else None
        except (TypeError, ValueError):
            num_app = None

        resume_abs = _resolve_existing_file(row_dict.get("tailored_resume_path"))
        cover_abs = _resolve_existing_file(row_dict.get("cover_letter_path"))
        has_tailored = bool(resume_abs)

        score = float(fit if fit > 0 else 5)
        score += min(len(matched_skills) * 0.4, 2.0)
        score += _freshness_bonus(row_dict.get("discovered_at"))
        if has_tailored:
            score += 0.8
        if num_app is not None:
            if num_app < 50:
                score += 1.2
            elif num_app < 200:
                score += 0.6
            elif num_app > 500:
                score -= 1.0
        target_url = str(row_dict.get("application_url") or row_dict.get("url") or "").strip()
        if any(w in target_url.lower() or w in strategy_l for w in winning_sources if w):
            score += 0.7
        if any(a in target_url.lower() or a in strategy_l for a in avoid_sources if a):
            score -= 0.5
        if is_comm:
            score += 0.2  # slight boost for referral community visibility

        risk_flags: list[str] = []
        if num_app is not None and num_app >= 200:
            risk_flags.append(f"High applicant count ({num_app})")
        if not desc.strip():
            risk_flags.append("Thin JD text in DB")
        if is_comm:
            risk_flags.append("Referral/community link — manual apply or DM recommended")

        reasons = []
        if fit >= 7:
            reasons.append(f"Strong fit_score {fit}/10")
        elif fit > 0:
            reasons.append(f"fit_score {fit}/10")
        if matched_skills:
            reasons.append(f"Stack match: {', '.join(matched_skills[:4])}")
        if num_app is not None and num_app < 200:
            reasons.append(f"Low competition ({num_app} applicants)")
        if has_tailored:
            reasons.append("Tailored resume PDF ready")
        if is_comm:
            reasons.append("Community referral opening")
        if not reasons:
            reasons.append("Passes 0–4 YOE, India/remote & backend guardrails")

        matched_profile = (row_dict.get("matched_profile") or "").strip() or classify_profile(title, desc)
        bucket = (row_dict.get("channel_bucket") or "").strip() or classify_channel_bucket(
            strategy_l, target_url, comp
        )

        candidates.append(
            ScoutedJob(
                rowid=rowid,
                url=str(row_dict.get("url") or target_url),
                application_url=target_url,
                title=title,
                company=comp,
                location=str(row_dict.get("location") or ""),
                site=comp,
                strategy=strategy_l,
                matched_profile=matched_profile,
                bucket=bucket,
                fit_score=fit,
                scout_score=round(score, 2),
                num_applicants=num_app,
                discovered_at=str(row_dict.get("discovered_at") or ""),
                is_referral_community=is_comm,
                has_tailored_resume=has_tailored,
                tailored_resume_path=resume_abs,
                cover_letter_path=cover_abs,
                matched_skills=matched_skills,
                why_chosen="; ".join(reasons),
                risk_flags=risk_flags,
                description_excerpt=re.sub(r"\s+", " ", desc).strip()[:700],
            )
        )

    candidates.sort(key=lambda c: (-c.scout_score, -c.fit_score, c.is_referral_community, -c.rowid))
    return candidates[:limit]


def run_scout_agent(
    *,
    strategy_path: Path = STRATEGY_PROFILE_FILE,
    output_path: Path = SCOUTED_CANDIDATES_FILE,
    db_path: Path | str | None = None,
    limit: int = 15,
    max_years: int = 4,
    run_live_discover: bool = False,
) -> list[ScoutedJob]:
    ensure_multi_agent_dirs()
    if run_live_discover:
        try:
            from applypilot.discovery.multi_incognito import run_fresh_incognito_multisource_scan
            run_fresh_incognito_multisource_scan(linkedin_hours=4, indeed_days=1, run_ats=True, workers=3)
        except Exception as exc:
            log.warning("Live incognito discovery warning (continuing with existing DB): %s", exc)

    strategy_profile = load_json_safe(strategy_path, {})
    scouted = scout_jobs(
        db_path=db_path,
        strategy_profile=strategy_profile,
        limit=limit,
        max_years=max_years,
    )
    atomic_write_json(output_path, scouted)

    conn = get_lifecycle_connection(db_path or DB_PATH)
    try:
        for job in scouted:
            existing = conn.execute(
                "SELECT state, hitl_status FROM agent_job_lifecycle WHERE job_rowid = ?",
                (job.rowid,),
            ).fetchone()
            preserve_state = existing and existing["state"] in ("crafted", "optimized", "prefilled", "applied")
            upsert_job_lifecycle(
                conn,
                job.rowid,
                job_url=job.url,
                application_url=job.application_url,
                title=job.title,
                company=job.company,
                location=job.location,
                matched_profile=job.matched_profile,
                bucket=job.bucket,
                state=None if preserve_state else "shortlisted",
                is_referral_community=1 if job.is_referral_community else 0,
                scout_score=job.scout_score,
                fit_score=job.fit_score,
                num_applicants=job.num_applicants,
                why_chosen=job.why_chosen,
                risk_flags_json=json.dumps(job.risk_flags),
                resume_path=job.tailored_resume_path or None,
                cover_letter_path=job.cover_letter_path or None,
            )
    finally:
        conn.close()
    return scouted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent 2: Fresh Job Scout")
    parser.add_argument("--strategy", default=str(STRATEGY_PROFILE_FILE))
    parser.add_argument("--output", default=str(SCOUTED_CANDIDATES_FILE))
    parser.add_argument("--limit", type=int, default=15)
    parser.add_argument("--max-years", type=int, default=4)
    parser.add_argument("--discover", action="store_true", help="Run live incognito discovery before scouting")
    args = parser.parse_args(argv)

    jobs = run_scout_agent(
        strategy_path=Path(args.strategy),
        output_path=Path(args.output),
        limit=args.limit,
        max_years=args.max_years,
        run_live_discover=args.discover,
    )
    print(f"[Agent 2 Scout] Shortlisted {len(jobs)} clean candidates -> {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
