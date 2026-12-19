"""Agent 5a: Outreach Critic (CRITIC ONLY — never rewrites).

Mirrors `D:\\Youtube agents\\agent_metadata_critic.py`:
Critiques each job pack's draft subject line, cold email body, and LinkedIn DM
against the JD and candidate strategy. Enforces exact char/word counts in Python.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from applypilot.multi_agent.contracts import (
    APPLICATION_PACKS_FILE,
    OUTREACH_FEEDBACK_FILE,
    STRATEGY_PROFILE_FILE,
    BodyReview,
    DmReview,
    FinalApplicationPack,
    OutreachFeedback,
    SubjectReview,
    atomic_write_json,
    call_gemini_structured,
    count_words,
    ensure_multi_agent_dirs,
    get_genai_client,
    load_json_safe,
)

log = logging.getLogger(__name__)

CRITIC_SYSTEM_INSTRUCTION = """You are a strict Recruiter Outreach Critic for a 2-YOE Backend Engineer.
Your ONLY job is to CRITICIZE the draft subject line, cold email body, and LinkedIn DM.
CRITICAL RULE: NEVER write replacement subject lines, email bodies, or DMs. Only diagnose issues and give concrete, actionable feedback."""


def _deterministic_feedback(pack: FinalApplicationPack) -> OutreachFeedback:
    d = pack.draft
    subj = d.draft_subject.strip()
    body = d.draft_email_body.strip()
    dm = d.linkedin_dm_draft.strip()

    s_issues: list[str] = []
    if len(subj) > 78:
        s_issues.append("Subject exceeds 78 chars (mobile inbox truncation risk).")
    if d.company.lower() not in subj.lower() and d.title.lower()[:12] not in subj.lower():
        s_issues.append("Subject should mention the target role or company.")
    s_score = max(4.0, 9.0 - 1.5 * len(s_issues))

    b_wc = count_words(body)
    b_issues: list[str] = []
    if b_wc > 170:
        b_issues.append("Email body is slightly long (>170 words); tighten for recruiter skimming.")
    if b_wc < 60:
        b_issues.append("Email body is thin (<60 words); add concrete Meesho impact metric.")
    if "meesho" not in body.lower():
        b_issues.append("Missing current Meesho backend context.")
    b_score = max(4.0, 9.0 - 1.5 * len(b_issues))

    dm_issues: list[str] = []
    if len(dm) > 300:
        dm_issues.append("LinkedIn DM exceeds 300-char connection-note limit.")
    if d.company.lower() not in dm.lower():
        dm_issues.append("DM should explicitly name the target company.")
    dm_score = max(4.0, 9.0 - 1.5 * len(dm_issues))

    overall = round((s_score + b_score + dm_score) / 3.0, 2)
    return OutreachFeedback(
        rowid=pack.rowid,
        overall_score=overall,
        subject_review=SubjectReview(
            score=round(s_score, 1),
            char_count=len(subj),
            issues=s_issues,
            feedback="Shorten if >78 chars and lead with role + core stack." if s_issues else "Subject is crisp and specific.",
        ),
        body_review=BodyReview(
            score=round(b_score, 1),
            word_count=b_wc,
            issues=b_issues,
            feedback="Keep email under 160 words with 2 crisp quantified bullets and clear CTA." if b_issues else "Email body is well-scoped and grounded.",
        ),
        dm_review=DmReview(
            score=round(dm_score, 1),
            char_count=len(dm),
            issues=dm_issues,
            feedback="Trim under 290 chars so it fits cleanly inside a LinkedIn connection note." if dm_issues else "DM fits LinkedIn note limits nicely.",
        ),
        alignment_check="Grounded against draft pack keywords and target company/role.",
    )


def critique_outreach_pack(
    pack: FinalApplicationPack,
    strategy_profile: dict[str, Any] | None = None,
    *,
    use_llm: bool = True,
    client: Any = None,
) -> OutreachFeedback:
    d = pack.draft
    subj = d.draft_subject.strip()
    body = d.draft_email_body.strip()
    dm = d.linkedin_dm_draft.strip()

    if use_llm:
        genai_client = client or get_genai_client()
        if genai_client is not None:
            prompt = (
                "Critique the following recruiter outreach draft. Do NOT write replacement copy.\n"
                "Check:\n"
                "1. subject_review: <= 78 chars mobile inbox friendliness, role/stack clarity, zero clickbait.\n"
                "2. body_review: 70–160 words, skimmable bullets, grounded Meesho proof, clear low-friction CTA.\n"
                "3. dm_review: <= 300 chars (LinkedIn connection-note safe), direct, polite, names role + company.\n"
                "4. alignment_check: confirms outreach matches the target job and real facts.\n\n"
                + json.dumps(
                    {
                        "rowid": pack.rowid,
                        "company": d.company,
                        "title": d.title,
                        "matched_keywords": d.keyword_alignment,
                        "draft_subject": subj,
                        "draft_subject_chars": len(subj),
                        "draft_email_body": body,
                        "draft_email_words": count_words(body),
                        "linkedin_dm_draft": dm,
                        "linkedin_dm_chars": len(dm),
                        "strategy_context": strategy_profile or {},
                    },
                    indent=2,
                )
            )
            try:
                fb = call_gemini_structured(
                    genai_client,
                    prompt,
                    OutreachFeedback,
                    system_instruction=CRITIC_SYSTEM_INSTRUCTION,
                    temperature=0.2,
                )
                fb.rowid = pack.rowid
                fb.subject_review.char_count = len(subj)
                fb.body_review.word_count = count_words(body)
                fb.dm_review.char_count = len(dm)
                fb.overall_score = round(
                    (fb.subject_review.score + fb.body_review.score + fb.dm_review.score) / 3.0, 2
                )
                return fb
            except Exception as exc:
                log.warning("Outreach Critic LLM failed for rowid=%d, using deterministic critique: %s", pack.rowid, exc)

    return _deterministic_feedback(pack)


def run_outreach_critic(
    *,
    packs_path: Path = APPLICATION_PACKS_FILE,
    strategy_path: Path = STRATEGY_PROFILE_FILE,
    output_path: Path = OUTREACH_FEEDBACK_FILE,
    use_llm: bool = True,
) -> list[OutreachFeedback]:
    ensure_multi_agent_dirs()
    raw_packs = load_json_safe(packs_path, [])
    packs = [FinalApplicationPack.model_validate(item) for item in raw_packs]
    strategy = load_json_safe(strategy_path, {})
    client = get_genai_client() if use_llm else None
    feedbacks = [
        critique_outreach_pack(pack, strategy, use_llm=use_llm, client=client)
        for pack in packs
    ]
    atomic_write_json(output_path, feedbacks)
    return feedbacks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent 5a: Outreach Critic (critic only)")
    parser.add_argument("--packs", default=str(APPLICATION_PACKS_FILE))
    parser.add_argument("--output", default=str(OUTREACH_FEEDBACK_FILE))
    parser.add_argument("--no-llm", action="store_true")
    args = parser.parse_args(argv)

    fbs = run_outreach_critic(
        packs_path=Path(args.packs),
        output_path=Path(args.output),
        use_llm=not args.no_llm,
    )
    print(f"[Agent 5a Outreach Critic] Critiqued {len(fbs)} packs -> {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
