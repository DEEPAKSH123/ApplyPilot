"""Agent 3: Application Pack Crafter (Draft + Critic-Driven Refine Loop).

Mirrors `D:\\Youtube agents\\agent_scriptwriter.py`:
- Reads Agent 1 strategy profile (`candidate_strategy_profile.json`)
- Reads Agent 2 shortlisted jobs (`scouted_candidates.json`)
- Drafts grounded application packs (pitch, screening answers, subject, email, LinkedIn DM)
- Runs Agent 4 Critic (`agent_critic.py`) after every draft
- Loops up to MAX_RETRIES rewrites using Critic feedback, or swaps to next candidate on SWAP_JOB
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from applypilot.config import APP_DIR, DB_PATH, RESUME_PATH, load_profile
from applypilot.multi_agent.agent_critic import MAX_RETRIES, MIN_SCORE, evaluate_pack_with_critic
from applypilot.multi_agent.contracts import (
    APPLICATION_PACKS_FILE,
    DRAFT_PACKS_FILE,
    SCOUTED_CANDIDATES_FILE,
    STRATEGY_PROFILE_FILE,
    ApplicationPackDraft,
    FinalApplicationPack,
    PackCriticEvaluation,
    ScoutedJob,
    ScreeningQA,
    atomic_write_json,
    call_gemini_structured,
    count_words,
    ensure_multi_agent_dirs,
    get_genai_client,
    load_json_safe,
)
from applypilot.multi_agent.lifecycle_db import get_lifecycle_connection, upsert_job_lifecycle

log = logging.getLogger(__name__)


class _DraftLLMContent(BaseModel):
    pitch_summary: str
    screening_answers: list[ScreeningQA] = Field(default_factory=list)
    draft_subject: str
    draft_email_body: str
    linkedin_dm_draft: str
    keyword_alignment: list[str] = Field(default_factory=list)
    factual_claims_used: list[str] = Field(default_factory=list)


def _safe_candidate_facts(profile: dict[str, Any]) -> dict[str, Any]:
    """Extract only safe non-secret facts for LLM prompts (never includes password!)."""
    personal = profile.get("personal", {})
    exp = profile.get("experience", {})
    return {
        "name": personal.get("full_name", "Deepak S H"),
        "city": personal.get("city", "Bengaluru"),
        "country": personal.get("country", "India"),
        "email": personal.get("email", "deepakshkarkala@gmail.com"),
        "linkedin_url": personal.get("linkedin_url", ""),
        "github_url": personal.get("github_url", ""),
        "experience": {
            "total": exp.get("years_of_experience_breakdown", "~2 years backend experience"),
            "current_title": exp.get("current_title", "SDE-I Backend"),
            "current_company": exp.get("current_company", "Meesho"),
            "education": exp.get("education_level", "B.E. CSE, RVCE"),
        },
        "skills_boundary": profile.get("skills_boundary", {}),
        "resume_facts": profile.get("resume_facts", {}),
        "availability": profile.get("availability", {}),
    }


def _resolve_resume_pdf(job: ScoutedJob) -> str:
    if job.tailored_resume_path and Path(job.tailored_resume_path).is_file():
        return job.tailored_resume_path
    default_pdf = APP_DIR / "Deepak_S_H_Resume.pdf"
    if default_pdf.is_file():
        return str(default_pdf)
    fallback_pdf = APP_DIR / "resume.pdf"
    if fallback_pdf.is_file():
        return str(fallback_pdf)
    return ""


def _deterministic_draft(
    job: ScoutedJob,
    candidate_facts: dict[str, Any],
    resume_path: str,
    attempt: int,
) -> ApplicationPackDraft:
    skills = job.matched_skills[:5] or ["Java", "Go", "Kafka", "Redis"]
    skill_line = ", ".join(skills)
    company = job.company
    title = job.title
    metric_line = (
        "re-architected financial reconciliation in Go (50-60h down to 2-3h, ~95%) "
        "and scaled Pay Later lending APIs handling 150K+ orders/day with 40% fewer DB lookups"
        if job.matched_profile == "go_backend"
        else "built Pay Later lending services (Java, Spring Boot, Kafka, Redis) supporting 150K+ orders/day "
        "at a 300ms SLA while cutting DB lookups by 40%, plus Go reconciliation cutting runtime by ~95%"
    )
    pitch = (
        f"I am Deepak S H, a Backend SDE-I at Meesho (~2 years total: 1.3 yrs full-time + 6 months intern) "
        f"applying for {title} at {company}. I work daily with {skill_line}. "
        f"At Meesho, I {metric_line}. I am based in Bengaluru, hold a B.E. CSE from RVCE (CGPA 8.92), "
        f"and am excited to bring production reliability and high-throughput backend ownership to {company}."
    )
    subject = f"Backend Engineer ({skills[0]}) — {title} | Deepak S H (Meesho)"[:92]
    email_body = (
        f"Hi {company} Hiring Team,\n\n"
        f"I am applying for the {title} role ({job.location}). I currently work as an SDE-I Backend Engineer at Meesho "
        f"(~2 years total including internship) building distributed lending and reconciliation systems using {skill_line}.\n\n"
        f"Key relevant impact at Meesho:\n"
        f"- Re-architected reconciliation in Go goroutines, cutting runtime from 50-60 hours to 2-3 hours (~95%).\n"
        f"- Built Java/Spring Boot/Kafka/Redis lending services supporting 150K+ orders/day with 40% fewer DB lookups at a 300ms SLA.\n"
        f"- Added rate limiting, circuit breakers, and idempotent Kafka consumers for production reliability.\n\n"
        f"I have attached my resume and would welcome a brief conversation about how I can contribute at {company}.\n\n"
        f"Best regards,\nDeepak S H\n{candidate_facts.get('email', 'deepakshkarkala@gmail.com')}"
    )
    dm = (
        f"Hi! I'm Deepak (SDE-I Backend at Meesho, ~2 yrs exp in {skill_line}). "
        f"Applied to {title} at {company} — recently cut Go reconciliation time ~95% & scaled 150K+ orders/day services. "
        f"Would love a quick referral or chat if you're open!"
    )[:300]
    qa = [
        ScreeningQA(
            question=f"Why {company} and why this {title} role?",
            answer=f"The {title} focus on {skill_line} aligns closely with my production backend work at Meesho scaling 150K+ orders/day lending APIs and concurrent Go pipelines.",
        ),
        ScreeningQA(
            question="Years of backend experience and availability?",
            answer="1.3 years full-time SDE-I at Meesho plus 6 months SDE internship (~2 years total). Based in Bengaluru, notice period Immediate / 30 Days.",
        ),
    ]
    return ApplicationPackDraft(
        rowid=job.rowid,
        company=company,
        title=title,
        location=job.location,
        matched_profile=job.matched_profile,
        bucket=job.bucket,
        target_url=job.application_url,
        is_referral_community=job.is_referral_community,
        resume_path=resume_path,
        cover_letter_path=job.cover_letter_path,
        why_chosen=job.why_chosen,
        pitch_summary=pitch,
        screening_answers=qa,
        draft_subject=subject,
        draft_email_body=email_body,
        linkedin_dm_draft=dm,
        keyword_alignment=skills,
        factual_claims_used=[
            "Meesho SDE-I Backend (1.3 yrs full-time + 6 mo intern)",
            "50-60 hours to 2-3 hours (~95%) reconciliation speedup",
            "150K+ orders per day lending services",
            "40% fewer database lookups at 300ms SLA",
            "RVCE B.E. CSE CGPA 8.92",
        ],
        word_count=count_words(email_body),
        revision_attempt=attempt,
    )


def _draft_pack(
    job: ScoutedJob,
    candidate_facts: dict[str, Any],
    strategy_profile: dict[str, Any],
    resume_path: str,
    *,
    attempt: int = 1,
    previous_draft: ApplicationPackDraft | None = None,
    critic_feedback: PackCriticEvaluation | None = None,
    use_llm: bool = True,
    client: Any = None,
) -> ApplicationPackDraft:
    if use_llm:
        genai_client = client or get_genai_client()
        if genai_client is not None:
            revision_block = ""
            if previous_draft and critic_feedback:
                revision_block = (
                    "\nPREVIOUS DRAFT FAILED CRITIC REVIEW. FIX EVERY ISSUE BELOW:\n"
                    f"- Previous score: {critic_feedback.total_score}/10 ({critic_feedback.decision})\n"
                    f"- Weaknesses: {json.dumps(critic_feedback.weaknesses)}\n"
                    f"- Hallucination flags: {json.dumps(critic_feedback.hallucination_flags)}\n"
                    f"- Fix instructions: {critic_feedback.fix_instructions}\n"
                    f"- Previous draft: {previous_draft.model_dump_json(indent=2)}\n"
                )
            prompt = (
                "You are Agent 3 (Application Pack Crafter) writing truthful, concise, high-converting backend application materials.\n"
                "STRICT GROUNDING RULE: Use ONLY facts, companies, skills, and metrics from Verified Candidate Facts. "
                "Do NOT invent frameworks, companies, years of experience, or percentages. Do NOT leave placeholders like [COMPANY].\n"
                "Constraints:\n"
                "- pitch_summary: 50–120 words, first person, sharp & specific to company/role.\n"
                "- draft_subject: <= 85 chars, concrete role + stack + Meesho.\n"
                "- draft_email_body: 80–170 words, 2–3 quantified Meesho bullets, clear CTA, signed Deepak S H.\n"
                "- linkedin_dm_draft: 120–290 chars (fits LinkedIn connection note / crisp DM).\n"
                "- screening_answers: 2 concise Q&As (Why this role? + Experience/availability).\n\n"
                f"Agent 1 Funnel Strategy:\n{json.dumps(strategy_profile, indent=2)}\n\n"
                f"Verified Candidate Facts:\n{json.dumps(candidate_facts, indent=2)}\n\n"
                f"Target Job:\n{job.model_dump_json(indent=2)}\n"
                f"{revision_block}"
            )
            try:
                out = call_gemini_structured(genai_client, prompt, _DraftLLMContent, temperature=0.3)
                return ApplicationPackDraft(
                    rowid=job.rowid,
                    company=job.company,
                    title=job.title,
                    location=job.location,
                    matched_profile=job.matched_profile,
                    bucket=job.bucket,
                    target_url=job.application_url,
                    is_referral_community=job.is_referral_community,
                    resume_path=resume_path,
                    cover_letter_path=job.cover_letter_path,
                    why_chosen=job.why_chosen,
                    pitch_summary=out.pitch_summary.strip(),
                    screening_answers=out.screening_answers,
                    draft_subject=out.draft_subject.strip(),
                    draft_email_body=out.draft_email_body.strip(),
                    linkedin_dm_draft=out.linkedin_dm_draft.strip(),
                    keyword_alignment=out.keyword_alignment or job.matched_skills[:5],
                    factual_claims_used=out.factual_claims_used,
                    word_count=count_words(out.draft_email_body),
                    revision_attempt=attempt,
                )
            except Exception as exc:
                log.warning("Crafter LLM failed for rowid=%d, using grounded template fallback: %s", job.rowid, exc)

    return _deterministic_draft(job, candidate_facts, resume_path, attempt)


def run_crafter_agent(
    *,
    scouted_path: Path = SCOUTED_CANDIDATES_FILE,
    strategy_path: Path = STRATEGY_PROFILE_FILE,
    draft_output_path: Path = DRAFT_PACKS_FILE,
    final_output_path: Path = APPLICATION_PACKS_FILE,
    db_path: Path | str | None = None,
    limit: int = 5,
    min_score: float = MIN_SCORE,
    max_retries: int = MAX_RETRIES,
    tailor_pdf: bool = False,
    use_llm: bool = True,
) -> list[FinalApplicationPack]:
    """Draft, critique, and refine up to `limit` top application packs."""
    ensure_multi_agent_dirs()
    raw_scouted = load_json_safe(scouted_path, [])
    scouted_jobs = [ScoutedJob.model_validate(item) for item in raw_scouted]
    strategy_profile = load_json_safe(strategy_path, {})

    profile = load_profile()
    candidate_facts = _safe_candidate_facts(profile)
    verified_resume_text = RESUME_PATH.read_text(encoding="utf-8") if RESUME_PATH.is_file() else ""
    genai_client = get_genai_client() if use_llm else None

    draft_snapshots: list[ApplicationPackDraft] = []
    final_packs: list[FinalApplicationPack] = []

    for job in scouted_jobs:
        if len(final_packs) >= limit:
            break

        resume_path = _resolve_resume_pdf(job)
        if tailor_pdf and not job.has_tailored_resume:
            try:
                from applypilot.scoring.jit_tailor import tailor_single_job
                res = tailor_single_job(job.rowid)
                if res.get("status") == "ok" and res.get("tailored_resume_path"):
                    cand_pdf = APP_DIR / res["tailored_resume_path"]
                    if cand_pdf.is_file():
                        resume_path = str(cand_pdf)
            except Exception as exc:
                log.warning("Optional JIT PDF tailoring failed for rowid=%d: %s", job.rowid, exc)

        best_draft: ApplicationPackDraft | None = None
        best_eval: PackCriticEvaluation | None = None
        prev_draft: ApplicationPackDraft | None = None
        prev_eval: PackCriticEvaluation | None = None
        swapped = False
        attempts_used = 0

        for attempt in range(1, max_retries + 2):
            attempts_used = attempt
            draft = _draft_pack(
                job,
                candidate_facts,
                strategy_profile,
                resume_path,
                attempt=attempt,
                previous_draft=prev_draft,
                critic_feedback=prev_eval,
                use_llm=use_llm,
                client=genai_client,
            )
            if attempt == 1:
                draft_snapshots.append(draft)

            evaluation = evaluate_pack_with_critic(
                draft,
                job,
                candidate_facts,
                verified_resume_text,
                attempt=attempt,
                min_score=min_score,
                use_llm=use_llm,
                client=genai_client,
            )

            if best_eval is None or evaluation.total_score >= best_eval.total_score:
                best_draft = draft
                best_eval = evaluation

            if evaluation.passed:
                break
            if evaluation.decision == "SWAP_JOB":
                log.info("Critic ordered SWAP_JOB for rowid=%d (%s @ %s); moving to next candidate.", job.rowid, job.title, job.company)
                swapped = True
                break
            prev_draft = draft
            prev_eval = evaluation

        if swapped or best_draft is None or best_eval is None:
            continue

        status = "passed" if best_eval.passed else "needs_review"
        final_packs.append(
            FinalApplicationPack(
                rowid=job.rowid,
                draft=best_draft,
                critic=best_eval,
                scout_score=job.scout_score,
                fit_score=job.fit_score,
                num_applicants=job.num_applicants,
                history_attempts=attempts_used,
                status=status,
            )
        )

    atomic_write_json(draft_output_path, draft_snapshots)
    atomic_write_json(final_output_path, final_packs)

    conn = get_lifecycle_connection(db_path or DB_PATH)
    try:
        for pack in final_packs:
            summary_parts = [f"Score {pack.critic.total_score}/10 ({pack.critic.decision})"]
            if pack.critic.weaknesses:
                summary_parts.append("Issues: " + "; ".join(pack.critic.weaknesses[:3]))
            upsert_job_lifecycle(
                conn,
                pack.rowid,
                job_url=pack.draft.target_url,
                application_url=pack.draft.target_url,
                title=pack.draft.title,
                company=pack.draft.company,
                location=pack.draft.location,
                matched_profile=pack.draft.matched_profile,
                bucket=pack.draft.bucket,
                state="crafted" if pack.status == "passed" else "needs_review",
                is_referral_community=1 if pack.draft.is_referral_community else 0,
                scout_score=pack.scout_score,
                fit_score=pack.fit_score,
                num_applicants=pack.num_applicants,
                critic_score=pack.critic.total_score,
                critic_decision=pack.critic.decision,
                factual_accuracy_ok=1 if pack.critic.factual_accuracy_ok else 0,
                why_chosen=pack.draft.why_chosen,
                critic_summary=" | ".join(summary_parts),
                hallucination_flags_json=json.dumps(pack.critic.hallucination_flags),
                resume_path=pack.draft.resume_path or None,
                cover_letter_path=pack.draft.cover_letter_path or None,
                pitch_summary=pack.draft.pitch_summary,
                optimized_subject=pack.draft.draft_subject,
                optimized_email_body=pack.draft.draft_email_body,
                optimized_linkedin_dm=pack.draft.linkedin_dm_draft,
                attempts=pack.history_attempts,
            )
    finally:
        conn.close()

    return final_packs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent 3: Application Pack Crafter + Critic Gate")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--min-score", type=float, default=MIN_SCORE)
    parser.add_argument("--max-retries", type=int, default=MAX_RETRIES)
    parser.add_argument("--tailor-pdf", action="store_true")
    parser.add_argument("--no-llm", action="store_true")
    args = parser.parse_args(argv)

    packs = run_crafter_agent(
        limit=args.limit,
        min_score=args.min_score,
        max_retries=args.max_retries,
        tailor_pdf=args.tailor_pdf,
        use_llm=not args.no_llm,
    )
    passed = sum(1 for p in packs if p.status == "passed")
    print(f"[Agent 3+4 Crafter/Critic] Crafted {len(packs)} packs ({passed} PASS >= {args.min_score}) -> {APPLICATION_PACKS_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
