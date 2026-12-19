"""Agent 1: Funnel Analytics & Strategy Learner.

Mirrors `D:\\Youtube agents\\agent_analytics.py` -> `channel_profile.json`.
Analyzes real outcomes from `applypilot.db` (`jobs` + `application_responses`)
to compute winning/weak channels, top skills, turnaround speed, and strategy
takeaways that downstream agents (Scout, Crafter, Critic) read automatically.
"""

from __future__ import annotations

import argparse
import json
import logging
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from applypilot.config import DB_PATH
from applypilot.multi_agent.contracts import (
    STRATEGY_PROFILE_FILE,
    CandidateLearningProfile,
    SourceStat,
    atomic_write_json,
    call_gemini_structured,
    ensure_multi_agent_dirs,
    get_genai_client,
)
from applypilot.multi_agent.lifecycle_db import (
    get_lifecycle_connection,
    save_learning_snapshot,
    utc_now_iso,
)
from applypilot.scoring.router import classify_profile

log = logging.getLogger(__name__)


class _StrategyTakeawaysPayload(BaseModel):
    winning_patterns: list[str] = Field(default_factory=list)
    avoid_patterns: list[str] = Field(default_factory=list)
    strategy_takeaways: str = ""


def _parse_iso_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%a, %d %b %Y %H:%M:%S %z"):
            try:
                dt = datetime.strptime(text[:31], fmt)
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _canonical_source(strategy: str | None, url: str | None, site: str | None) -> str:
    s = (strategy or "").strip().lower()
    u = (url or "").lower()
    if "greenhouse" in u or "greenhouse" in s:
        return "greenhouse"
    if "lever.co" in u or "lever" in s:
        return "lever"
    if "smartrecruiters" in u:
        return "smartrecruiters"
    if "myworkdayjobs" in u or "workday" in s:
        return "workday"
    if "kadegree" in s or "kadegree" in u:
        return "kadegree_community"
    if "linkedin_post" in s:
        return "linkedin_post"
    if "whatsapp" in s:
        return "whatsapp"
    if "telegram" in s:
        return "telegram"
    if "google_form" in s or "forms.gle" in u or "docs.google.com/forms" in u:
        return "startup_form"
    if "linkedin.com" in u or (site or "").lower() == "linkedin":
        return "linkedin"
    if "indeed" in u or (site or "").lower() == "indeed":
        return "indeed"
    return s or (site or "other").lower()[:30]


def _default_strategy_takeaways(
    source_stats: list[SourceStat],
    top_stacks: list[str],
    winning_sources: list[str],
    avoid_sources: list[str],
    response_rate: float,
) -> tuple[list[str], list[str], str]:
    wins = []
    if winning_sources:
        wins.append(f"Prioritize high-converting channels: {', '.join(winning_sources[:3])}.")
    if top_stacks:
        wins.append(f"Emphasize high-demand stack proof: {', '.join(top_stacks[:5])}.")
    wins.append("Target fresh roles (<200 applicants) with 0–4 YOE fit and quantified Meesho metrics.")

    avoids = []
    if avoid_sources:
        avoids.append(f"Deprioritize noisy/low-response channels: {', '.join(avoid_sources[:3])}.")
    avoids.extend([
        "Reject US/UK/Canada-only remote postings and 5+ YOE Senior/Lead/Staff titles.",
        "Avoid generic ungrounded claims or missing placeholders in pitches.",
    ])

    summary = (
        f"Current overall response rate is {response_rate:.1f}%. "
        f"Focus on {', '.join(winning_sources[:2]) if winning_sources else 'direct ATS & fresh referral roles'} "
        f"and highlight {', '.join(top_stacks[:4]) if top_stacks else 'Go, Java, Kafka, Redis'} impact."
    )
    return wins, avoids, summary


