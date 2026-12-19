"""Unified WAL-mode SQLite lifecycle layer for the multi-agent job pipeline.

Mirrors `D:\\Youtube agents\\pipeline_db.py`:
- Uses the single ApplyPilot database (`applypilot.db`) without modifying existing tables.
- Adds idempotent tables: `agent_job_lifecycle`, `agent_pipeline_runs`, `agent_learning_history`.
- Tracks explicit state transitions:
    discovered -> shortlisted -> crafted -> optimized -> prefilled -> applied
    (plus review/error states: needs_review, failed)
- Tracks Human-in-the-Loop approval gate (`hitl_status`: pending | approved | rejected).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from applypilot.config import DB_PATH

VALID_STATES = (
    "discovered",
    "shortlisted",
    "crafted",
    "optimized",
    "prefilled",
    "applied",
    "needs_review",
    "failed",
)

VALID_HITL_STATUSES = ("pending", "approved", "rejected")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_lifecycle_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection with row_factory and multi-agent tables ensured."""
    path = Path(db_path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    ensure_multi_agent_schema(conn)
    return conn


def ensure_multi_agent_schema(conn: sqlite3.Connection) -> None:
    """Create multi-agent tables idempotently without touching existing ApplyPilot tables."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_job_lifecycle (
            job_rowid INTEGER PRIMARY KEY,
            job_url TEXT,
            application_url TEXT,
            title TEXT,
            company TEXT,
            location TEXT,
            matched_profile TEXT,
            bucket TEXT,
            state TEXT NOT NULL DEFAULT 'shortlisted',
            hitl_status TEXT NOT NULL DEFAULT 'pending',
            is_referral_community INTEGER NOT NULL DEFAULT 0,
            scout_score REAL,
            fit_score INTEGER,
            num_applicants INTEGER,
            critic_score REAL,
            critic_decision TEXT,
            factual_accuracy_ok INTEGER,
            outreach_score_before REAL,
            why_chosen TEXT,
            critic_summary TEXT,
            hallucination_flags_json TEXT,
            risk_flags_json TEXT,
            resume_path TEXT,
            cover_letter_path TEXT,
            pitch_summary TEXT,
            optimized_subject TEXT,
            optimized_email_body TEXT,
            optimized_linkedin_dm TEXT,
            error_message TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            applied_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ajl_state ON agent_job_lifecycle(state)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ajl_hitl ON agent_job_lifecycle(hitl_status)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_pipeline_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phase TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            steps_json TEXT,
            error_message TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_learning_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_date TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def upsert_job_lifecycle(
    conn: sqlite3.Connection,
    job_rowid: int,
    **fields: Any,
) -> None:
    """Insert or partially update a job lifecycle record."""
    now = utc_now_iso()
    allowed = {
        "job_url",
        "application_url",
        "title",
        "company",
        "location",
        "matched_profile",
        "bucket",
        "state",
        "hitl_status",
        "is_referral_community",
        "scout_score",
        "fit_score",
        "num_applicants",
        "critic_score",
        "critic_decision",
        "factual_accuracy_ok",
        "outreach_score_before",
        "why_chosen",
        "critic_summary",
        "hallucination_flags_json",
        "risk_flags_json",
        "resume_path",
        "cover_letter_path",
        "pitch_summary",
        "optimized_subject",
        "optimized_email_body",
        "optimized_linkedin_dm",
        "error_message",
        "attempts",
        "applied_at",
    }
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}

    if "state" in updates and updates["state"] not in VALID_STATES:
        raise ValueError(f"Invalid lifecycle state: {updates['state']}")
    if "hitl_status" in updates and updates["hitl_status"] not in VALID_HITL_STATUSES:
        raise ValueError(f"Invalid hitl_status: {updates['hitl_status']}")

    exists = conn.execute(
        "SELECT 1 FROM agent_job_lifecycle WHERE job_rowid = ?",
        (job_rowid,),
    ).fetchone()

    if exists is None:
        updates.setdefault("state", "shortlisted")
        updates.setdefault("hitl_status", "pending")
        updates["job_rowid"] = job_rowid
        updates["created_at"] = now
        updates["updated_at"] = now
        cols = list(updates.keys())
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO agent_job_lifecycle ({', '.join(cols)}) VALUES ({placeholders})",
            [updates[c] for c in cols],
        )
    else:
        updates["updated_at"] = now
        assignments = ", ".join(f"{k} = ?" for k in updates.keys())
        conn.execute(
            f"UPDATE agent_job_lifecycle SET {assignments} WHERE job_rowid = ?",
            [*updates.values(), job_rowid],
        )
    conn.commit()


def set_hitl_status(conn: sqlite3.Connection, job_rowid: int, hitl_status: str) -> bool:
    """Update HITL approval status (`pending`, `approved`, `rejected`) for a job."""
    if hitl_status not in VALID_HITL_STATUSES:
        raise ValueError(f"Invalid hitl_status: {hitl_status}")
    now = utc_now_iso()
    cur = conn.execute(
        "UPDATE agent_job_lifecycle SET hitl_status = ?, updated_at = ? WHERE job_rowid = ?",
        (hitl_status, now, job_rowid),
    )
    conn.commit()
    return cur.rowcount > 0


def mark_lifecycle_applied(conn: sqlite3.Connection, job_rowid: int) -> bool:
    """Mark a job as applied in both `agent_job_lifecycle` and the main `jobs` table (if present)."""
    now = utc_now_iso()
    cur = conn.execute(
        """
        UPDATE agent_job_lifecycle
        SET state = 'applied', applied_at = ?, updated_at = ?, error_message = NULL
        WHERE job_rowid = ?
        """,
        (now, now, job_rowid),
    )
    has_jobs = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
    ).fetchone()
    if has_jobs:
        conn.execute(
            "UPDATE jobs SET apply_status = 'applied', applied_at = ? WHERE rowid = ?",
            (now, job_rowid),
        )
    conn.commit()
    return cur.rowcount > 0


def list_lifecycle_items(
    conn: sqlite3.Connection,
    *,
    limit: int = 50,
    include_rejected: bool = False,
) -> list[dict[str, Any]]:
    """Return lifecycle items ordered by HITL priority, critic score, and scout score."""
    where = "" if include_rejected else "WHERE hitl_status != 'rejected'"
    rows = conn.execute(
        f"""
        SELECT * FROM agent_job_lifecycle
        {where}
        ORDER BY
            CASE hitl_status WHEN 'approved' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
            CASE state WHEN 'prefilled' THEN 0 WHEN 'optimized' THEN 1 WHEN 'crafted' THEN 2 WHEN 'needs_review' THEN 3 WHEN 'shortlisted' THEN 4 WHEN 'applied' THEN 5 ELSE 6 END,
            COALESCE(critic_score, -1) DESC,
            COALESCE(scout_score, -1) DESC,
            updated_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        for jcol, outcol in (
            ("hallucination_flags_json", "hallucination_flags"),
            ("risk_flags_json", "risk_flags"),
        ):
            raw = d.get(jcol)
            try:
                d[outcol] = json.loads(raw) if raw else []
            except Exception:
                d[outcol] = []
        items.append(d)
    return items


def record_pipeline_run(
    conn: sqlite3.Connection,
    phase: str,
    status: str,
    started_at: str,
    finished_at: str | None,
    steps: list[dict[str, Any]],
    error_message: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO agent_pipeline_runs (phase, status, started_at, finished_at, steps_json, error_message)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (phase, status, started_at, finished_at, json.dumps(steps), error_message),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_recent_runs(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM agent_pipeline_runs ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["steps"] = json.loads(d.get("steps_json") or "[]")
        except Exception:
            d["steps"] = []
        out.append(d)
    return out


def get_pipeline_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Return compact aggregate counts across lifecycle states and HITL approvals."""
    by_state = {
        row[0]: int(row[1])
        for row in conn.execute(
            "SELECT state, COUNT(*) FROM agent_job_lifecycle GROUP BY state"
        ).fetchall()
    }
    by_hitl = {
        row[0]: int(row[1])
        for row in conn.execute(
            "SELECT hitl_status, COUNT(*) FROM agent_job_lifecycle GROUP BY hitl_status"
        ).fetchall()
    }
    approved_queue = conn.execute(
        "SELECT COUNT(*) FROM agent_job_lifecycle WHERE hitl_status = 'approved' AND state NOT IN ('applied')"
    ).fetchone()[0]
    return {
        "total": sum(by_state.values()),
        "shortlisted": by_state.get("shortlisted", 0),
        "crafted": by_state.get("crafted", 0),
        "optimized": by_state.get("optimized", 0),
        "prefilled": by_state.get("prefilled", 0),
        "applied": by_state.get("applied", 0),
        "needs_review": by_state.get("needs_review", 0),
        "failed": by_state.get("failed", 0),
        "pending_hitl": by_hitl.get("pending", 0),
        "approved_hitl": by_hitl.get("approved", 0),
        "rejected_hitl": by_hitl.get("rejected", 0),
        "approved_ready_to_apply": int(approved_queue),
    }


def save_learning_snapshot(conn: sqlite3.Connection, run_date: str, snapshot: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO agent_learning_history (run_date, snapshot_json, created_at) VALUES (?, ?, ?)",
        (run_date, json.dumps(snapshot, ensure_ascii=False), utc_now_iso()),
    )
    conn.commit()
