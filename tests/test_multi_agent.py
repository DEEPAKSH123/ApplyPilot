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
    accepted_followup,
    agent_analytics,
    agent_applier,
    agent_crafter,
    agent_critic,
    agent_outreach_critic,
    agent_outreach_optimizer,
    agent_scout,
    ats_mega_scanner,
    auto_pipeline,
    contracts,
    lifecycle_db,
    link_checker,
    orchestrator,
    simple_search,
    ui_server,
    yc_scanner,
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
            referral_status TEXT,
            ignore_reason TEXT,
            score_reasoning TEXT,
            scored_at TEXT,
            detail_scraped_at TEXT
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
        "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL, NULL)",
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

    def test_auto_pipeline_filter_prune_and_tracking(self) -> None:
        # Strict filter catches junk roles and non-India locations
        ok_good, _ = auto_pipeline.check_strict_guardrails(
            "Backend Engineer (Java/Go)", "AcmePay", "Bengaluru, India", "https://jobs.lever.co/acme/1", "1-3 yrs"
        )
        self.assertTrue(ok_good)
        for bad_t, bad_l in (
            ("Senior Sales Engineer", "Mumbai, India"),
            ("Associate Backend Engineer", "Remote, United Kingdom"),
            ("Site Reliability Engineer (1 to 3 Years)", "Pune, India"),
            ("Finance Systems Functional SME", "Bengaluru, India"),
            ("Software Engineer", "South Bend, Indiana"),
        ):
            ok_bad, _ = auto_pipeline.check_strict_guardrails(bad_t, "Corp", bad_l, "https://example.com/j")
            self.assertFalse(ok_bad, f"Expected reject for {bad_t} / {bad_l}")

        # Add an old unapplied row (> 7d) and an old applied row (> 7d)
        conn = auto_pipeline.get_db_conn(self.db_path)
        conn.execute(
            "INSERT INTO jobs (url, title, site, location, discovered_at, apply_status) VALUES (?, ?, ?, ?, ?, ?)",
            ("https://example.com/old_u", "Backend Engineer", "OldCo", "Bengaluru, India", "2026-11-01T00:00:00+00:00", None),
        )
        conn.execute(
            "INSERT INTO jobs (url, title, site, location, discovered_at, apply_status, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("https://example.com/old_a", "Backend Engineer", "AppCo", "Bengaluru, India", "2026-11-01T00:00:00+00:00", "applied", "2026-11-02T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO jobs (url, title, site, location, discovered_at, full_description) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "https://example.com/fresh_unrated",
                "Backend Engineer - Go/Java",
                "PayCo",
                "Bengaluru, India",
                "2026-12-20T01:00:00+00:00",
                "Build high-throughput distributed microservices in Go, Java, Spring Boot, Kafka, and Redis with MySQL. 1-3 years experience in backend payments.",
            ),
        )
        conn.commit()
        conn.close()

        deleted = auto_pipeline.prune_stale_jobs(self.db_path, max_age_days=7)
        self.assertEqual(deleted, 1)

        filt = auto_pipeline.apply_strict_filter(self.db_path, max_years=4)
        self.assertGreaterEqual(filt["filtered_out"], 3)
        self.assertGreaterEqual(filt["kept"], 1)

        rate_res = auto_pipeline.rate_unscored_jobs(self.db_path, limit=10, use_llm=False, pace_seconds=0)
        self.assertGreaterEqual(rate_res["rated"], 1)

        listing = auto_pipeline.list_pipeline_jobs(self.db_path, view="all", threshold=7)
        self.assertGreaterEqual(listing["summary"]["recent"], 1)
        first_id = listing["jobs"][0]["rowid"]
        self.assertTrue(auto_pipeline.update_referral_tracking(first_id, referral_status="dm_sent", referral_contact="Asha", db_path=self.db_path))
        self.assertTrue(auto_pipeline.update_apply_status(first_id, "applied", db_path=self.db_path))

        applied_listing = auto_pipeline.list_pipeline_jobs(self.db_path, view="applied", threshold=7)
        applied_ids = {j["rowid"] for j in applied_listing["jobs"]}
        self.assertIn(first_id, applied_ids)

    def test_accepted_followup_24d_matching_and_preserve_edits(self) -> None:
        self.assertEqual(accepted_followup.parse_connected_days_ago("Connected today"), 0)
        self.assertEqual(accepted_followup.parse_connected_days_ago("Connected 5 days ago"), 5)
        self.assertEqual(accepted_followup.parse_connected_days_ago("Connected 3 weeks ago"), 21)
        self.assertEqual(accepted_followup.parse_connected_days_ago("Connected 2 months ago"), 60)
        self.assertEqual(accepted_followup.extract_company_from_headline("SDE II @ AcmePay | Java | Kafka"), "AcmePay")
        self.assertEqual(accepted_followup.extract_company_from_headline("Backend Engineer at Razorpay"), "Razorpay")
        self.assertEqual(accepted_followup.extract_company_from_headline("Attended St. Francis College Bengaluru"), "")

        conn = accepted_followup.get_conn(self.db_path)
        raw = [
            {"name": "Riya Sharma", "href": "https://www.linkedin.com/in/riya-s", "occupation": "SDE II @ AcmePay | Java", "connectedTime": "Connected 4 days ago"},
            {"name": "Old Conn", "href": "https://www.linkedin.com/in/old-c", "occupation": "Engineer at Google", "connectedTime": "Connected 2 months ago"},
            {"name": "Arjun K", "href": "https://www.linkedin.com/in/arjun-k", "occupation": "Backend Engineer at Stripe", "connectedTime": "Connected 2 weeks ago"},
        ]
        stats = accepted_followup.save_accepted_connections(conn, raw, max_days=24, use_llm=False)
        self.assertEqual(stats["kept_within_days"], 2)
        self.assertEqual(stats["matched_open_jobs"], 1)  # AcmePay matches jobs row

        # User edits message & marks DM Sent -> re-sync MUST preserve both!
        accepted_followup.update_accepted_followup(
            "https://www.linkedin.com/in/riya-s",
            msg_status="sent",
            personalized_msg="Custom edited message to Riya",
            db_path=self.db_path,
        )
        accepted_followup.save_accepted_connections(conn, raw, max_days=24, use_llm=False)
        listing = accepted_followup.list_accepted_connections(self.db_path, max_days=24)
        self.assertEqual(listing["summary"]["total"], 2)
        riya = next(x for x in listing["items"] if x["person_name"] == "Riya Sharma")
        self.assertEqual(riya["msg_status"], "sent")
        self.assertEqual(riya["personalized_msg"], "Custom edited message to Riya")
        self.assertEqual(riya["matched_job_title"], "Backend Engineer (Java/Go)")
        conn.close()

    def test_mega_ats_selection_and_link_checker_warm_match(self) -> None:
        import time
        boards = [
            {"ats": "greenhouse", "slug": "deadco", "company_name": "DeadCo", "open_jobs": "50"},
            {"ats": "ashby", "slug": "razorpay", "company_name": "Razorpay", "open_jobs": "10"},
            {"ats": "greenhouse", "slug": "bigactive", "company_name": "BigActive", "open_jobs": "100"},
        ]
        health = {
            "greenhouse:deadco": {"status": "dead_404", "ts": time.time(), "matches": 0},
            "greenhouse:bigactive": {"status": "active_match", "ts": time.time(), "matches": 3},
        }
        picked = ats_mega_scanner._select_boards(boards, health, max_boards=10)
        picked_slugs = [p["slug"] for p in picked]
        self.assertNotIn("deadco", picked_slugs)
        self.assertEqual(picked_slugs[0], "bigactive")
        self.assertIn("razorpay", picked_slugs)

        # Seed a warm accepted connection at Stripe
        acc = accepted_followup.get_conn(self.db_path)
        accepted_followup.save_accepted_connections(
            acc,
            [{"name": "Nitish K", "href": "https://www.linkedin.com/in/nitish-k", "occupation": "SWE at Stripe", "connectedTime": "Connected 2 days ago"}],
            max_days=24,
            use_llm=False,
        )
        acc.close()

        with patch.object(
            link_checker,
            "_fetch_structured_meta",
            return_value={"title": "Backend Engineer (Go/Java)", "company": "Stripe", "location": "Bengaluru, India", "full_description": ""},
        ):
            res = link_checker.check_job_link(
                "https://boards.greenhouse.io/stripe/jobs/99999",
                pasted_jd="Build distributed Go, Java, Spring Boot, Kafka, Redis microservices for payments. 1-3 years experience.",
                threshold=7,
                auto_tailor=False,
                use_llm=False,
                db_path=self.db_path,
            )
        self.assertEqual(res["status"], "ok")
        self.assertGreaterEqual(res["fit_score"], 7)
        self.assertEqual(len(res["warm_connections"]), 1)
        self.assertEqual(res["warm_connections"][0]["person_name"], "Nitish K")

    def test_yc_scanner_filters_meesho_sorts_batches_and_preserves_notes(self) -> None:
        self.assertFalse(yc_scanner.is_india_yc_company({"name": "Meesho", "all_locations": "Bengaluru, India"}))
        self.assertTrue(yc_scanner.is_india_yc_company({"name": "Cardboard", "all_locations": "Bengaluru, KA, India"}))
        self.assertFalse(yc_scanner.is_india_yc_company({"name": "USCo", "all_locations": "San Francisco, CA, USA"}))
        self.assertGreater(yc_scanner._parse_batch_sort("Winter 2026"), yc_scanner._parse_batch_sort("Summer 2025"))

        sample_cos = [
            {"slug": "cardboard", "name": "Cardboard", "batch": "Winter 2026", "all_locations": "Bengaluru, India", "one_liner": "AI video editor", "website": "https://cardboard.ai", "team_size": 12},
            {"slug": "olderco", "name": "OlderCo", "batch": "Summer 2021", "all_locations": "Pune, India", "one_liner": "Fintech API", "website": "https://older.io", "team_size": 40},
        ]
        conn = yc_scanner.get_db_conn(self.db_path)
        yc_scanner.save_yc_companies(conn, sample_cos, {})
        yc_scanner.update_yc_outreach("cardboard", outreach_status="emailed", notes="founder@cardboard.ai", db_path=self.db_path)
        # Re-sync must preserve status & notes
        yc_scanner.save_yc_companies(conn, sample_cos, {})
        conn.close()

        listing = yc_scanner.list_yc_companies(self.db_path)
        self.assertEqual(listing["summary"]["total"], 2)
        self.assertEqual(listing["items"][0]["name"], "Cardboard")
        self.assertEqual(listing["items"][0]["outreach_status"], "emailed")
        self.assertEqual(listing["items"][0]["notes"], "founder@cardboard.ai")
        self.assertIn("Meesho", listing["items"][0]["cold_email_body"])

    def test_jit_tailor_preserves_tex_template_and_blocks_fake_skills(self) -> None:
        from applypilot.scoring import jit_tailor
        from pathlib import Path

        filtered = jit_tailor._filter_allowed_skills("Java, RabbitMQ, AWS, Go, Hibernate", "languages")
        self.assertTrue(filtered.startswith("Java, Go"))
        self.assertNotIn("RabbitMQ", filtered)
        self.assertNotIn("AWS", filtered)
        self.assertIn("Python", filtered)
        self.assertIn("SQL", filtered)

        base_tex = Path(r"D:\ApplyPilot_Workspace\data\resume.tex")
        if base_tex.is_file():
            raw = base_tex.read_text(encoding="utf-8")
            edits = jit_tailor._MinimalTexEdits(
                header_role_title="Backend Engineer - Go & Java",
                profile_summary="Backend Engineer at Meesho with two years of experience reducing reconciliation time by 95%.",
                languages="Go, Java, Python, SQL",
                backend="Spring Boot, REST APIs, Microservices, Distributed Systems, Concurrency, Goroutines",
                messaging_and_caching="Apache Kafka, Redis, Event-Driven Architecture, Asynchronous Processing",
                databases_and_cloud="MySQL, BigQuery, GCP, Google Cloud Storage, Cloud Functions",
                tools_and_concepts="Docker, Git, Metabase, Grafana, API Optimization, Query Optimization, Rate Limiting, Circuit Breakers, Fault Tolerance, Idempotency",
            )
            out = jit_tailor.apply_minimal_tex_edits(raw, edits, jd_text="Go, Kafka, BigQuery, MySQL, Circuit Breakers, Idempotency")
            self.assertIn(r"\documentclass[letterpaper,10pt]{article}", out)
            self.assertIn(r"Backend Engineer - Go \& Java", out)
            self.assertIn(r"\textbf{95\%}", out)
            self.assertIn("RV College of Engineering", out)
            self.assertIn(r"\textbf{Keywords:} Circuit Breakers", out)
            # Stable sort puts JD matches (Kafka, MySQL) first without duplicating header stack
            self.assertIn("Kafka, MySQL, Java", out)
            self.assertIn(r"\textbf{Keywords:} Idempotency", out)
            self.assertIn(r"\DisableLigatures", out)
            self.assertIn(r"reducing up to \textbf{60\%}", out)
            self.assertNotIn("Kubernetes", out)

    def test_seed_funding_scanner_and_noise_filter(self) -> None:
        from applypilot.multi_agent import seed_funding_scanner

        self.assertTrue(accepted_followup.is_likely_student_or_noise("B.E. CSE Student at RVCE", "RVCE"))
        self.assertTrue(accepted_followup.is_likely_student_or_noise("Volunteer", "GDG On Campus R V University"))
        self.assertTrue(accepted_followup.is_likely_student_or_noise("", ""))
        self.assertFalse(accepted_followup.is_likely_student_or_noise("SDE II @ Stripe | Java | Kafka", "Stripe"))

        # Noise vs real seed raise
        self.assertIsNone(seed_funding_scanner._heuristic_extract("Acme VC closes $200M fund for India startups", ""))
        self.assertIsNone(seed_funding_scanner._heuristic_extract("BigCo raises $80M Series B round", ""))
        self.assertIsNone(seed_funding_scanner._heuristic_extract("Meesho raises $50M seed round", ""))
        parsed = seed_funding_scanner._heuristic_extract("PayNova raises $3.5M seed round to build instant B2B ledger APIs", "")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], "PayNova")
        self.assertEqual(parsed[1], "Seed")
        self.assertEqual(parsed[2], "$3.5M")

        conn = seed_funding_scanner.get_db_conn(self.db_path)
        stats = seed_funding_scanner.save_funding_leads(
            conn,
            [{"feed": "inc42", "title": "PayNova raises $3.5M seed round to build ledger APIs", "url": "https://example.com/p", "summary": "Fintech ledger", "published_at": "2026-12-23T10:00:00+00:00"}],
            use_llm=False,
        )
        self.assertEqual(stats["new_leads"], 1)
        seed_funding_scanner.update_funding_lead("paynova", outreach_status="sent", contact_email="cto@paynova.io", email_body="custom body", db_path=self.db_path)
        # Re-sync must preserve custom email body & sent status
        seed_funding_scanner.save_funding_leads(
            conn,
            [{"feed": "inc42", "title": "PayNova raises $3.5M seed round to build ledger APIs", "url": "https://example.com/p", "summary": "Fintech ledger", "published_at": "2026-12-23T10:00:00+00:00"}],
            use_llm=False,
        )
        listing = seed_funding_scanner.list_funding_leads(self.db_path)
        self.assertEqual(listing["summary"]["sent"], 1)
        self.assertEqual(listing["items"][0]["email_body"], "custom body")
        self.assertTrue(bool(listing["items"][0]["followup_due_at"]))
        self.assertIn("cto%40paynova.io", listing["items"][0]["gmail_compose_url"])
        conn.close()

    def test_tailor_page_helpers_and_guards(self) -> None:
        from applypilot.multi_agent import resume_tailor_page
        from applypilot.scoring import jit_tailor

        t, c = resume_tailor_page._heuristic_meta_from_jd("Company: Razorpay\nRole: Backend Engineer - Payments\nBuild Go services.")
        self.assertEqual(c, "Razorpay")
        self.assertEqual(t, "Backend Engineer - Payments")

        # Empty input -> clean error
        err = resume_tailor_page.generate_tailored_from_input(url="", pasted_jd="", use_llm=False)
        self.assertEqual(err["status"], "error")

        # Blocked URL without JD -> needs_jd
        with patch.object(
            resume_tailor_page,
            "_fetch_structured_meta",
            return_value={"title": "SWE", "company": "Stripe", "location": "India", "full_description": ""},
        ):
            blocked = resume_tailor_page.generate_tailored_from_input(url="https://stripe.com/careers/1", use_llm=False)
        self.assertEqual(blocked["status"], "needs_jd")
        self.assertEqual(blocked["company"], "Stripe")

        # Invalid edited .tex -> rejected safely
        bad_tex = jit_tailor.recompile_custom_tex("hello world", "TestCo", "SWE")
        self.assertEqual(bad_tex["status"], "error")

        # Path traversal attempt on load_saved_tailored -> rejected
        self.assertEqual(resume_tailor_page.load_saved_tailored("../../secret")["status"], "error")

    def test_ui_server_endpoints(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.AutoJobsUIHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(ui_server, "DB_PATH", self.db_path):
                tailor_html = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode("utf-8")
                self.assertIn("Tailored Resume Builder", tailor_html)
                self.assertIn("Copy PDF Path", tailor_html)
                self.assertIn("Edit .tex Text", tailor_html)
                self.assertNotIn("window.open(", tailor_html)

                recent = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/tailor/recent").read().decode("utf-8"))
                self.assertIn("items", recent)

                # Reject non-PDF query safely
                with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/tailor/pdf?name=resume.tex")
                self.assertEqual(ctx_err.exception.code, 400)

                html = urllib.request.urlopen(f"http://127.0.0.1:{port}/queue").read().decode("utf-8")
                self.assertIn("ApplyPilot — Today's Queue", html)
                self.assertIn("Applied &amp; Tracked", html)
                self.assertIn("LinkedIn Accepted (Last 24 Days)", html)
                self.assertIn("YC India Startups Hiring", html)
                self.assertIn("Seed &amp; Early Funding News", html)
                self.assertIn("Hide students/blank", html)
                self.assertIn("&le;10 App", html)
                self.assertNotIn("window.open(", html)

                fund_resp = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/funding").read().decode("utf-8"))
                self.assertIn("summary", fund_resp)

                status = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status").read().decode("utf-8"))
                self.assertIn("config", status)
                self.assertIn("schedule", status)

                jobs_resp = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs?view=all").read().decode("utf-8"))
                self.assertGreaterEqual(len(jobs_resp["jobs"]), 1)
                self.assertTrue(all(j["url"].startswith("http") for j in jobs_resp["jobs"]))
                jid = jobs_resp["jobs"][0]["rowid"]

                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/jobs/{jid}/referral",
                    data=json.dumps({"referral_status": "dm_sent", "referral_contact": "Kiran"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                self.assertTrue(json.loads(urllib.request.urlopen(req).read().decode("utf-8"))["ok"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
