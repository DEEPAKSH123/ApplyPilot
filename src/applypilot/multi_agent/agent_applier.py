"""Agent 6: HITL-Gated Prefill & Apply Executor.

Mirrors `D:\\Youtube agents\\agent_youtube_uploader.py --require-approval`:
- STRICT Human-in-the-Loop Gate: when `require_approval=True` (default), ONLY
  processes rows in `agent_job_lifecycle` with `hitl_status == 'approved'`.
- STRICT Zero Auto-Submission Rule (per WORKING.md / MEMORY.md): always runs
  Playwright in Prefill & Review Mode (`auto_submit=False`), attaches the resume
  PDF, and pauses on final review for Deepak to submit manually.
- Community/referral URLs (`kadegree`, `whatsapp`, `telegram`, `linkedin_post`)
  are marked `needs_review` with a clear hint rather than failing in Playwright.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, Callable

from applypilot.config import DB_PATH
from applypilot.multi_agent.contracts import (
    APPLY_RESULTS_FILE,
    atomic_write_json,
    ensure_multi_agent_dirs,
)
from applypilot.multi_agent.lifecycle_db import (
    get_lifecycle_connection,
    upsert_job_lifecycle,
    utc_now_iso,
)
from applypilot.scoring.router import FORM_URL_MARKERS

log = logging.getLogger(__name__)


def _is_startup_form_url(url: str) -> bool:
    u = (url or "").lower()
    return any(marker in u for marker in FORM_URL_MARKERS)


def _default_launch_prefill(item: dict[str, Any]) -> dict[str, Any]:
    """Launch existing ApplyPilot Playwright assistant strictly in Review Mode (auto_submit=False)."""
    target_url = str(item.get("application_url") or item.get("job_url") or "")
    rowid = int(item["job_rowid"])
    if _is_startup_form_url(target_url):
        from applypilot.apply.assistant import prefill_startup_form
        res = prefill_startup_form(
            target_url,
            matched_profile=item.get("matched_profile"),
            headless=False,
        )
        return {"status": "prefilled", "details": res}

    from applypilot.apply.assistant import launch_application_assistant
    res = launch_application_assistant(
        identifier=rowid,
        headed=True,
        auto_submit=False,  # Non-negotiable safety invariant: human clicks Submit
        is_batch=True,
    )
    return {"status": res.get("status") or "prefilled", "details": res}


def run_applier_agent(
    *,
    db_path: Path | str | None = None,
    output_path: Path = APPLY_RESULTS_FILE,
    limit: int = 5,
    require_approval: bool = True,
    target_rowid: int | None = None,
    launcher_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Prefill approved jobs in Review Mode (never auto-submits)."""
    ensure_multi_agent_dirs()
    conn = get_lifecycle_connection(db_path or DB_PATH)
    try:
        clauses = ["state != 'applied'"]
        params: list[Any] = []
        if target_rowid is not None:
            clauses.append("job_rowid = ?")
            params.append(target_rowid)
        if require_approval:
            clauses.append("hitl_status = 'approved'")
        sql = (
            f"SELECT * FROM agent_job_lifecycle WHERE {' AND '.join(clauses)} "
            "ORDER BY COALESCE(critic_score, -1) DESC, updated_at ASC LIMIT ?"
        )
        params.append(limit)
        items = [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()

    if not items:
        summary = {
            "finished_at": utc_now_iso(),
            "require_approval": require_approval,
            "auto_submit": False,
            "processed": 0,
            "results": [],
            "message": "No approved unapplied jobs in queue. Approve jobs in the UI first."
            if require_approval
            else "No unapplied jobs available.",
        }
        atomic_write_json(output_path, summary)
        return summary

    exec_fn = launcher_fn or _default_launch_prefill
    results: list[dict[str, Any]] = []

    conn = get_lifecycle_connection(db_path or DB_PATH)
    try:
        for item in items:
            rowid = int(item["job_rowid"])
            label = f"{item.get('title')} @ {item.get('company')}"
            if item.get("is_referral_community"):
                msg = "Community/referral post — open the link directly and send the optimized DM/email."
                upsert_job_lifecycle(conn, rowid, state="needs_review", error_message=msg)
                results.append({"rowid": rowid, "job": label, "status": "needs_review", "message": msg})
                continue

            try:
                out = exec_fn(item)
                status = str(out.get("status") or "prefilled").lower()
                if status in ("requires_login", "captcha_blocked", "needs_review"):
                    msg = f"Paused in browser ({status}) — complete step manually and click Mark Applied."
                    upsert_job_lifecycle(conn, rowid, state="needs_review", error_message=msg)
                    results.append({"rowid": rowid, "job": label, "status": "needs_review", "message": msg})
                else:
                    msg = "Pre-filled in Review Mode (auto_submit=False). Submit manually, then Mark Applied."
                    upsert_job_lifecycle(conn, rowid, state="prefilled", error_message=None)
                    results.append({"rowid": rowid, "job": label, "status": "prefilled", "message": msg})
            except Exception as exc:
                err = str(exc)[:300]
                log.error("Applier failed for rowid=%d (%s): %s", rowid, label, err)
                upsert_job_lifecycle(conn, rowid, state="failed", error_message=err)
                results.append({"rowid": rowid, "job": label, "status": "failed", "message": err})
    finally:
        conn.close()

    summary = {
        "finished_at": utc_now_iso(),
        "require_approval": require_approval,
        "auto_submit": False,
        "processed": len(results),
        "results": results,
    }
    atomic_write_json(output_path, summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent 6: HITL-Gated Prefill Executor (auto_submit=False)")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--rowid", type=int, default=None)
    parser.add_argument(
        "--require-approval",
        action="store_true",
        default=True,
        help="Only run jobs marked approved in agent_job_lifecycle (default: ON)",
    )
    args = parser.parse_args(argv)

    summary = run_applier_agent(
        limit=args.limit,
        require_approval=args.require_approval,
        target_rowid=args.rowid,
    )
    print(f"[Agent 6 Applier] Processed {summary['processed']} job(s) (Review Mode, auto_submit=False)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
