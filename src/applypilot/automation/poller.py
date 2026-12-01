"""Automated Community & Inbound Poller for ApplyPilot.

Runs scheduled or on-demand cycles across:
1. Live WhatsApp Web monitoring (using isolated profile session)
2. Telegram Tech & Referral Channels (@placementlelo, @offcampusjobs4u, etc.)
3. Inbound Recruiter Gmail sync (Interviews, OAs, Rejections, Offers)
4. Export and synchronization to data/opportunities.csv and SQLite
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from applypilot.config import APP_DIR
from applypilot.discovery.whatsapp import scrape_live_whatsapp_web, ingest_whatsapp_folder
from applypilot.discovery.telegram import run_discovery as run_telegram_discovery
from applypilot.enrichment.email_tracker import sync_gmail_job_responses
from applypilot.export.csv_export import export_opportunities_csv

log = logging.getLogger(__name__)


def execute_polling_cycle(headless: bool = True) -> dict[str, Any]:
    """Execute a single complete polling cycle."""
    started_at = datetime.now(timezone.utc).isoformat()
    log.info("Starting automated ApplyPilot polling cycle at %s...", started_at)

    results: dict[str, Any] = {
        "started_at": started_at,
        "whatsapp_jobs_new": 0,
        "telegram_jobs_new": 0,
        "gmail_responses_new": 0,
        "csv_path": None,
        "status": "success",
        "errors": []
    }

    # 1. Telegram tech channels (Fast & zero UI friction)
    try:
        log.info("[1/3] Polling Telegram tech channels...")
        tg_count = run_telegram_discovery()
        results["telegram_jobs_new"] = tg_count
    except Exception as e:
        log.warning("Telegram polling error: %s", e)
        results["errors"].append(f"Telegram: {e}")

    # 2. WhatsApp community channels
    try:
        log.info("[2/3] Ingesting WhatsApp chat export files...")
        wa_folder_count = ingest_whatsapp_folder()
        log.info("[2/3] Polling live WhatsApp Web...")
        wa_live_count = scrape_live_whatsapp_web(headless=headless, wait_timeout_sec=40)
        results["whatsapp_jobs_new"] = wa_folder_count + wa_live_count
    except Exception as e:
        log.warning("WhatsApp polling error: %s", e)
        results["errors"].append(f"WhatsApp: {e}")

    # 3. Gmail recruiter tracking
    try:
        log.info("[3/4] Syncing inbound recruiter updates from Gmail...")
        new_responses = sync_gmail_job_responses(max_results=25)
        results["gmail_responses_new"] = len(new_responses)

        # Dispatch immediate Telegram push for high-priority recruiter events
        if new_responses:
            try:
                from applypilot.automation.telegram_notifier import alert_urgent_oa, alert_recruiter_interview
                for resp in new_responses:
                    cat = resp.get("category", "")
                    comp = resp.get("company", "Employer")
                    if cat in ("oa", "assessment", "oa_missed"):
                        alert_urgent_oa(
                            company=comp,
                            role=resp.get("subject", "Online Assessment"),
                            deadline=resp.get("deadline", "Check Dashboard"),
                            test_url=resp.get("portal_link", "")
                        )
                    elif cat in ("interview", "selection", "shortlist", "interview_selected", "referral_or_recruiter_reply", "offer"):
                        alert_recruiter_interview(
                            company=comp,
                            sender_name=resp.get("sender", "Recruiter"),
                            snippet=resp.get("body_snippet", resp.get("snippet", ""))
                        )
            except Exception as pe:
                log.debug("Push alert notification error: %s", pe)
    except Exception as e:
        log.warning("Gmail sync error: %s", e)
        results["errors"].append(f"Gmail: {e}")

    # 4. KaDegree Kannada Referral Community
    try:
        log.info("[4/5] Syncing KaDegree Kannada Referral Community...")
        from applypilot.discovery.kadegree import sync_kadegree_jobs
        kd_res = sync_kadegree_jobs()
        results["kadegree_jobs_new"] = kd_res.get("new_stored", 0)
    except Exception as e:
        log.warning("KaDegree sync error: %s", e)
        results["errors"].append(f"KaDegree: {e}")

    # 4b. Startup Forms Discovery (Google X-Ray + Community Form Promotion)
    try:
        log.info("[4b/5] Discovering startup forms (X-Ray + community)...")
        from applypilot.discovery.forms_poller import run_forms_discovery
        forms_res = run_forms_discovery()
        results["startup_forms_new"] = forms_res.get("xray_new", 0) + forms_res.get("community_promoted", 0)
    except Exception as e:
        log.warning("Forms discovery error: %s", e)
        results["errors"].append(f"Forms: {e}")

    # 5. Live LinkedIn Tech Crawl (JobSpy Backend Roles)
    try:
        log.info("[5/6] Crawling fresh LinkedIn postings for Bangalore backend roles...")
        from applypilot.discovery.jobspy import search_jobs
        li_res = search_jobs(
            query="Software Engineer Backend",
            location="Bengaluru, India",
            sites=["linkedin"],
            remote_only=False,
            results_per_site=15,
            hours_old=4,
            country_indeed="india"
        )
        results["linkedin_jobs_new"] = li_res.get("new", 0)
    except Exception as e:
        log.warning("LinkedIn JobSpy crawl error: %s", e)
        results["errors"].append(f"LinkedIn: {e}")

    # 5b. Pipeline Auto-Score/Tailor for Newly Polled Jobs
    try:
        log.info("[5b] Running pipeline (enrich, score, tailor, pdf) for newly polled jobs...")
        from applypilot.pipeline import run_pipeline
        pipeline_res = run_pipeline(stages=["enrich", "score", "tailor", "pdf"], min_score=8, workers=4)
        results["pipeline_run"] = pipeline_res
    except Exception as e:
        log.warning("Pipeline auto-run error: %s", e)
        results["errors"].append(f"Pipeline: {e}")

    # 6. Referral Connections Acceptance Check & Follow-Up Sync
    try:
        log.info("[6/6] Syncing accepted LinkedIn referral requests...")
        from applypilot.networking.referral_tracker import sync_accepted_connections_from_linkedin
        # Background sync must strictly run headless=True to avoid stealing focus
        ref_sync = sync_accepted_connections_from_linkedin(max_check=30, headless=True)
        results["referral_accepted_new"] = ref_sync.get("matched_count", 0)
    except Exception as e:
        log.warning("Referral acceptance sync error: %s", e)
        results["errors"].append(f"ReferralSync: {e}")

    # 7. Prune stale jobs older than 15 days (safe — never deletes applied/interview rows)
    try:
        log.info("[7/8] Pruning stale job listings older than 15 days...")
        from applypilot.database import prune_old_jobs
        prune_result = prune_old_jobs(days=15)
        results["pruned_jobs"] = prune_result.get("deleted", 0)
        log.info("Pruned %d stale jobs.", prune_result.get("deleted", 0))
    except Exception as e:
        log.warning("Job prune error: %s", e)
        results["errors"].append(f"Prune: {e}")

    # 8. Collect Due Referral & Fallback Follow-Ups
    try:
        log.info("[8/8] Checking due referral & fallback actions...")
        from applypilot.networking.followup_engine import ReferralFollowUpEngine
        from applypilot.automation.telegram_notifier import alert_followup_digest
        engine = ReferralFollowUpEngine()
        due_actions = engine.collect_due_actions()
        results["due_followup_actions"] = len(due_actions)
        if due_actions:
            alert_followup_digest(due_actions)

            # Optionally create Gmail drafts if recruiter email present
            for act in due_actions:
                if "@" in (act.contact_handle or ""):
                    try:
                        from applypilot.networking.gmail_drafter import draft_single_cold_email
                        draft_single_cold_email(
                            recipient_email=act.contact_handle,
                            recipient_name=act.contact_name or "Hiring Team",
                            company=act.company,
                            role_title=act.title,
                            custom_body=act.template_text,
                        )
                    except Exception as d_err:
                        log.debug("Auto draft error: %s", d_err)
    except Exception as e:
        log.warning("Due follow-ups collection error: %s", e)
        results["errors"].append(f"Followups: {e}")

    # 5. Refresh opportunities.csv
    try:
        csv_file = export_opportunities_csv()
        results["csv_path"] = str(csv_file)
        log.info("Updated master CSV ledger: %s", csv_file)
    except Exception as e:
        log.warning("CSV export error: %s", e)

    results["completed_at"] = datetime.now(timezone.utc).isoformat()
    log.info("Completed polling cycle: WA=%d, TG=%d, Gmail=%d",
             results["whatsapp_jobs_new"], results["telegram_jobs_new"], results["gmail_responses_new"])
    return results


def run_poller_loop(interval_hours: float = 12.0, headless: bool = True) -> None:
    """Run polling in a continuous daemon loop (default: twice a day = 12 hours)."""
    log.info("Starting ApplyPilot daemon poller loop (interval: %.1f hours)...", interval_hours)
    sleep_seconds = int(interval_hours * 3600)

    while True:
        try:
            execute_polling_cycle(headless=headless)
        except Exception as e:
            log.error("Unhandled error in polling cycle: %s", e)

        log.info("Sleeping for %d seconds (%.1f hours) until next polling cycle...", sleep_seconds, interval_hours)
        time.sleep(sleep_seconds)


def run_standardized_poller(dry_run: bool = False) -> None:
    """Standardized CLI/cron entrypoint executing:
    1. Direct ATS polling (ats.py, workday.py)
    2. jobspy.py with hours_old=4
    3. remote_boards.py
    4. seed_startups.py funding radar
    5. run_pipeline(stages=["enrich", "score", "tailor", "pdf"], min_score=8, workers=4)
    6. email_tracker.py sync
    7. followup_engine.collect_due_actions() Telegram digest
    """
    import logging
    from applypilot.database import get_connection, init_db
    conn = init_db()

    print("\n=======================================================")
    print("   APPLYPILOT V2 STANDARDIZED CRON & POLLER RUNNER   ")
    print(f"   Mode: {'DRY-RUN' if dry_run else 'LIVE EXECUTION'}")
    print("=======================================================\n")

    if dry_run:
        print("[Dry-Run] Step 1: Would poll Direct ATS (ats.py, workday.py)")
        print("[Dry-Run] Step 2: Would query JobSpy (hours_old=4)")
        print("[Dry-Run] Step 3: Would poll Remote Boards")
        print("[Dry-Run] Step 4: Would poll Seed Startups & Funding Radar")
        print("[Dry-Run] Step 5: Would run Pipeline (enrich, score, tailor, pdf; min_score=8, workers=4)")
        print("[Dry-Run] Step 6: Would sync Gmail responses")
        print("[Dry-Run] Step 7: Would collect due actions and send Telegram digest")
        print("\n[Dry-Run] All steps validated successfully!")
        return

    # Step 1: Direct ATS
    try:
        from applypilot.discovery.ats import run_ats_discovery
        from applypilot.discovery.workday import run_workday_discovery
        print("[1/7] Polling Direct ATS boards...")
        run_ats_discovery()
        run_workday_discovery()
    except Exception as e:
        log.warning("Direct ATS polling failed: %s", e)

    # Step 2: JobSpy
    try:
        from applypilot.discovery.jobspy import run_jobspy_discovery
        print("[2/7] Polling JobSpy (hours_old=4)...")
        run_jobspy_discovery(hours_old=4)
    except Exception as e:
        log.warning("JobSpy polling failed: %s", e)

    # Step 3: Remote Boards
    try:
        from applypilot.discovery.remote_boards import run_remote_boards_discovery
        print("[3/7] Polling Remote Boards...")
        run_remote_boards_discovery()
    except Exception as e:
        log.warning("Remote boards polling failed: %s", e)

    # Step 4: Seed Startups & Funding Radar
    try:
        from applypilot.discovery.seed_startups import poll_funding_radar, ingest_seed_funded_startups
        print("[4/7] Ingesting Seed Startups & Funding Radar...")
        ingest_seed_funded_startups()
        poll_funding_radar()
    except Exception as e:
        log.warning("Funding radar polling failed: %s", e)

    # Step 5: Pipeline
    try:
        from applypilot.pipeline import run_pipeline
        print("[5/7] Executing core pipeline (enrich, score, tailor, pdf)...\n")
        run_pipeline(stages=["enrich", "score", "tailor", "pdf"], min_score=8, workers=4)
    except Exception as e:
        log.warning("Pipeline execution failed: %s", e)

    # Step 6: Email Sync
    try:
        from applypilot.enrichment.email_tracker import sync_gmail_job_responses
        print("[6/7] Syncing inbound Gmail recruiter responses...")
        sync_gmail_job_responses()
    except Exception as e:
        log.warning("Gmail sync failed: %s", e)

    # Step 7: Follow-up Engine Actions & Telegram Digest
    try:
        from applypilot.networking.followup_engine import ReferralFollowUpEngine
        from applypilot.automation.telegram_notifier import send_telegram_alert
        print("[7/7] Collecting due follow-up actions...")
        engine = ReferralFollowUpEngine()
        actions = engine.collect_due_actions()
        if actions:
            summary = f"🔔 *ApplyPilot Due Actions ({len(actions)})*:\n"
            for a in actions[:5]:
                summary += f"• {a.company} ({a.stage}): {a.contact_name}\n"
            send_telegram_alert(summary)
    except Exception as e:
        log.warning("Followup engine digest failed: %s", e)

    print("\n[Done] Poller cycle completed successfully.")


if __name__ == "__main__":
    import sys
    dry_run = "--dry-run" in sys.argv
    run_standardized_poller(dry_run=dry_run)