def analyze_funnel(
    db_path: Path | str | None = None,
    *,
    use_llm: bool = True,
    client: Any = None,
) -> CandidateLearningProfile:
    """Compute candidate funnel analytics & strategy profile from `applypilot.db`."""
    conn = get_lifecycle_connection(db_path or DB_PATH)
    try:
        has_jobs = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone()
        if not has_jobs:
            return CandidateLearningProfile(
                updated_at=utc_now_iso(),
                strategy_takeaways="No jobs table found yet.",
            )

        jobs = conn.execute(
            """
            SELECT rowid, url, application_url, title, site, strategy, apply_status,
                   applied_at, fit_score, required_skills, matched_profile, description, full_description
            FROM jobs
            """
        ).fetchall()

        has_resp = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_responses'"
        ).fetchone()
        responses = (
            conn.execute(
                """
                SELECT company, role_title, received_date, sentiment, status, category, is_completed
                FROM application_responses
                """
            ).fetchall()
            if has_resp
            else []
        )
    finally:
        conn.close()

    total_jobs = len(jobs)
    total_applied = 0
    applied_by_company: dict[str, datetime] = {}
    source_buckets: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "applied": 0, "responses": 0, "positive": 0, "rejections": 0}
    )
    skill_counter: Counter[str] = Counter()
    profile_counter: Counter[str] = Counter()

    for row in jobs:
        src = _canonical_source(row["strategy"], row["application_url"] or row["url"], row["site"])
        source_buckets[src]["total"] += 1

        is_applied = bool(
            (row["apply_status"] or "").lower() == "applied"
            or (row["applied_at"] and str(row["applied_at"]).strip())
        )
        if is_applied:
            total_applied += 1
            source_buckets[src]["applied"] += 1
            dt = _parse_iso_date(row["applied_at"])
            comp = (row["site"] or "").strip().lower()
            if dt and comp:
                applied_by_company[comp] = dt

        prof = (row["matched_profile"] or "").strip() or classify_profile(
            row["title"], row["full_description"] or row["description"] or ""
        )
        profile_counter[prof] += 1

        raw_skills = row["required_skills"]
        if raw_skills:
            try:
                parsed = json.loads(raw_skills)
                if isinstance(parsed, list):
                    for sk in parsed:
                        if sk:
                            skill_counter[str(sk).strip()] += 1
            except Exception:
                pass

    total_responses = len(responses)
    interviews = 0
    active_oas = 0
    rejections = 0
    turnaround_days: list[float] = []

    for r in responses:
        cat = (r["category"] or "").lower()
        sent = (r["sentiment"] or "").lower()
        stat = (r["status"] or "").lower()
        if any(k in cat or k in stat for k in ("interview", "shortlist", "next", "offer")) or sent == "positive":
            interviews += 1
        if "assessment" in cat or "oa" in cat or "coding" in stat:
            if not r["is_completed"]:
                active_oas += 1
        if "reject" in cat or "reject" in stat or sent == "negative":
            rejections += 1

        comp_key = (r["company"] or "").strip().lower()
        recv_dt = _parse_iso_date(r["received_date"])
        if comp_key in applied_by_company and recv_dt:
            delta = (recv_dt - applied_by_company[comp_key]).total_seconds() / 86400.0
            if 0 <= delta <= 60:
                turnaround_days.append(delta)

        matched_src = None
        for row in jobs:
            site_l = (row["site"] or "").strip().lower()
            if comp_key and site_l and (comp_key in site_l or site_l in comp_key):
                matched_src = _canonical_source(row["strategy"], row["application_url"] or row["url"], row["site"])
                break
        if matched_src:
            source_buckets[matched_src]["responses"] += 1
            if sent == "positive" or "interview" in cat:
                source_buckets[matched_src]["positive"] += 1
            if sent == "negative" or "reject" in cat:
                source_buckets[matched_src]["rejections"] += 1

    source_stats: list[SourceStat] = []
    for src, vals in sorted(source_buckets.items(), key=lambda kv: (-kv[1]["applied"], -kv[1]["total"])):
        rate = round((vals["responses"] / vals["applied"]) * 100.0, 1) if vals["applied"] > 0 else 0.0
        source_stats.append(
            SourceStat(
                source=src,
                total_jobs=vals["total"],
                applied=vals["applied"],
                responses=vals["responses"],
                positive=vals["positive"],
                rejections=vals["rejections"],
                response_rate_pct=rate,
            )
        )

    winning_sources = [
        s.source for s in source_stats if s.positive > 0 or (s.applied >= 2 and s.response_rate_pct >= 25.0)
    ]
    if not winning_sources:
        winning_sources = [s.source for s in source_stats if s.applied > 0][:3]
    avoid_sources = [
        s.source for s in source_stats if s.applied >= 3 and s.positive == 0 and s.rejections >= 2
    ]

    top_stacks = [name for name, _ in skill_counter.most_common(10)]
    if not top_stacks:
        top_stacks = ["Java", "Go", "Kafka", "Redis", "Spring Boot", "MySQL", "Distributed Systems"]

    response_rate_pct = (
        round((total_responses / total_applied) * 100.0, 1) if total_applied > 0 else 0.0
    )
    avg_turnaround = round(sum(turnaround_days) / len(turnaround_days), 1) if turnaround_days else None

    wins, avoids, takeaways = _default_strategy_takeaways(
        source_stats, top_stacks, winning_sources, avoid_sources, response_rate_pct
    )

    if use_llm:
        genai_client = client or get_genai_client()
        if genai_client is not None:
            try:
                prompt = (
                    "You are Agent 1 (Career Funnel Analyst) for a 2-YOE Backend Engineer (Java/Go/Kafka/Redis at Meesho).\n"
                    "Summarize concise actionable job-search learnings from these real funnel metrics.\n"
                    "Return 3 concise winning_patterns, 3 concise avoid_patterns, and a 2-sentence strategy_takeaways.\n"
                    "Stick strictly to numbers provided—never invent facts.\n\n"
                    + json.dumps(
                        {
                            "total_jobs_in_db": total_jobs,
                            "total_applied": total_applied,
                            "total_responses": total_responses,
                            "interviews_and_positive": interviews,
                            "active_oas": active_oas,
                            "rejections": rejections,
                            "response_rate_pct": response_rate_pct,
                            "avg_turnaround_days": avg_turnaround,
                            "top_stacks": top_stacks,
                            "winning_sources": winning_sources,
                            "avoid_sources": avoid_sources,
                            "source_breakdown": [s.model_dump() for s in source_stats[:10]],
                        },
                        indent=2,
                    )
                )
                llm_out = call_gemini_structured(
                    genai_client,
                    prompt,
                    _StrategyTakeawaysPayload,
                    temperature=0.2,
                )
                if llm_out.winning_patterns:
                    wins = llm_out.winning_patterns[:5]
                if llm_out.avoid_patterns:
                    avoids = llm_out.avoid_patterns[:5]
                if llm_out.strategy_takeaways.strip():
                    takeaways = llm_out.strategy_takeaways.strip()
            except Exception as exc:
                log.warning("Analytics LLM summary skipped, using deterministic takeaways: %s", exc)

    return CandidateLearningProfile(
        updated_at=utc_now_iso(),
        total_jobs_in_db=total_jobs,
        total_applied=total_applied,
        total_responses=total_responses,
        interviews_and_positive=interviews,
        active_oas=active_oas,
        rejections=rejections,
        response_rate_pct=response_rate_pct,
        avg_turnaround_days=avg_turnaround,
        top_stacks=top_stacks,
        winning_sources=winning_sources,
        avoid_sources=avoid_sources,
        winning_patterns=wins,
        avoid_patterns=avoids,
        source_breakdown=source_stats[:12],
        profile_counts=dict(profile_counter),
        strategy_takeaways=takeaways,
    )


def run_analytics_agent(
    *,
    output_path: Path = STRATEGY_PROFILE_FILE,
    db_path: Path | str | None = None,
    use_llm: bool = True,
) -> CandidateLearningProfile:
    ensure_multi_agent_dirs()
    profile = analyze_funnel(db_path=db_path, use_llm=use_llm)
    atomic_write_json(output_path, profile)
    conn = get_lifecycle_connection(db_path or DB_PATH)
    try:
        save_learning_snapshot(
            conn,
            datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            profile.model_dump(),
        )
    finally:
        conn.close()
    return profile


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent 1: Funnel Analytics & Strategy Learner")
    parser.add_argument("--output", default=str(STRATEGY_PROFILE_FILE))
    parser.add_argument("--no-llm", action="store_true")
    args = parser.parse_args(argv)

    profile = run_analytics_agent(output_path=Path(args.output), use_llm=not args.no_llm)
    print(
        f"[Agent 1 Analytics] Saved strategy profile -> {args.output} "
        f"(applied={profile.total_applied}, responses={profile.total_responses}, rate={profile.response_rate_pct}%)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
