"""Per-Interview 8-Section Prep Pack Generator grounded in Candidate Master Profile.

Generates a dedicated Markdown study pack (`data/interview_packs/<Company>_<Role>_<YYYYMMDD>.md`)
covering:
1. Company Background & Leadership
2. Products & Business Model
3. Industry Primer (Lesson by Lesson)
4. Competitor Analysis
5. Role-to-Experience Mapping & Honest Gaps
6. Likely Interview Questions
7. Real-World Business Scenarios
8. Smart Questions to Ask the Interviewer

Also persists a summary row in `company_research_notes` for the 8-tab tracker.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from applypilot.candidate_profile import (
    build_candidate_grounding_prompt,
    get_limitations_denylist,
)
from applypilot.config import APP_DIR, load_env
from applypilot.multi_agent.auto_pipeline import _norm_key, _utc_now_iso, get_db_conn
from applypilot.multi_agent.contracts import call_gemini_structured, get_genai_client

log = logging.getLogger(__name__)

INTERVIEW_PACKS_DIR = APP_DIR / "interview_packs"


class _IndustryLesson(BaseModel):
    lesson_title: str
    explanation: str
    why_it_matters_for_role: str


class _InterviewPackSchema(BaseModel):
    company_background_and_leadership: str
    products_and_business_model: str
    domain_label: str = ""
    industry_lessons: list[_IndustryLesson] = Field(default_factory=list)
    competitor_analysis: str
    role_to_meesho_mapping: list[str] = Field(default_factory=list)
    honest_gaps_to_prepare: list[str] = Field(default_factory=list)
    likely_interview_questions: list[str] = Field(default_factory=list)
    real_world_business_scenarios: list[str] = Field(default_factory=list)
    questions_to_ask_interviewer: list[str] = Field(default_factory=list)
    compensation_and_process_notes: str = ""


def _safe_slug(val: str, fallback: str = "item", max_len: int = 36) -> str:
    return re.sub(r"[^\w\-]+", "_", (val or "").strip()).strip("_")[:max_len] or fallback


def _render_markdown(company: str, role_title: str, industry: str, data: _InterviewPackSchema, generated_at: str) -> str:
    lines = [
        f"# Interview Prep Pack: {company} — {role_title}",
        f"*Generated: {generated_at} | Domain: {data.domain_label or industry or 'Verify live company info'}*",
        "",
        "> **Truthfulness rule:** Only cite verified Meesho metrics (150K+ orders/day, 50-60h → 2-3h ~95% recon speedup, ~1,000 RPS homepage APIs, 40% DB lookup cut at 300 ms SLA, up to 60% on-call effort cut). Verify leadership names, funding, and pricing live before the interview.",
        "",
        "## 1. Company Background & Leadership",
        data.company_background_and_leadership.strip(),
        "",
        "## 2. Products & Business Model",
        data.products_and_business_model.strip(),
        "",
        "## 3. Industry Primer (Lesson by Lesson)",
    ]
    for idx, lesson in enumerate(data.industry_lessons, 1):
        lines.extend([
            f"### Lesson {idx}: {lesson.lesson_title}",
            lesson.explanation.strip(),
            f"- **Why it matters for {role_title}:** {lesson.why_it_matters_for_role.strip()}",
            "",
        ])
    if not data.industry_lessons:
        lines.append("- Review core customer flow, revenue trigger, key regulatory constraints, and peak failure modes for this industry.\n")

    lines.extend([
        "## 4. Competitor Analysis",
        data.competitor_analysis.strip(),
        "",
        "## 5. Role-to-Experience Mapping & Honest Gaps",
        "### Strong Verified Matches (Meesho / Projects)",
    ])
    for m in data.role_to_meesho_mapping:
        lines.append(f"- {m}")
    lines.extend(["", "### Honest Gaps to Prepare (Do NOT Bluff)"])
    for g in data.honest_gaps_to_prepare:
        lines.append(f"- {g}")

    lines.extend(["", "## 6. Potential Interview Questions"])
    for q in data.likely_interview_questions:
        lines.append(f"- {q}")

    lines.extend(["", "## 7. Real-World Business Scenarios"])
    for idx, sc in enumerate(data.real_world_business_scenarios, 1):
        lines.append(f"{idx}. {sc}")

    lines.extend(["", "## 8. Smart Questions to Ask the Interviewer"])
    for q in data.questions_to_ask_interviewer:
        lines.append(f"- {q}")

    if data.compensation_and_process_notes.strip():
        lines.extend(["", "## Compensation & Hiring Process Notes", data.compensation_and_process_notes.strip()])

    lines.append("")
    return "\n".join(lines)


def _fallback_pack(company: str, role_title: str, industry: str, jd_text: str) -> _InterviewPackSchema:
    limits = [tok for tok in get_limitations_denylist() if re.search(rf"\b{re.escape(tok.lower())}\b", (jd_text or "").lower())]
    gaps = [f"JD mentions **{tok}** — not in Deepak's production stack; prepare an honest bridge answer." for tok in limits[:6]]
    if not gaps:
        gaps.append("Verify any JD-required cloud, datastore, or infra tools not listed on resume.tex before the call.")
    domain = industry or f"{company} core product domain"
    return _InterviewPackSchema(
        company_background_and_leadership=f"Research {company}'s founding story, recent funding/stage, founders, CTO/VP Engineering, and latest 2 product launches (verify live on website/LinkedIn before the call).",
        products_and_business_model=f"Map {company}'s flagship product, primary buyer (B2B/B2C), pricing model (subscription/transaction fee/usage), and core backend bottleneck.",
        domain_label=domain,
        industry_lessons=[
            _IndustryLesson(
                lesson_title="How Money Flows",
                explanation=f"Trace one end-to-end transaction in {domain}: user action -> service calls -> state transitions -> settlement/billing.",
                why_it_matters_for_role="Shows you understand business invariants (correctness, idempotency, SLA), not just API syntax.",
            ),
            _IndustryLesson(
                lesson_title="Peak Failure Modes & Compliance",
                explanation=f"Identify the top 3 outages that hurt customers most in {domain} (double charging, stale reads, partner timeouts, missed SLAs).",
                why_it_matters_for_role="Connects directly to your Meesho rate-limiting, circuit breaker, and reconciliation experience.",
            ),
        ],
        competitor_analysis=f"List top 3 direct competitors to {company}, how {company} differentiates (speed, pricing, reliability, DX), and one technical trade-off that follows.",
        role_to_meesho_mapping=[
            "Concurrency & throughput -> Go goroutines + adaptive RPS cutting financial reconciliation from 50-60h to 2-3h (~95%).",
            "High-volume lending/transaction APIs -> Java/Spring Boot/Redis/Kafka/MySQL Pay Later services supporting 150K+ orders/day.",
            "Latency & resilience -> 40% fewer DB lookups via Redis caching & query tuning at a 300 ms SLA + circuit breakers & rate limiting.",
            "Event-driven workflows -> Scheduler-driven Kafka workflows with idempotent consumers + GCP Cloud Storage/Cloud Functions/Kafka risk ingestion.",
        ],
        honest_gaps_to_prepare=gaps,
        likely_interview_questions=[
            "Walk through your Go reconciliation re-architecture: bottleneck, concurrency bound, partner rate limits, and failure recovery.",
            "How do you prevent duplicate processing across retried Kafka events?",
            "How did you validate the 40% DB lookup reduction while keeping the 300 ms SLA?",
            f"Why {company}, and how does your Meesho backend background apply to our product?",
        ],
        real_world_business_scenarios=[
            f"A key external partner API starts throttling at peak hours in {company}'s workflow — how do you protect SLAs without losing events?",
            f"Duplicate webhook/event delivery hits {company}'s core write path — how do you guarantee idempotent state and detect drift?",
            "On-call sees P99 latency double during a peak campaign — outline your first 15 minutes of triage using logs, metrics, and dashboards.",
        ],
        questions_to_ask_interviewer=[
            f"Which part of {company}'s backend carries the tightest correctness or latency risk right now?",
            "What makes an engineer in this role genuinely successful in their first 90 days?",
            "How are product/business priorities balanced against reliability and tech-debt work?",
        ],
        compensation_and_process_notes="Confirm interview rounds, hiring bar, equity/bonus split, and hybrid/remote expectations live. Target band per candidate_master.json (confirm before quoting).",
    )


def generate_interview_prep_pack(
    company: str,
    role_title: str = "Backend Software Engineer",
    *,
    industry: str = "",
    jd_text: str = "",
    job_rowid: int | None = None,
    use_llm: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Generate and persist an 8-section interview prep pack + update `company_research_notes`."""
    load_env()
    clean_company = (company or "").strip()
    clean_role = (role_title or "Backend Software Engineer").strip()
    if not clean_company:
        return {"status": "error", "message": "company is required"}

    # Pull JD from DB if job_rowid given
    if job_rowid and not jd_text:
        conn = get_db_conn(db_path)
        try:
            row = conn.execute(
                "SELECT title, site, full_description, description FROM jobs WHERE rowid = ?",
                (job_rowid,),
            ).fetchone()
            if row:
                clean_role = clean_role or (row["title"] or "")
                jd_text = (row["full_description"] or row["description"] or "").strip()
        finally:
            conn.close()

    grounding = build_candidate_grounding_prompt(include_concepts=True)
    data: _InterviewPackSchema | None = None
    source = "offline_framework"

    if use_llm:
        client = get_genai_client()
        if client is not None:
            prompt = (
                "Create a structured, honest 8-section interview preparation pack tailored to Deepak S H.\n"
                "CRITICAL TRUTHFULNESS RULES:\n"
                "- Do NOT invent leadership names or fake funding numbers — state clearly if something must be verified live.\n"
                "- Map ONLY verified Meesho achievements (never alter metrics, never claim LIMITATIONS technologies as used).\n"
                "- List genuine JD gaps under honest_gaps_to_prepare.\n"
                "- Teach unfamiliar industry mechanics from scratch in 3-4 crisp lesson-by-lesson entries.\n\n"
                f"CANDIDATE MASTER PROFILE:\n{grounding}\n\n"
                f"TARGET COMPANY: {clean_company}\n"
                f"TARGET ROLE: {clean_role}\n"
                f"INDUSTRY HINT: {industry or 'infer conservatively from company/JD'}\n"
                f"JOB DESCRIPTION EXCERPT:\n{(jd_text or 'N/A')[:4500]}"
            )
            try:
                data = call_gemini_structured(client, prompt, _InterviewPackSchema, temperature=0.25)
                source = "gemini_structured"
            except Exception as exc:
                log.warning("Interview prep LLM fallback for %s: %s", clean_company, exc)

    if data is None:
        data = _fallback_pack(clean_company, clean_role, industry, jd_text)

    now_iso = _utc_now_iso()
    date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    INTERVIEW_PACKS_DIR.mkdir(parents=True, exist_ok=True)
    fname = f"{_safe_slug(clean_company, 'Company')}_{_safe_slug(clean_role, 'Role')}_{date_tag}.md"
    pack_path = INTERVIEW_PACKS_DIR / fname
    md_text = _render_markdown(clean_company, clean_role, industry, data, now_iso)
    pack_path.write_text(md_text, encoding="utf-8")

    # Save/update company_research_notes in SQLite
    conn = get_db_conn(db_path)
    try:
        conn.execute(
            """
            INSERT INTO company_research_notes (
                company_key, company, role_title, domain, business_model,
                leadership, competitors, compensation_notes, hiring_process,
                pack_path, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(company_key) DO UPDATE SET
                role_title = excluded.role_title,
                domain = excluded.domain,
                business_model = excluded.business_model,
                leadership = excluded.leadership,
                competitors = excluded.competitors,
                compensation_notes = excluded.compensation_notes,
                pack_path = excluded.pack_path,
                updated_at = excluded.updated_at
            """,
            (
                _norm_key(clean_company) or clean_company.lower(),
                clean_company,
                clean_role,
                data.domain_label or industry,
                data.products_and_business_model[:1500],
                data.company_background_and_leadership[:1000],
                data.competitor_analysis[:1000],
                data.compensation_and_process_notes[:800],
                "",
                str(pack_path),
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "status": "ok",
        "source": source,
        "company": clean_company,
        "role_title": clean_role,
        "domain": data.domain_label or industry,
        "pack_path": str(pack_path),
        "filename": fname,
        "markdown": md_text,
        "updated_at": now_iso,
    }


def list_interview_packs(limit: int = 20) -> list[dict[str, Any]]:
    if not INTERVIEW_PACKS_DIR.is_dir():
        return []
    files = sorted(INTERVIEW_PACKS_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    return [
        {
            "filename": p.name,
            "pack_path": str(p),
            "label": p.stem.replace("_", " "),
            "updated_at": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(timespec="seconds"),
        }
        for p in files[:limit]
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate an 8-section interview prep pack")
    parser.add_argument("company")
    parser.add_argument("--role", default="Backend Software Engineer")
    parser.add_argument("--industry", default="")
    parser.add_argument("--rowid", type=int, default=None)
    parser.add_argument("--no-llm", action="store_true")
    args = parser.parse_args(argv)
    res = generate_interview_prep_pack(
        args.company,
        args.role,
        industry=args.industry,
        job_rowid=args.rowid,
        use_llm=not args.no_llm,
    )
    print(json.dumps({k: v for k, v in res.items() if k != "markdown"}, indent=2))
    return 0 if res.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
