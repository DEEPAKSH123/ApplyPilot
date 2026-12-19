"""Agent 5b: Outreach Optimizer (applies Critic feedback cleanly).

Mirrors `D:\\Youtube agents\\agent_metadata_optimizer.py`:
Takes the original outreach draft + `OutreachFeedback` from Agent 5a, applies
ONLY targeted improvements without inventing facts, saves `optimized_outreach.json`,
and transitions lifecycle rows to `optimized`.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from applypilot.config import DB_PATH
from applypilot.multi_agent.agent_outreach_critic import run_outreach_critic
from applypilot.multi_agent.contracts import (
    APPLICATION_PACKS_FILE,
    OPTIMIZED_OUTREACH_FILE,
    OUTREACH_FEEDBACK_FILE,
    FinalApplicationPack,
    OptimizedOutreachOutput,
    OutreachChangesApplied,
    OutreachFeedback,
    OutreachPayload,
    atomic_write_json,
    call_gemini_structured,
    ensure_multi_agent_dirs,
    get_genai_client,
    load_json_safe,
)
from applypilot.multi_agent.lifecycle_db import get_lifecycle_connection, upsert_job_lifecycle

log = logging.getLogger(__name__)

OPTIMIZER_SYSTEM_INSTRUCTION = """You are Agent 5b (Outreach Optimizer) for a 2-YOE Backend Engineer at Meesho.
Apply ONLY the concrete improvements requested by the Outreach Critic.
STRICT RULE: Preserve every factual claim and verified metric exactly—never invent new companies, skills, or numbers.
Keep subject <= 75 chars, email body 70–155 words, LinkedIn DM <= 290 chars."""


class _OptimizedDraftLLM(BaseModel):
    optimized: OutreachPayload
    changes_applied: OutreachChangesApplied


def _deterministic_optimize(
    pack: FinalApplicationPack,
    feedback: OutreachFeedback,
) -> OptimizedOutreachOutput:
    d = pack.draft
    subj = d.draft_subject.strip()
    body = d.draft_email_body.strip()
    dm = d.linkedin_dm_draft.strip()

    s_note = "Kept crisp as-is."
    if len(subj) > 75:
        subj = subj[:72].rstrip(" -|") + "..."
        s_note = "Trimmed subject <= 75 chars to avoid mobile truncation."

    dm_note = "Kept concise within 300-char LinkedIn note limit."
    if len(dm) > 290:
        dm = dm[:287].rstrip() + "..."
        dm_note = "Trimmed LinkedIn DM under 290 chars for connection-note compatibility."

    b_note = "Preserved verified Meesho metrics and clear CTA."
    if feedback.body_review.issues:
        b_note = f"Reviewed issues ({len(feedback.body_review.issues)}); kept body grounded and concise."

    return OptimizedOutreachOutput(
        rowid=pack.rowid,
        company=d.company,
        title=d.title,
        original=OutreachPayload(
            subject=d.draft_subject.strip(),
            email_body=d.draft_email_body.strip(),
            linkedin_dm=d.linkedin_dm_draft.strip(),
        ),
        optimized=OutreachPayload(subject=subj, email_body=body, linkedin_dm=dm),
        changes_applied=OutreachChangesApplied(
            subject=s_note, email_body=b_note, linkedin_dm=dm_note
        ),
        critic_overall_score_before=feedback.overall_score,
    )


def optimize_outreach_pack(
    pack: FinalApplicationPack,
    feedback: OutreachFeedback,
    *,
    use_llm: bool = True,
    client: Any = None,
) -> OptimizedOutreachOutput:
    d = pack.draft
    has_issues = bool(
        feedback.subject_review.issues
        or feedback.body_review.issues
        or feedback.dm_review.issues
        or feedback.overall_score < 8.0
    )
    if use_llm and has_issues:
        genai_client = client or get_genai_client()
        if genai_client is not None:
            prompt = (
                "Apply the Outreach Critic's feedback to improve this recruiter outreach draft.\n"
                "Do NOT invent any new metrics, employers, or skills.\n\n"
                + json.dumps(
                    {
                        "company": d.company,
                        "title": d.title,
                        "original": {
                            "subject": d.draft_subject,
                            "email_body": d.draft_email_body,
                            "linkedin_dm": d.linkedin_dm_draft,
                        },
                        "critic_feedback": feedback.model_dump(),
                    },
                    indent=2,
                )
            )
            try:
                out = call_gemini_structured(
                    genai_client,
                    prompt,
                    _OptimizedDraftLLM,
                    system_instruction=OPTIMIZER_SYSTEM_INSTRUCTION,
                    temperature=0.25,
                )
                opt_subj = out.optimized.subject.strip()[:85] or d.draft_subject.strip()
                opt_dm = out.optimized.linkedin_dm.strip()[:300] or d.linkedin_dm_draft.strip()
                opt_body = out.optimized.email_body.strip() or d.draft_email_body.strip()
                return OptimizedOutreachOutput(
                    rowid=pack.rowid,
                    company=d.company,
                    title=d.title,
                    original=OutreachPayload(
                        subject=d.draft_subject.strip(),
                        email_body=d.draft_email_body.strip(),
                        linkedin_dm=d.linkedin_dm_draft.strip(),
                    ),
                    optimized=OutreachPayload(
                        subject=opt_subj, email_body=opt_body, linkedin_dm=opt_dm
                    ),
                    changes_applied=out.changes_applied,
                    critic_overall_score_before=feedback.overall_score,
                )
            except Exception as exc:
                log.warning("Outreach Optimizer LLM failed for rowid=%d, using deterministic optimization: %s", pack.rowid, exc)

    return _deterministic_optimize(pack, feedback)


def run_outreach_pipeline(
    *,
    packs_path: Path = APPLICATION_PACKS_FILE,
    feedback_path: Path = OUTREACH_FEEDBACK_FILE,
    output_path: Path = OPTIMIZED_OUTREACH_FILE,
    db_path: Path | str | None = None,
    use_llm: bool = True,
) -> list[OptimizedOutreachOutput]:
    """Run Agent 5a (Critic) -> Agent 5b (Optimizer) back-to-back."""
    ensure_multi_agent_dirs()
    feedbacks = run_outreach_critic(
        packs_path=packs_path,
        output_path=feedback_path,
        use_llm=use_llm,
    )
    fb_by_id = {fb.rowid: fb for fb in feedbacks}

    raw_packs = load_json_safe(packs_path, [])
    packs = [FinalApplicationPack.model_validate(item) for item in raw_packs]
    client = get_genai_client() if use_llm else None

    results: list[OptimizedOutreachOutput] = []
    for pack in packs:
        fb = fb_by_id.get(pack.rowid)
        if fb is None:
            continue
        results.append(optimize_outreach_pack(pack, fb, use_llm=use_llm, client=client))

    atomic_write_json(output_path, results)

    conn = get_lifecycle_connection(db_path or DB_PATH)
    try:
        for res in results:
            row = conn.execute(
                "SELECT state FROM agent_job_lifecycle WHERE job_rowid = ?",
                (res.rowid,),
            ).fetchone()
            preserve = row and row["state"] in ("prefilled", "applied")
            upsert_job_lifecycle(
                conn,
                res.rowid,
                state=None if preserve else "optimized",
                outreach_score_before=res.critic_overall_score_before,
                optimized_subject=res.optimized.subject,
                optimized_email_body=res.optimized.email_body,
                optimized_linkedin_dm=res.optimized.linkedin_dm,
            )
    finally:
        conn.close()

    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent 5a+5b: Outreach Critic -> Optimizer")
    parser.add_argument("--packs", default=str(APPLICATION_PACKS_FILE))
    parser.add_argument("--feedback", default=str(OUTREACH_FEEDBACK_FILE))
    parser.add_argument("--output", default=str(OPTIMIZED_OUTREACH_FILE))
    parser.add_argument("--no-llm", action="store_true")
    args = parser.parse_args(argv)

    results = run_outreach_pipeline(
        packs_path=Path(args.packs),
        feedback_path=Path(args.feedback),
        output_path=Path(args.output),
        use_llm=not args.no_llm,
    )
    print(f"[Agent 5 Outreach] Optimized {len(results)} outreach packs -> {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
