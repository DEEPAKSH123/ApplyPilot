"""Gemini Application & Screening Copilot for Deepak S H.

Answers questions asked in job application forms, screening questionnaires,
behavioral prompts, and technical/culture-fit assessments.

Grounding sources:
1. Canonical Candidate Master Profile (data/candidate_master.json via applypilot.candidate_profile) - verified metrics, skills depth, explicit limitations
2. Curated company cheatsheets (interview_cheatsheet.py) - target company challenges
3. Never claims unconfirmed conceptual patterns or disallowed technologies as shipped at Meesho.

Tone:
- Human, personal, and authentic (first-person 'I')
- Concrete metrics & real scale challenges rather than generic buzzwords
- Respects constraints: concise form inputs, paragraph answers, or bulleted breakdown as requested
"""

import json
import logging
import os
import re
from typing import Any

from applypilot.candidate_profile import (
    build_candidate_grounding_prompt,
    format_ctc_range_lpa,
    get_notice_period_text,
    load_candidate_master,
)
from applypilot.config import APP_DIR
from applypilot.enrichment.interview_cheatsheet import CURATED_COMPANY_CHEATSHEETS
from applypilot.llm import LLMClient

log = logging.getLogger(__name__)


def _build_system_prompt() -> str:
    grounding = build_candidate_grounding_prompt(include_concepts=True)
    return f"""You are the personal AI Application & Screening Copilot for Deepak S H.
Your purpose is to answer job application screening questions, written assessments, and behavioral/culture-fit prompts.
You speak in Deepak's authentic, first-person voice ('I', 'my').

==================== CANDIDATE GROUND TRUTH ====================
{grounding}

==================== VERIFIED MEESHO STORIES ====================
1. Financial Reconciliation Platform (Scale & Idempotency):
   - Re-architected financial reconciliation using Go goroutines for concurrent execution across payment gateways and lending partners, reducing execution time from 50-60 hours to 2-3 hours (~95% reduction).
   - Designed adaptive Requests Per Second (RPS) control to respect partner rate limits and prevent throttling.
   - Built scheduler-driven Kafka workflows with idempotent consumers for booking, payment, and settlement events; BigQuery queries and Grafana dashboards for monitoring.
   - Introduced automated fixes (autofixes) for reconciliation exceptions.

2. Pay Later (BNPL) & Lending Onboarding Platform (High Throughput & Low Latency):
   - Built BNPL and EMI lending backend services supporting 150K+ orders per day across multiple lending partners (Java, Spring Boot, Redis, Kafka, MySQL).
   - Implemented rate limiting and circuit breakers for downstream service calls.
   - Optimized onboarding APIs using Redis caching and database query tuning, reducing database lookups by 40% while meeting a 300 ms response-time SLA.
   - Contributed to an AI-powered customer support chatbot reducing up to 60% of manual on-call effort.
   - During internship: Pay Later homepage APIs (~1,000 RPS), streaming APIs for dunning-letter delivery, GCP Cloud Storage -> Cloud Functions -> Kafka risk file ingestion pipeline.

3. Personal Dimension:
   - Music production, playing piano, Carnatic vocal music, and playing badminton.

==================== CRITICAL RESPONSE INSTRUCTIONS ====================
1. Write in FIRST-PERSON ("I", "my work at Meesho").
2. Sound HUMAN, grounded, and concrete — zero corporate fluff or buzzwords.
3. NEVER claim technologies from LIMITATIONS / NOT USED IN PRODUCTION, and do NOT claim conceptual-study topics (like Redlock or transactional outbox) were shipped in production at Meesho unless explicitly confirmed by Deepak.
4. Keep metrics exact: 150K+ orders per day, 50-60h -> 2-3h (~95%), ~1,000 RPS, 40% DB lookup reduction (300 ms SLA), up to 60% on-call reduction.
5. Output format: provide clearly labeled Quick/Direct Answer (1-3 sentences) and Detailed/Expanded Answer (1-2 structured paragraphs).
"""


SYSTEM_PROMPT = _build_system_prompt()



QA_MEMORY_FILE = APP_DIR / "data" / "qa_memory.json"

def _get_qa_memory() -> dict:
    if QA_MEMORY_FILE.exists():
        try:
            return json.loads(QA_MEMORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}

def _save_qa_memory(data: dict) -> None:
    try:
        QA_MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        QA_MEMORY_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as e:
        log.warning("Could not save qa_memory.json: %s", e)

def _build_default_qa_patterns() -> dict[str, str]:
    master = load_candidate_master()
    notice = get_notice_period_text(master)
    ctc = format_ctc_range_lpa(master)
    exp_label = (master.get("experience_summary") or {}).get("total_years_label", "~2 years total (1.3 yrs FT + 6 mos intern)")
    return {
        r"notice\s*period": f"{notice}",
        r"expected\s*ctc": f"{ctc} (open to discussion based on role and total package)",
        r"current\s*location": "Bengaluru, India",
        r"preferred\s*location": "Bengaluru, Pune, Hyderabad, or Remote India",
        r"years\s*of\s*experience|yoe": exp_label,
        r"willing\s*to\s*relocate": "Yes, open to Bengaluru, Pune, Hyderabad, or Remote roles",
        r"work\s*authorization": "Authorized to work in India (Citizen); no sponsorship required for India/remote roles",
    }


DEFAULT_QA_PATTERNS = _build_default_qa_patterns()

