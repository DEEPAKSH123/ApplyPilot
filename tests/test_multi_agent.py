"""Deterministic unit & integration tests for ApplyPilot's multi-agent pipeline."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from applypilot.multi_agent import (
    agent_analytics,
    agent_applier,
    agent_crafter,
    agent_critic,
    agent_outreach_critic,
    agent_outreach_optimizer,
    agent_scout,
    contracts,
    lifecycle_db,
    orchestrator,
    simple_search,
    ui_server,
)


def _create_sample_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE jobs (
            url TEXT PRIMARY KEY,
            application_url TEXT,
            title TEXT,
            site TEXT,
            location TEXT,
            strategy TEXT,
            discovered_at TEXT,
            fit_score INTEGER,
            description TEXT,
            full_description TEXT,
            tailored_resume_path TEXT,
            cover_letter_path TEXT,
            apply_status TEXT,
            applied_at TEXT,
            num_applicants INTEGER,
            required_skills TEXT,
            matched_profile TEXT,
            channel_bucket TEXT,
            date_posted TEXT,
            referral_status TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE application_responses (
            company TEXT,
            role_title TEXT,
            received_date TEXT,
            sentiment TEXT,
            status TEXT,
            category TEXT,
            is_completed INTEGER
        )
        """
    )
    rows = [
        # Good Bengaluru Java/Go role
        ("https://example.com/j1", "https://jobs.lever.co/acme/backend-sde1", "Backend Engineer (Java/Go)", "AcmePay", "Bengaluru, India", "lever_api", "2026-12-19T12:00:00+00:00", 9, "Build Java Spring Boot, Go, Kafka, Redis microservices. 1-3 years experience.", "Build Java Spring Boot, Go, Kafka, Redis microservices. 1-3 years experience.", None, None, None, None, 42, '["Java", "Go", "Kafka", "Redis"]', "java_backend", "portal"),
        # Bad US-Remote role
        ("https://example.com/j2", "https://jobs.lever.co/usco/backend", "Backend Engineer", "USCo", "US-Remote, San Francisco", "lever_api", "2026-12-19T12:00:00+00:00", 9, "Go Kafka backend 2 years", "Go Kafka backend 2 years", None, None, None, None, 12, '["Go"]', "go_backend", "portal"),
        # Bad Senior role
        ("https://example.com/j3", "https://jobs.lever.co/bigco/sr", "Senior Backend Engineer", "BigCo", "Bengaluru, India", "lever_api", "2026-12-19T12:00:00+00:00", 9, "Java microservices 6+ years experience", "Java microservices 6+ years experience", None, None, None, None, 20, '["Java"]', "java_backend", "portal"),
        # Bad placeholder title + garbled company
        ("https://example.com/j4", "https://linkedin.com/jobs/view/123", "Shared Target Job", "Department:", "Hyderabad, India", "jobspy", "2026-12-19T12:00:00+00:00", 10, "", "", None, None, None, None, 5, None, None, None),
        # Good Pune role with >4 YOE inside description -> must be rejected
        ("https://example.com/j5", "https://jobs.greenhouse.io/x/1", "Software Engineer II", "FinCorp", "Pune, India", "greenhouse_api", "2026-12-19T12:00:00+00:00", 8, "Requires 5-8 years of backend experience in Java.", "Requires 5-8 years of backend experience in Java.", None, None, None, None, 30, '["Java"]', "java_backend", "portal"),
        # Already applied role for analytics
        ("https://example.com/j6", "https://jobs.greenhouse.io/razorpay/1", "SDE I Backend", "Razorpay", "Bengaluru, India", "greenhouse_api", "2026-12-15T12:00:00+00:00", 9, "Java Kafka", "Java Kafka", None, None, "applied", "2026-12-16T10:00:00+00:00", 80, '["Java", "Kafka"]', "java_backend", "portal"),
        # Good community referral opening
        ("https://referral-community.kadegree.in/openings/99", "https://referral-community.kadegree.in/openings/99", "Backend Software Engineer", "ScaleUp", "Bengaluru, India", "kadegree_community", "2026-12-19T14:00:00+00:00", 8, "Go, Redis, Kafka distributed systems. 1-3 yrs.", "Go, Redis, Kafka distributed systems. 1-3 yrs.", None, None, None, None, 15, '["Go", "Redis"]', "go_backend", "referral"),
    ]
    conn.executemany(
        "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
        rows,
    )
    conn.execute(
        "INSERT INTO application_responses VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("Razorpay", "SDE I Backend", "2026-12-18T10:00:00+00:00", "positive", "Interview Invite", "interview", 0),
    )
    conn.commit()
    conn.close()


class MultiAgentPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "applypilot.db"
        _create_sample_db(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_atomic_json_roundtrip(self) -> None:
        target = self.tmp_dir / "nested" / "sample.json"
        contracts.atomic_write_json(target, {"ok": True, "score": 8.5})
        self.assertEqual(contracts.load_json_safe(target), {"ok": True, "score": 8.5})
        self.assertFalse(target.with_name("sample.json.tmp").exists())

    def test_analytics_and_scout_guardrails(self) -> None:
        prof = agent_analytics.analyze_funnel(db_path=self.db_path, use_llm=False)
        self.assertEqual(prof.total_applied, 1)
        self.assertEqual(prof.total_responses, 1)
        self.assertEqual(prof.response_rate_pct, 100.0)
        self.assertEqual(prof.interviews_and_positive, 1)

        scouted = agent_scout.scout_jobs(db_path=self.db_path, strategy_profile=prof.model_dump(), limit=10)
        companies = {j.company for j in scouted}
        self.assertEqual(companies, {"AcmePay", "ScaleUp"})

    def test_critic_hard_checks_catch_placeholders_and_unverified_metrics(self) -> None:
        job = contracts.ScoutedJob(
            rowid=1,
            url="https://jobs.lever.co/acme/1",
            application_url="https://jobs.lever.co/acme/1",
            title="Backend Engineer",
            company="AcmePay",
            location="Bengaluru, India",
            matched_skills=["Java", "Go", "Kafka"],
            description_excerpt="1-3 years experience in Java and Go.",
        )
        bad_draft = contracts.ApplicationPackDraft(
            rowid=1,
            company="AcmePay",
            title="Backend Engineer",
            location="Bengaluru, India",
            target_url="https://jobs.lever.co/acme/1",
            pitch_summary="Hi [COMPANY], I boosted system revenue by 77% in 2 weeks using Rust microservices and cloud native stuff across our team and platform.",
            draft_subject="Role at [COMPANY]",
            draft_email_body="Short",
            linkedin_dm_draft="Hi",
        )
        failures = agent_critic.run_hard_checks(
            bad_draft,
            job,
            verified_resume_text="95% reduction, 40% fewer DB lookups, 35% GPU memory, 60 percent on-call.",
        )
        joined = " | ".join(failures).lower()
        self.assertIn("placeholder", joined)
        self.assertIn("77%", joined)
        self.assertIn("word count", joined)

    def test_end_to_end_deterministic_prepare_and_hitl_gate(self) -> None:
        strat_file = self.tmp_dir / "strategy.json"
        scout_file = self.tmp_dir / "scout.json"
        draft_file = self.tmp_dir / "drafts.json"
        packs_file = self.tmp_dir / "packs.json"
        fb_file = self.tmp_dir / "feedback.json"
        opt_file = self.tmp_dir / "optimized.json"
        apply_file = self.tmp_dir / "apply.json"

        agent_analytics.run_analytics_agent(output_path=strat_file, db_path=self.db_path, use_llm=False)
        scouted = agent_scout.run_scout_agent(
            strategy_path=strat_file, output_path=scout_file, db_path=self.db_path, limit=5
        )
        self.assertEqual(len(scouted), 2)

        packs = agent_crafter.run_crafter_agent(
            scouted_path=scout_file,
            strategy_path=strat_file,
            draft_output_path=draft_file,
            final_output_path=packs_file,
            db_path=self.db_path,
            limit=2,
            use_llm=False,
        )
        self.assertEqual(len(packs), 2)
        self.assertTrue(all(p.critic.passed for p in packs))

        optimized = agent_outreach_optimizer.run_outreach_pipeline(
            packs_path=packs_file,
            feedback_path=fb_file,
            output_path=opt_file,
            db_path=self.db_path,
            use_llm=False,
        )
        self.assertEqual(len(optimized), 2)

        # HITL gate: nothing approved yet -> MUST process 0 items!
        launched: list[int] = []

        def fake_launch(item: dict) -> dict:
            launched.append(int(item["job_rowid"]))
            return {"status": "prefilled"}

        res_none = agent_applier.run_applier_agent(
            db_path=self.db_path,
            output_path=apply_file,
            require_approval=True,
            launcher_fn=fake_launch,
        )
        self.assertEqual(res_none["processed"], 0)
        self.assertEqual(launched, [])

        # Approve both items -> portal launches via fake_launch, community goes to needs_review!
        portal_id = next(j.rowid for j in scouted if not j.is_referral_community)
        comm_id = next(j.rowid for j in scouted if j.is_referral_community)
        conn = lifecycle_db.get_lifecycle_connection(self.db_path)
        lifecycle_db.set_hitl_status(conn, portal_id, "approved")
        lifecycle_db.set_hitl_status(conn, comm_id, "approved")
        conn.close()

        res_run = agent_applier.run_applier_agent(
            db_path=self.db_path,
            output_path=apply_file,
            require_approval=True,
            launcher_fn=fake_launch,
        )
        self.assertEqual(res_run["processed"], 2)
        self.assertEqual(launched, [portal_id])
        self.assertFalse(res_run["auto_submit"])

        conn = lifecycle_db.get_lifecycle_connection(self.db_path)
        portal_state = conn.execute("SELECT state FROM agent_job_lifecycle WHERE job_rowid=?", (portal_id,)).fetchone()[0]
        comm_state = conn.execute("SELECT state FROM agent_job_lifecycle WHERE job_rowid=?", (comm_id,)).fetchone()[0]
        self.assertEqual(portal_state, "prefilled")
        self.assertEqual(comm_state, "needs_review")
        self.assertTrue(lifecycle_db.mark_lifecycle_applied(conn, portal_id))
        main_status = conn.execute("SELECT apply_status FROM jobs WHERE rowid=?", (portal_id,)).fetchone()[0]
        self.assertEqual(main_status, "applied")
        conn.close()

    def test_orchestrator_pid_lock_prevents_overlap_and_clears_stale(self) -> None:
        lock_file = self.tmp_dir / "pipeline.lock"
        # Live PID (current process) -> must raise RuntimeError
        import os
        lock_file.write_text(f"pid={os.getpid()} started=2026-12-19T00:00:00+00:00", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            with orchestrator.PipelineLock(path=lock_file):
                pass
        # Dead PID -> must reclaim lock cleanly and remove on exit
        lock_file.write_text("pid=9999999 started=2026-12-19T00:00:00+00:00", encoding="utf-8")
        with orchestrator.PipelineLock(path=lock_file):
            self.assertTrue(lock_file.exists())
        self.assertFalse(lock_file.exists())

    def test_simple_search_auto_cooldown_and_source_isolation(self) -> None:
        state_file = self.tmp_dir / "search_state.json"
        with patch.object(simple_search, "SEARCH_STATE_FILE", state_file), \
             patch.object(simple_search, "_LIVE_STATE", None):
            calls: list[str] = []

            def fake_runner(src: str, hours: int) -> dict:
                calls.append(src)
                if src == "indeed":
                    raise RuntimeError("timeout")
                return {"found": 5, "new": 2}

            ok, _ = simple_search.start_search_run(
                trigger="manual",
                sources=["ats", "indeed"],
                source_runner=fake_runner,
                blocking=True,
            )
            self.assertTrue(ok)
            self.assertEqual(calls, ["ats", "indeed"])
            st = simple_search.get_search_state()
            self.assertEqual(st["source_results"]["ats"]["status"], "ok")
            self.assertEqual(st["source_results"]["indeed"]["status"], "error")
            self.assertEqual(st["total_found"], 5)
            self.assertEqual(st["total_new"], 2)

            # Immediately after a run, auto-search MUST respect cooldown and skip
            auto = simple_search.maybe_trigger_auto_search()
            self.assertFalse(auto["triggered"])

    def test_ui_server_endpoints(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.SimpleJobHelperHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(ui_server, "DB_PATH", self.db_path):
                html = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode("utf-8")
                self.assertIn("ApplyPilot — Recent Jobs (Last 7 Days)", html)
                self.assertNotIn("window.open(", html)

                jobs_resp = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs?limit=20").read().decode("utf-8"))
                self.assertGreaterEqual(jobs_resp["summary"]["total_jobs"], 1)
                self.assertTrue(all(j["url"].startswith("http") for j in jobs_resp["jobs"]))

                status = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/search/status").read().decode("utf-8"))
                self.assertIn("source_results", status)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
