"""Deterministic tests for the Job Search Copilot human-experience upgrades."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from applypilot import candidate_profile
from applypilot.apply import screening_copilot
from applypilot.enrichment import interview_prep_pack
from applypilot.export import gsheets_sync
from applypilot.multi_agent import auto_pipeline


def _seed_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE jobs (
            url TEXT PRIMARY KEY,
            application_url TEXT,
            title TEXT,
            salary TEXT,
            site TEXT,
            location TEXT,
            strategy TEXT,
            discovered_at TEXT,
            date_posted TEXT,
            fit_score INTEGER,
            score_reasoning TEXT,
            scored_at TEXT,
            required_skills TEXT,
            description TEXT,
            full_description TEXT,
            detail_scraped_at TEXT,
            tailored_resume_path TEXT,
            apply_status TEXT,
            applied_at TEXT,
            ignore_reason TEXT,
            num_applicants INTEGER,
            referral_status TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE application_responses (
            company TEXT,
            role_title TEXT,
            category TEXT,
            sentiment TEXT,
            received_date TEXT,
            subject TEXT
        )
        """
    )
    rows = [
        # Already applied Cisco Software Engineer
        ("https://cisco.example/1", "https://cisco.example/1", "Software Engineer", "", "Cisco", "Bengaluru, India", "workday_api", "2026-12-20T00:00:00+00:00", "2026-12-20", 8, "", "", "", "Java Go", "Java Go backend microservices", "", None, "applied", "2026-12-21T00:00:00+00:00", None, 40, None),
        # Duplicate unapplied Cisco Software Engineer (different URL)
        ("https://linkedin.com/jobs/view/999", "https://linkedin.com/jobs/view/999", "Software Engineer", "", "Cisco", "Bengaluru, India", "linkedin_1h_incognito", "2026-12-24T00:00:00+00:00", None, 0, "", "", "", "Java", "Java backend role", "", None, None, None, None, 20, None),
        # Different role at Cisco (should stay active with prior_company_note!)
        ("https://cisco.example/2", "https://cisco.example/2", "Backend Engineer - Payments", "20-28 LPA", "Cisco", "Bengaluru, India", "workday_api", "2026-12-24T00:00:00+00:00", "2026-12-24", 0, "", "", "", "Go Kafka", "Build Go, Java, Spring Boot, Kafka, Redis, and MySQL payment reconciliation and settlement microservices. 1-3 years experience required.", "", None, None, None, None, 8, None),
        # Role already acknowledged via Gmail
        ("https://parspec.example/1", "https://parspec.example/1", "Software Engineer - 2 (Backend)", "", "Parspec", "Bengaluru, India", "linkedin_1h_incognito", "2026-12-24T00:00:00+00:00", None, 0, "", "", "", "Go", "Go backend", "", None, None, None, None, 10, None),
    ]
    conn.executemany(
        "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.execute(
        "INSERT INTO application_responses VALUES (?, ?, ?, ?, ?, ?)",
        ("Parspec", "Software Engineer - 2 (Backend)", "acknowledged", "neutral", "2026-12-22", "Application received"),
    )
    conn.commit()
    conn.close()


class CopilotUpgradeTests(unittest.TestCase):
    def test_candidate_master_and_denylist(self) -> None:
        master = candidate_profile.load_candidate_master()
        self.assertEqual(master["experience_summary"]["max_years_to_claim"], 2)
        self.assertNotIn("password", master.get("identity", {}))
        self.assertIn("150k+ orders per day", str(master).lower())
        hits = candidate_profile.find_disallowed_skills("Experience with JPA, Maven, JUnit, CI/CD, and AWS draws applause.")
        for expected in ("AWS", "JPA", "Maven", "JUnit", "CI/CD"):
            self.assertIn(expected, hits)
        self.assertEqual(candidate_profile.find_disallowed_skills("Built Go and Java services with Redis and MySQL."), [])

    def test_screening_copilot_uses_verified_metrics(self) -> None:
        ans = screening_copilot._heuristic_fallback_answer("Why do you want to join?", "Razorpay", "Backend Engineer")
        self.assertIn("150K+ orders per day", ans)
        self.assertNotRegex(ans, r"(?<!1)50K\+")
        self.assertNotIn("Immediate to 15 days", screening_copilot.DEFAULT_QA_PATTERNS[r"notice\s*period"])
        self.assertIn("30 days", screening_copilot.DEFAULT_QA_PATTERNS[r"notice\s*period"])

    def test_agency_and_off_target_exclusions(self) -> None:
        ok1, r1 = auto_pipeline.check_strict_guardrails(
            "Backend Golang Developer", "MyCareernet", "Bengaluru, India", "https://example.com/1"
        )
        self.assertFalse(ok1)
        self.assertIn("excluded_company", r1)

        ok2, r2 = auto_pipeline.check_strict_guardrails(
            "EDA Software Engineer - Analog Layout", "Quest Global", "Bengaluru, India", "https://example.com/2"
        )
        self.assertFalse(ok2)
        self.assertIn("banned_title", r2)

    def test_dedup_freshness_and_rubric(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            _seed_db(db)
            dup = auto_pipeline.mark_duplicate_applied_jobs(db)
            self.assertEqual(dup["deduped"], 2)  # Cisco dup + Parspec Gmail ack
            self.assertEqual(dup["company_notes"], 1)  # Cisco Payments stays with note

            rated = auto_pipeline.rate_unscored_jobs(db, use_llm=False)
            self.assertEqual(rated["rated"], 1)

            listing = auto_pipeline.list_pipeline_jobs(db)
            self.assertEqual(len(listing["jobs"]), 1)
            item = listing["jobs"][0]
            self.assertEqual(item["title"], "Backend Engineer - Payments")
            self.assertIn("Already applied", item["prior_company_note"])
            self.assertIsNotNone(item["rubric"])
            self.assertIn("Posted", item["freshness_label"])

            # Verify honest label when date_posted is missing
            lbl = auto_pipeline._format_freshness_label(None, "2026-12-24T00:00:00+00:00")
            self.assertIn("Post date unverified", lbl)

    def test_interview_prep_and_eight_tab_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            _seed_db(db)
            packs_dir = Path(td) / "packs"
            export_dir = Path(td) / "sheets"
            old_pd, old_ed = interview_prep_pack.INTERVIEW_PACKS_DIR, gsheets_sync.SHEETS_EXPORT_DIR
            try:
                interview_prep_pack.INTERVIEW_PACKS_DIR = packs_dir
                gsheets_sync.SHEETS_EXPORT_DIR = export_dir
                prep = interview_prep_pack.generate_interview_prep_pack(
                    "AcmeInsure",
                    "Backend Engineer",
                    industry="Insurance Tech",
                    jd_text="We use Go, Kafka, PostgreSQL, and AWS.",
                    use_llm=False,
                    db_path=db,
                )
                self.assertEqual(prep["status"], "ok")
                self.assertIn("PostgreSQL", prep["markdown"])
                self.assertIn("AWS", prep["markdown"])
                self.assertIn("150K+ orders/day", prep["markdown"])

                bundle = gsheets_sync.export_eight_tab_bundle(db_path=db)
                self.assertEqual(len(bundle["tabs"]), 8)
                self.assertEqual(bundle["tabs"]["Company_Research"]["rows"], 1)
                self.assertTrue((export_dir / "06_Resume_Versions.csv").is_file())
            finally:
                interview_prep_pack.INTERVIEW_PACKS_DIR = old_pd
                gsheets_sync.SHEETS_EXPORT_DIR = old_ed


if __name__ == "__main__":
    unittest.main()