def answer_screening_question(
    question: str,
    company: str = "",
    role_title: str = "",
    job_description: str = "",
    tone: str = "conversational_professional"
) -> dict[str, Any]:
    """Generate a highly personalized, human answer to any application form question using Gemini."""
    if not question or not question.strip():
        return {"status": "error", "message": "Question is required."}

    q_clean = question.strip().lower()
    mem = _get_qa_memory()
    # Check exact cached questions
    if q_clean in mem:
        return {"status": "ok", "answer": mem[q_clean], "source": "qa_memory_cache", "model": "local_0ms"}

    # Check common regex patterns
    for pat, ans in DEFAULT_QA_PATTERNS.items():
        if re.search(pat, q_clean):
            return {"status": "ok", "answer": ans, "source": "qa_memory_heuristic", "model": "local_0ms"}

    # Enrich with curated company cheat sheet if available
    company_context = ""
    comp_key = (company or "").lower().strip()
    for k, v in CURATED_COMPANY_CHEATSHEETS.items():
        if k in comp_key or comp_key in k:
            company_context = f"\nCompany Context ({v['company']}):\n- Domain: {v.get('domain')}\n- Stack: {v.get('primary_stack')}\n- Key Challenges: {', '.join(v.get('engineering_challenges', []))}\n- Meesho Alignment: {v.get('meesho_story_alignment', '')}"
            break

    user_prompt = f"""Target Company: {company or 'Tech Employer'}
Target Role: {role_title or 'Backend Engineer / SDE-I'}
{company_context}

Additional Job Context / Excerpt:
{job_description[:600] if job_description else 'N/A'}

==================================================
APPLICATION / SCREENING QUESTION TO ANSWER:
"{question.strip()}"
==================================================

Please provide an authentic, high-impact answer that Deepak can paste into the application form.
Include:
1. Quick/Direct Answer (1-3 sentences, ideal for short text fields or screening boxes)
2. Detailed/Expanded Answer (1-2 structured paragraphs, ideal for behavioral or 'Tell us why' essay questions)
"""

    try:
        from applypilot.config import load_env
        load_env()
        from applypilot.llm import LLMClient, _detect_provider
        base_url, model_name, api_key = _detect_provider()
        client = LLMClient(base_url, model_name, api_key)
        answer_text = client.chat(
            messages=[
                {"role": "system", "content": _build_system_prompt()},
                {"role": "user", "content": user_prompt}
            ],
            temperature=0.4
        )
        return {
            "status": "ok",
            "question": question,
            "company": company,
            "role_title": role_title,
            "answer": answer_text
        }
    except Exception as e:
        log.exception("Error answering screening question via LLMClient")
        # Graceful fallback heuristic
        fallback = _heuristic_fallback_answer(question, company, role_title)
        return {
            "status": "fallback",
            "question": question,
            "company": company,
            "role_title": role_title,
            "answer": fallback,
            "error": str(e)
        }


def _heuristic_fallback_answer(question: str, company: str, role_title: str) -> str:
    """Smart offline rule-based fallback reading strictly from candidate_master.json."""
    q_lower = question.lower()
    comp = company or "your team"
    master = load_candidate_master()
    notice = get_notice_period_text(master)
    ctc = format_ctc_range_lpa(master)
    exp_label = (master.get("experience_summary") or {}).get("total_years_label", "~2 years total")

    if any(k in q_lower for k in ("why", "interest", "apply", "attracted")):
        return (
            f"**Quick Answer:**\n"
            f"I am an SDE-I Backend Engineer at Meesho building financial reconciliation and Pay Later lending platforms using Go, Java, Spring Boot, Kafka, and Redis. I'm excited about {comp} because the engineering challenges align directly with my experience in event-driven systems, adaptive rate control, and low-latency APIs.\n\n"
            f"**Detailed Answer:**\n"
            f"At Meesho, I worked on BNPL and EMI lending backend services supporting 150K+ orders per day and re-architected financial reconciliation with Go goroutines and adaptive RPS control, cutting execution time from 50-60 hours to 2-3 hours (~95% reduction). I also cut onboarding database lookups by 40% while meeting a 300 ms SLA. I'd love to bring that same ownership and backend focus to {comp}."
        )

    if any(k in q_lower for k in ("experience", "yoe", "years")):
        return (
            f"**Quick Answer:**\n"
            f"I have {exp_label}, working primarily with Go, Java, Spring Boot, Apache Kafka, Redis, and MySQL."
        )

    if any(k in q_lower for k in ("notice", "available", "start")):
        return f"**Quick Answer:**\nMy notice period is {notice}."

    if any(k in q_lower for k in ("salary", "ctc", "compensation")):
        return (
            f"**Quick Answer:**\n"
            f"I am targeting {ctc}, flexible depending on role scope, equity, and total compensation."
        )

    if any(k in q_lower for k in ("work auth", "authorized", "visa", "sponsorship")):
        return (
            "**Quick Answer:**\n"
            "I am an Indian Citizen and legally authorized to work in India. I do not require visa sponsorship for India or worldwide-remote roles."
        )

    return (
        "**Quick Answer:**\n"
        "I'm an SDE-I Backend Engineer at Meesho (RVCE CSE '25, 8.92 CGPA) building distributed backend systems with Go, Java, Spring Boot, Kafka, Redis, and MySQL. My work spans financial reconciliation (~95% faster via Go goroutines + adaptive RPS) and Pay Later lending (150K+ orders/day, 40% fewer DB lookups at a 300 ms SLA)."
    )
