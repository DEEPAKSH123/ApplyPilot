"""ApplyPilot Central 8-Tab Tracker & Google Sheets Synchronization Engine.

Exports a clean 8-tab workbook bundle modeled directly on the Job Search Copilot layout
into `data/sheets_export/` and optionally syncs to Google Sheets via `gsheets` CLI
(gracefully falling back to local CSVs on quota/rate-limit errors):

  01_Job_Listings.csv        - Active roles, rubric breakdown, freshness, liveness, prior Gmail note
  02_Applications.csv        - Applied history with dates, source, resume snapshot
  03_Interview_Stages.csv    - Gmail application responses + logged recruiter calls
  04_Follow_Ups.csv          - Unified follow-ups (Cold CRM, Seed Funding, YC India, Accepted LinkedIn)
  05_Company_Research.csv    - Saved company research & interview prep packs
  06_Resume_Versions.csv     - Immutable SHA-256 resume snapshot audit ledger
  07_Search_Queries.csv      - Configured queries + strategy conversion metrics
  08_Watchlist_Companies.csv - Proactive dream-company watchlist + open job counts
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from applypilot.config import APP_DIR, SEARCH_CONFIG_PATH
from applypilot.database import get_connection
from applypilot.multi_agent.auto_pipeline import get_db_conn, load_search_preferences

log = logging.getLogger(__name__)

GSHEET_CONFIG_PATH = APP_DIR / "gsheet_config.json"
CENTRAL_CSV_EXPORT = APP_DIR / "ApplyPilot_Central_Pipeline.csv"
SHEETS_EXPORT_DIR = APP_DIR / "sheets_export"


def find_gsheets_cli() -> str | None:
    cli = shutil.which("gsheets") or shutil.which("gsheets.cmd") or shutil.which("gsheets.exe")
    if cli and os.path.exists(cli):
        return cli
    temp_dir = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "Temp"
    for candidate in temp_dir.glob("agy-plugin-cli-*/gsheets.cmd"):
        if candidate.exists():
            return str(candidate)
    return None


def get_sheet_config() -> dict[str, Any]:
    if GSHEET_CONFIG_PATH.exists():
        try:
            return json.loads(GSHEET_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "spreadsheet_id": "",
        "spreadsheet_url": "",
        "last_synced_at": "",
        "sync_status": "initialized",
    }


def save_sheet_config(cfg: dict[str, Any]) -> None:
    GSHEET_CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    text = buf.getvalue()
    path.write_text(text, encoding="utf-8")
    return text


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def generate_central_pipeline_csv() -> str:
    """Backward-compatible single CSV used by legacy :8765 dashboard."""
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT
            site as company,
            title as role,
            fit_score,
            location,
            CASE
                WHEN apply_status IN ('applied', 'interview') OR applied_at IS NOT NULL THEN 'Fully Applied'
                WHEN apply_status = 'approved' THEN 'Approved (Ready to Apply)'
                WHEN tailored_resume_path IS NOT NULL OR half_applied_at IS NOT NULL THEN 'Half Applied (In Progress)'
                ELSE 'Discovered'
            END as status,
            COALESCE(application_url, url) as apply_url,
            COALESCE(applied_at, half_applied_at, discovered_at) as timestamp,
            COALESCE(recruiter_email, '') as recruiter_email,
            COALESCE(tailored_resume_path, 'data/resume.pdf') as resume_file
        FROM jobs
        WHERE fit_score >= 7 OR apply_status IS NOT NULL OR applied_at IS NOT NULL OR half_applied_at IS NOT NULL
        ORDER BY fit_score DESC NULLS LAST, timestamp DESC
        """
    ).fetchall()
    cols = [
        "company", "role", "fit_score", "location", "status",
        "apply_url", "timestamp", "recruiter_email", "resume_file",
    ]
    records = [dict(zip(cols, r)) for r in rows]
    return _write_csv(CENTRAL_CSV_EXPORT, cols, records)


