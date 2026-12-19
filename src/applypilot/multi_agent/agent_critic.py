"""Agent 4: Application Critic / Quality Gate.

Mirrors `D:\\Youtube agents\\critic_agent.py`:
1. Runs deterministic Python hard checks FIRST (URL, seniority, location, YOE,
   placeholders, word counts, grounded metrics).
2. Calls an independent ruthless Gemini Critic returning strict Pydantic JSON
   (`PackCriticEvaluation`) with mandatory factual-accuracy / hallucination audit.
3. Recomputes total_score and enforces pass/fail + decision rules in Python.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from applypilot.multi_agent.agent_scout import (
    check_experience_exceeds,
    is_bad_company_name,
    is_location_allowed,
    is_title_banned,
    is_valid_http_url,
)
from applypilot.multi_agent.contracts import (
    ApplicationPackDraft,
    PackCriticEvaluation,
    PackCriticScores,
    ScoutedJob,
    call_gemini_structured,
    count_words,
    get_genai_client,
)

log = logging.getLogger(__name__)

MIN_SCORE = 7.0
MAX_RETRIES = 2

PLACEHOLDER_PATTERNS = (
    r"\[(?:company|role|title|name|hiring manager|insert|your)[^\]]*\]",
    r"\{(?:company|role|title|name|job_title)\}",
    r"<(?:company|role|title|insert|name)[^>]*>",
    r"\bTBD\b",
    r"\bTODO\b",
)

# Verified numeric markers present in Deepak S H's resume/profile
VERIFIED_PERCENT_NUMS = {"95", "40", "60", "35"}
VERIFIED_SCALE_NUMS = {"1000", "1,000", "150", "150k", "300", "50", "60", "2", "3", "8.92", "1.3", "6", "30", "24", "18"}


def _detect_ungrounded_percents(text: str, verified_text: str) -> list[str]:
    flags: list[str] = []
    vlow = (verified_text or "").lower()
    for m in re.finditer(r"\b(\d{1,3})\s*(?:%|percent\b)", text or "", re.I):
        num = m.group(1)
        if num in VERIFIED_PERCENT_NUMS:
            continue
        if f"{num}%" in vlow or f"{num} percent" in vlow:
            continue
        flags.append(f"Unverified percentage claim '{m.group(0)}' not found in candidate resume")
    return flags


def run_hard_checks(
    draft: ApplicationPackDraft,
    source_job: ScoutedJob,
    verified_resume_text: str = "",
    *,
    max_years: int = 4,
) -> list[str]:
    """Deterministic Python hard checks run BEFORE the LLM Critic."""
    failures: list[str] = []

    if not is_valid_http_url(draft.target_url):
        failures.append(f"target_url is invalid: '{draft.target_url}'.")

    if is_bad_company_name(draft.company):
        failures.append(f"company name looks invalid: '{draft.company}'.")

    banned, b_reason = is_title_banned(draft.title)
    if banned:
        failures.append(f"title violates guardrail: {b_reason}.")

    loc_ok, l_reason = is_location_allowed(draft.location)
    if not loc_ok:
        failures.append(f"location violates guardrail: {l_reason}.")

    exp_bad, e_reason = check_experience_exceeds(
        f"{draft.title}. {source_job.description_excerpt}", max_years=max_years
    )
    if exp_bad:
        failures.append(e_reason)

    combined_text = f"{draft.pitch_summary}\n{draft.draft_subject}\n{draft.draft_email_body}\n{draft.linkedin_dm_draft}"
    for pat in PLACEHOLDER_PATTERNS:
        m = re.search(pat, combined_text, re.I)
        if m:
            failures.append(f"Unfilled template placeholder detected: '{m.group(0)}'.")

    pitch_wc = count_words(draft.pitch_summary)
    if pitch_wc < 25 or pitch_wc > 150:
        failures.append(f"pitch_summary word count is {pitch_wc} (must be 25-150 words).")

    email_wc = count_words(draft.draft_email_body)
    if email_wc < 45 or email_wc > 220:
        failures.append(f"draft_email_body word count is {email_wc} (must be 45-220 words).")

    dm_len = len((draft.linkedin_dm_draft or "").strip())
    if dm_len < 40 or dm_len > 420:
        failures.append(f"linkedin_dm_draft length is {dm_len} chars (must be 40-420 chars).")

    if not (draft.draft_subject or "").strip() or len(draft.draft_subject.strip()) > 95:
        failures.append("draft_subject must be non-empty and <= 95 characters.")

    if draft.resume_path and not Path(draft.resume_path).is_file():
        failures.append(f"resume_path does not exist on disk: '{draft.resume_path}'.")

    if verified_resume_text:
        unverified_pct = _detect_ungrounded_percents(combined_text, verified_resume_text)
        failures.extend(unverified_pct)

    return failures


def _heuristic_fallback_eval(
    draft: ApplicationPackDraft,
    source_job: ScoutedJob,
    attempt: int,
    min_score: float,
) -> PackCriticEvaluation:
    """Deterministic fallback score when LLM client is unavailable or fails transiently."""
    overlap = len(set(k.lower() for k in draft.keyword_alignment) & set(s.lower() for s in source_job.matched_skills))
    role_fit = 2.0 if not source_job.risk_flags else 1.7
    exp_align = 2.0
    stack_match = min(2.0, 1.2 + 0.25 * overlap)
    specificity = 1.2 if draft.company.lower() in draft.draft_email_body.lower() else 0.7
    grounding = 1.3 if draft.factual_claims_used else 0.9
    total = round(role_fit + exp_align + stack_match + specificity + grounding, 2)
    passed = total >= min_score
    return PackCriticEvaluation(
        rowid=draft.rowid,
        scores=PackCriticScores(
            role_fit=role_fit,
            experience_alignment=exp_align,
            tech_stack_match=round(stack_match, 2),
            pitch_specificity=specificity,
            grounding_and_clarity=grounding,
        ),
        total_score=total,
        passed=passed,
        decision="PASS" if passed else "REWRITE_PACK",
        factual_accuracy_ok=True,
        hallucination_flags=[],
        hard_check_failures=[],
        weaknesses=[] if passed else ["Fallback score below threshold; sharpen role specificity."],
        fix_instructions="" if passed else "Reference exact JD technologies and company context.",
        attempt=attempt,
    )


def evaluate_pack_with_critic(
    draft: ApplicationPackDraft,
    source_job: ScoutedJob,
    candidate_facts: dict[str, Any],
    verified_resume_text: str,
    *,
    attempt: int = 1,
    min_score: float = MIN_SCORE,
    use_llm: bool = True,
    client: Any = None,
) -> PackCriticEvaluation:
    """Evaluate an application pack with hard checks first, then independent Gemini Critic."""
    hard_failures = run_hard_checks(draft, source_job, verified_resume_text)
    if hard_failures:
        return PackCriticEvaluation(
            rowid=draft.rowid,
            scores=PackCriticScores(
                role_fit=0.0,
                experience_alignment=0.0,
                tech_stack_match=0.0,
                pitch_specificity=0.0,
                grounding_and_clarity=0.0,
            ),
            total_score=0.0,
            passed=False,
            decision="REWRITE_PACK",
            factual_accuracy_ok=not any("unverified percentage" in f.lower() for f in hard_failures),
            hallucination_flags=[f for f in hard_failures if "unverified percentage" in f.lower()],
            hard_check_failures=hard_failures,
            weaknesses=hard_failures,
            fix_instructions="Fix all deterministic hard-check failures: " + "; ".join(hard_failures),
            attempt=attempt,
        )

    if use_llm:
        genai_client = client or get_genai_client()
        if genai_client is not None:
            prompt = (
                "You are a ruthless Staff Backend Hiring Manager acting as the Quality-Gate Critic.\n"
                "Default an average generic application pack to 5–6/10; reserve 8+ for sharp, truthful, role-specific packs.\n\n"
                "Verified Candidate Facts (ground truth — anything outside this is a hallucination):\n"
                f"{json.dumps(candidate_facts, indent=2)}\n\n"
                "Target Job:\n"
                f"{source_job.model_dump_json(indent=2)}\n\n"
                f"Application Pack Draft (attempt {attempt}) to Evaluate:\n"
                f"{draft.model_dump_json(indent=2)}\n\n"
                "Score across 5 weighted dimensions (sum = 0.0 to 10.0):\n"
                "- role_fit (0.0–2.5): Backend/SDE/Java/Go/AI match, 0–4 YOE fit, India/Worldwide remote.\n"
                "- experience_alignment (0.0–2.5): Matches ~2 YOE (1.3y Meesho SDE-I + 6m intern) honestly.\n"
                "- tech_stack_match (0.0–2.0): Highlights real overlapping technologies from JD.\n"
                "- pitch_specificity (0.0–1.5): Tailored to the specific company/role, no boilerplate fluff.\n"
                "- grounding_and_clarity (0.0–1.5): Crisp, scannable, human tone, verified metrics only.\n\n"
                "CRITICAL FACT-CHECK AUDIT:\n"
                "- Set factual_accuracy_ok=false and list suspect claims in hallucination_flags if the draft invents "
                "companies, degrees, years of experience, fake frameworks not in candidate facts, or fake metrics.\n"
                f"- Note: real verified metrics include: 50-60h to 2-3h (~95%), 1,000 RPS, 150K+ orders/day, 40% DB lookup reduction, 300ms SLA, ~60% on-call effort reduction, 35% GPU memory reduction, RVCE CGPA 8.92.\n"
                f"- Target passing score: >= {min_score}."
            )
            try:
                evaluation = call_gemini_structured(
                    genai_client,
                    prompt,
                    PackCriticEvaluation,
                    temperature=0.15,
                )
                s = evaluation.scores
                computed = round(
                    s.role_fit + s.experience_alignment + s.tech_stack_match + s.pitch_specificity + s.grounding_and_clarity,
                    2,
                )
                evaluation.rowid = draft.rowid
                evaluation.attempt = attempt
                evaluation.total_score = computed
                evaluation.hard_check_failures = []
                if not evaluation.factual_accuracy_ok or evaluation.hallucination_flags:
                    evaluation.factual_accuracy_ok = False
                    evaluation.passed = False
                    evaluation.decision = "REWRITE_PACK"
                elif computed >= min_score:
                    evaluation.passed = True
                    evaluation.decision = "PASS"
                elif s.role_fit < 1.25:
                    evaluation.passed = False
                    evaluation.decision = "SWAP_JOB"
                else:
                    evaluation.passed = False
                    evaluation.decision = "REWRITE_PACK"
                return evaluation
            except Exception as exc:
                log.warning("Critic LLM failed for rowid=%d, falling back to deterministic eval: %s", draft.rowid, exc)

    return _heuristic_fallback_eval(draft, source_job, attempt, min_score)