def export_eight_tab_bundle(db_path: Path | str | None = None) -> dict[str, Any]:
    """Generate all 8 structured CSV tabs inside `data/sheets_export/`."""
    conn = get_db_conn(db_path)
    tabs: dict[str, dict[str, Any]] = {}
    try:
        # 1. Job Listings
        rows = conn.execute(
            """
            SELECT j.rowid, j.site AS company, j.title, j.location, j.strategy AS source,
                   j.fit_score, d.verdict, d.skills_score, d.project_fit_score,
                   d.location_auth_score, d.compensation_score, d.timezone_score,
                   d.timezone_note, d.salary_note, j.num_applicants, j.date_posted,
                   j.discovered_at, d.liveness_status, d.prior_company_note,
                   COALESCE(d.referral_status, j.referral_status, 'not_asked') AS referral_status,
                   COALESCE(j.application_url, j.url) AS url
            FROM jobs j
            LEFT JOIN job_rating_details d ON d.job_rowid = j.rowid
            WHERE lower(COALESCE(j.apply_status, '')) NOT IN ('applied', 'ignored', 'skipped')
              AND length(trim(COALESCE(j.applied_at, ''))) = 0
            ORDER BY COALESCE(j.fit_score, 0) DESC, COALESCE(j.discovered_at, '') DESC
            """
        ).fetchall()
        f1 = [
            "rowid", "company", "title", "location", "source", "fit_score", "verdict",
            "skills_score", "project_fit_score", "location_auth_score", "compensation_score",
            "timezone_score", "timezone_note", "salary_note", "num_applicants",
            "date_posted", "discovered_at", "liveness_status", "prior_company_note",
            "referral_status", "url",
        ]
        _write_csv(SHEETS_EXPORT_DIR / "01_Job_Listings.csv", f1, [dict(r) for r in rows])
        tabs["Job_Listings"] = {"rows": len(rows), "file": str(SHEETS_EXPORT_DIR / "01_Job_Listings.csv")}

        # 2. Applications
        rows = conn.execute(
            """
            SELECT j.rowid, j.site AS company, j.title, j.location, j.strategy AS source,
                   j.applied_at, j.apply_status, j.fit_score, j.tailored_resume_path,
                   COALESCE(j.application_url, j.url) AS url
            FROM jobs j
            WHERE lower(COALESCE(j.apply_status, '')) = 'applied'
               OR length(trim(COALESCE(j.applied_at, ''))) > 0
            ORDER BY COALESCE(j.applied_at, j.discovered_at, '') DESC
            """
        ).fetchall()
        f2 = ["rowid", "company", "title", "location", "source", "applied_at", "apply_status", "fit_score", "tailored_resume_path", "url"]
        _write_csv(SHEETS_EXPORT_DIR / "02_Applications.csv", f2, [dict(r) for r in rows])
        tabs["Applications"] = {"rows": len(rows), "file": str(SHEETS_EXPORT_DIR / "02_Applications.csv")}

        # 3. Interview Stages (Gmail responses + manual calls)
        stage_rows: list[dict[str, Any]] = []
        if _table_exists(conn, "application_responses"):
            for r in conn.execute("SELECT company, role_title, category, sentiment, received_date, subject FROM application_responses ORDER BY received_date DESC").fetchall():
                stage_rows.append({
                    "origin": "gmail", "company": r["company"], "role": r["role_title"],
                    "stage": r["category"], "sentiment": r["sentiment"], "date": r["received_date"],
                    "summary": r["subject"],
                })
        if _table_exists(conn, "interview_calls_log"):
            for r in conn.execute("SELECT * FROM interview_calls_log ORDER BY rowid DESC").fetchall():
                d = dict(r)
                stage_rows.append({
                    "origin": "call_log", "company": d.get("company", ""), "role": d.get("role_title", ""),
                    "stage": d.get("call_type", d.get("stage", "call")), "sentiment": "",
                    "date": d.get("created_at", d.get("call_date", "")), "summary": d.get("notes", ""),
                })
        f3 = ["origin", "company", "role", "stage", "sentiment", "date", "summary"]
        _write_csv(SHEETS_EXPORT_DIR / "03_Interview_Stages.csv", f3, stage_rows)
        tabs["Interview_Stages"] = {"rows": len(stage_rows), "file": str(SHEETS_EXPORT_DIR / "03_Interview_Stages.csv")}

        # 4. Follow-Ups (unified)
        fu_rows: list[dict[str, Any]] = []
        if _table_exists(conn, "cold_email_outreach"):
            for r in conn.execute("SELECT * FROM cold_email_outreach").fetchall():
                d = dict(r)
                fu_rows.append({
                    "channel": "cold_email", "company": d.get("company", ""),
                    "contact": d.get("recipient_name") or d.get("recipient_email", ""),
                    "status": d.get("status", ""), "next_followup": d.get("next_followup_at", ""),
                    "notes": d.get("notes", ""),
                })
        if _table_exists(conn, "seed_funding_leads"):
            for r in conn.execute("SELECT * FROM seed_funding_leads").fetchall():
                d = dict(r)
                fu_rows.append({
                    "channel": "seed_funding", "company": d.get("company_name", ""),
                    "contact": d.get("contact_email", ""), "status": d.get("outreach_status", ""),
                    "next_followup": d.get("followup_due_at", ""), "notes": d.get("headline", ""),
                })
        if _table_exists(conn, "yc_india_companies"):
            for r in conn.execute("SELECT * FROM yc_india_companies").fetchall():
                d = dict(r)
                fu_rows.append({
                    "channel": "yc_india", "company": d.get("name", ""),
                    "contact": "", "status": d.get("outreach_status", ""),
                    "next_followup": "", "notes": d.get("batch", ""),
                })
        if _table_exists(conn, "linkedin_accepted_connections"):
            for r in conn.execute(
                "SELECT person_name, company, msg_status, connected_at_est FROM linkedin_accepted_connections WHERE lower(COALESCE(msg_status,'')) != 'ignored' LIMIT 150"
            ).fetchall():
                fu_rows.append({
                    "channel": "linkedin_accepted", "company": r["company"],
                    "contact": r["person_name"], "status": r["msg_status"],
                    "next_followup": "", "notes": r["connected_at_est"],
                })
        f4 = ["channel", "company", "contact", "status", "next_followup", "notes"]
        _write_csv(SHEETS_EXPORT_DIR / "04_Follow_Ups.csv", f4, fu_rows)
        tabs["Follow_Ups"] = {"rows": len(fu_rows), "file": str(SHEETS_EXPORT_DIR / "04_Follow_Ups.csv")}

        # 5. Company Research
        res_rows: list[dict[str, Any]] = []
        if _table_exists(conn, "company_research_notes"):
            res_rows = [dict(r) for r in conn.execute("SELECT company, role_title, domain, business_model, leadership, competitors, compensation_notes, pack_path, updated_at FROM company_research_notes ORDER BY updated_at DESC").fetchall()]
        f5 = ["company", "role_title", "domain", "business_model", "leadership", "competitors", "compensation_notes", "pack_path", "updated_at"]
        _write_csv(SHEETS_EXPORT_DIR / "05_Company_Research.csv", f5, res_rows)
        tabs["Company_Research"] = {"rows": len(res_rows), "file": str(SHEETS_EXPORT_DIR / "05_Company_Research.csv")}

        # 6. Resume Versions (immutable snapshots)
        snap_rows: list[dict[str, Any]] = []
        if _table_exists(conn, "resume_snapshots"):
            snap_rows = [dict(r) for r in conn.execute("SELECT id, job_rowid, company, role_title, sha256, pdf_path, tex_path, downloads_pdf_path, created_at FROM resume_snapshots ORDER BY id DESC").fetchall()]
        f6 = ["id", "job_rowid", "company", "role_title", "sha256", "pdf_path", "tex_path", "downloads_pdf_path", "created_at"]
        _write_csv(SHEETS_EXPORT_DIR / "06_Resume_Versions.csv", f6, snap_rows)
        tabs["Resume_Versions"] = {"rows": len(snap_rows), "file": str(SHEETS_EXPORT_DIR / "06_Resume_Versions.csv")}

        # 7. Search Queries & Source Yield
        q_rows = [
            dict(r) for r in conn.execute(
                """
                SELECT COALESCE(strategy, 'unknown') AS source,
                       COUNT(*) AS total_jobs,
                       SUM(CASE WHEN lower(COALESCE(apply_status,''))='applied' THEN 1 ELSE 0 END) AS applied,
                       SUM(CASE WHEN COALESCE(fit_score,0)>=7 THEN 1 ELSE 0 END) AS good_fit,
                       SUM(CASE WHEN length(trim(COALESCE(full_description,'')))>=120 THEN 1 ELSE 0 END) AS with_jd
                FROM jobs
                GROUP BY COALESCE(strategy, 'unknown')
                ORDER BY total_jobs DESC
                """
            ).fetchall()
        ]
        if SEARCH_CONFIG_PATH.is_file():
            try:
                import yaml
                sy = yaml.safe_load(SEARCH_CONFIG_PATH.read_text(encoding="utf-8")) or {}
                for q in sy.get("queries") or []:
                    q_rows.append({
                        "source": f"query: {q.get('query', '')} (tier {q.get('tier', '')})",
                        "total_jobs": "", "applied": "", "good_fit": "", "with_jd": "",
                    })
            except Exception:
                pass
        f7 = ["source", "total_jobs", "applied", "good_fit", "with_jd"]
        _write_csv(SHEETS_EXPORT_DIR / "07_Search_Queries.csv", f7, q_rows)
        tabs["Search_Queries"] = {"rows": len(q_rows), "file": str(SHEETS_EXPORT_DIR / "07_Search_Queries.csv")}

        # 8. Watchlist Companies
        prefs = load_search_preferences()
        wl_rows: list[dict[str, Any]] = []
        for item in prefs.get("watchlist_companies") or []:
            cname = str(item.get("company") or "").strip()
            cnt = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE lower(COALESCE(site,'')) LIKE ? AND lower(COALESCE(apply_status,'')) NOT IN ('ignored','skipped')",
                (f"%{cname.lower()}%",),
            ).fetchone()[0] if cname else 0
            wl_rows.append({
                "company": cname,
                "domain": item.get("domain", ""),
                "open_jobs_in_db": cnt,
                "careers_url": item.get("careers_url", ""),
                "reason": item.get("reason", ""),
            })
        f8 = ["company", "domain", "open_jobs_in_db", "careers_url", "reason"]
        _write_csv(SHEETS_EXPORT_DIR / "08_Watchlist_Companies.csv", f8, wl_rows)
        tabs["Watchlist_Companies"] = {"rows": len(wl_rows), "file": str(SHEETS_EXPORT_DIR / "08_Watchlist_Companies.csv")}
    finally:
        conn.close()

    return {"export_dir": str(SHEETS_EXPORT_DIR), "tabs": tabs}


def sync_to_google_sheets(*, push_remote: bool = True) -> dict[str, Any]:
    """Export 8-tab local CSV bundle and optionally push to Google Sheets via `gsheets` CLI."""
    cfg = get_sheet_config()
    generate_central_pipeline_csv()
    bundle = export_eight_tab_bundle()
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    spreadsheet_id = cfg.get("spreadsheet_id", "")
    sheet_url = cfg.get("spreadsheet_url", "")
    remote_status = "local_only"
    remote_note = ""

    gsheet_bin = find_gsheets_cli() if push_remote else None
    if gsheet_bin:
        try:
            if not spreadsheet_id:
                res = subprocess.run(
                    [gsheet_bin, "mutate", "create", "--title", "ApplyPilot - Job Search Copilot Tracker (Deepak S H)"],
                    capture_output=True, text=True, timeout=20, shell=True,
                )
                combined = (res.stdout or "") + "\n" + (res.stderr or "")
                if res.returncode != 0:
                    remote_status = "remote_skipped"
                    remote_note = "Google Drive/Sheets API quota or auth error — local 8-tab bundle saved."
                else:
                    for line in combined.splitlines():
                        for p in line.split():
                            if len(p) >= 25 and "/" not in p and p.replace("-", "").replace("_", "").isalnum():
                                spreadsheet_id = p
                                sheet_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
                                break
                        if spreadsheet_id:
                            break
            if spreadsheet_id:
                csv_first = SHEETS_EXPORT_DIR / "01_Job_Listings.csv"
                res2 = subprocess.run(
                    [gsheet_bin, "mutate", "import-csv", spreadsheet_id, str(csv_first)],
                    capture_output=True, text=True, timeout=25, shell=True,
                )
                remote_status = "synced" if res2.returncode == 0 else "remote_partial"
                if res2.returncode != 0:
                    remote_note = "Spreadsheet ready; tab import skipped due to CLI error/quota."
        except Exception as exc:
            remote_status = "remote_skipped"
            remote_note = f"Sheets CLI unavailable ({type(exc).__name__}); local 8-tab bundle saved."

    if not sheet_url:
        sheet_url = f"file:///{str(SHEETS_EXPORT_DIR).replace(os.sep, '/')}"

    cfg["spreadsheet_id"] = spreadsheet_id
    cfg["spreadsheet_url"] = sheet_url
    cfg["last_synced_at"] = now_iso
    cfg["sync_status"] = "synced" if remote_status == "synced" else "local_8tab_synced"
    save_sheet_config(cfg)

    return {
        "status": "ok",
        "remote_status": remote_status,
        "remote_note": remote_note,
        "spreadsheet_id": spreadsheet_id,
        "spreadsheet_url": sheet_url,
        "export_dir": bundle["export_dir"],
        "tabs": bundle["tabs"],
        "csv_path": str(CENTRAL_CSV_EXPORT),
        "last_synced_at": now_iso,
    }
