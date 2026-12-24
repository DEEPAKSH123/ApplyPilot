"""Canonical Candidate Master Profile loader & grounding guardrails.

Reads `data/candidate_master.json` as the single source of truth so resume tailoring,
screening copilot, fit scoring, and interview prep packs never drift or exaggerate.
Never loads plaintext passwords.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from applypilot.config import APP_DIR, PROFILE_PATH

CANDIDATE_MASTER_PATH = APP_DIR / "candidate_master.json"

DEFAULT_LIMITATIONS = [
    "AWS", "Azure", "PostgreSQL", "MongoDB", "Cassandra", "HBase", "Aerospike",
    "DynamoDB", "Hibernate", "JPA", "RabbitMQ", "Kubernetes", "Terraform",
    "Maven", "Gradle", "JUnit", "CI/CD", "React", "Angular", "Node.js",
    "Android", "iOS", "Flutter", "Ruby", "PHP", "C++",
]


def load_candidate_master(path: Path | None = None) -> dict[str, Any]:
    """Load `candidate_master.json`, falling back minimally to `profile.json`."""
    target = path or CANDIDATE_MASTER_PATH
    if target.is_file():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass

    # Safe minimal fallback without exposing any password field
    prof: dict[str, Any] = {}
    if PROFILE_PATH.is_file():
        try:
            prof = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
        except Exception:
            prof = {}
    personal = {k: v for k, v in (prof.get("personal") or {}).items() if k.lower() != "password"}
    comp = prof.get("compensation") or {}
    exp = prof.get("experience") or {}
    return {
        "identity": {
            "full_name": personal.get("full_name", "Deepak S H"),
            "email": personal.get("email", "deepakshkarkala@gmail.com"),
            "location": f"{personal.get('city', 'Bengaluru')}, India",
        },
        "experience_summary": {
            "current_title": exp.get("current_title", "SDE I - Backend"),
            "current_company": exp.get("current_company", "Meesho"),
            "total_years_label": exp.get("years_of_experience_breakdown", "~2 years total"),
            "max_years_to_claim": 2,
        },
        "preferences": {
            "notice_period": {"value": (prof.get("availability") or {}).get("earliest_start_date", "30 days standard")},
            "compensation_inr": {
                "min_acceptable": int(comp.get("salary_range_min") or 1800000),
                "target": int(comp.get("salary_expectation") or 2400000),
                "max_range": int(comp.get("salary_range_max") or 3000000),
            },
        },
        "limitations_not_done": list(DEFAULT_LIMITATIONS),
        "skills_by_depth": {},
        "verified_metrics": [],
    }


def get_limitations_denylist(master: dict[str, Any] | None = None) -> list[str]:
    m = master or load_candidate_master()
    items = m.get("limitations_not_done") or DEFAULT_LIMITATIONS
    return [str(x).strip() for x in items if str(x).strip()]


def find_disallowed_skills(text: str, master: dict[str, Any] | None = None) -> list[str]:
    """Return any disallowed/unverified technologies mentioned in `text` (word-boundary safe)."""
    if not text:
        return []
    hits: list[str] = []
    for tok in get_limitations_denylist(master):
        low = tok.lower()
        if low == "c++":
            pat = r"(?<![A-Za-z0-9])c\+\+(?![A-Za-z0-9])"
        elif low == "ci/cd":
            pat = r"(?<![A-Za-z0-9])ci\s*/\s*cd(?![A-Za-z0-9])"
        elif low == "node.js":
            pat = r"(?<![A-Za-z0-9])node(?:\.js|js)(?![A-Za-z0-9])"
        else:
            pat = rf"\b{re.escape(low)}\b"
        if re.search(pat, text, re.I):
            hits.append(tok)
    return hits


def format_ctc_range_lpa(master: dict[str, Any] | None = None) -> str:
    m = master or load_candidate_master()
    comp = (m.get("preferences") or {}).get("compensation_inr") or {}
    lo = round(int(comp.get("min_acceptable") or 1800000) / 100000)
    tgt = round(int(comp.get("target") or 2400000) / 100000)
    hi = round(int(comp.get("max_range") or 3000000) / 100000)
    return f"{lo}-{hi} LPA (target {tgt} LPA)"


def get_notice_period_text(master: dict[str, Any] | None = None) -> str:
    m = master or load_candidate_master()
    np = (m.get("preferences") or {}).get("notice_period") or {}
    if isinstance(np, dict):
        return str(np.get("value") or "30 days standard at Meesho")
    return str(np or "30 days standard at Meesho")


def build_candidate_grounding_prompt(*, include_concepts: bool = True) -> str:
    """Build a crisp, truthful, reusable grounding block for LLM prompts."""
    m = load_candidate_master()
    ident = m.get("identity") or {}
    exp = m.get("experience_summary") or {}
    edu = m.get("education") or {}
    sbd = m.get("skills_by_depth") or {}
    metrics = m.get("verified_metrics") or []
    limits = get_limitations_denylist(m)

    lines = [
        f"• Name: {ident.get('full_name', 'Deepak S H')}",
        f"• Current Role: {exp.get('current_title', 'SDE I - Backend')} at {exp.get('current_company', 'Meesho')}",
        f"• Experience: {exp.get('total_years_label', '~2 years total')} (NEVER claim 3+, 4+, or 5+ years)",
        f"• Education: {edu.get('institution', 'RV College of Engineering')} - {edu.get('degree', 'B.E. CSE')} ({edu.get('period', '2021-2025')}, CGPA {edu.get('cgpa', '8.92/10')})",
        f"• Location & Auth: {ident.get('location', 'Bengaluru, India')} | Indian Citizen, no sponsorship needed for India/remote",
        f"• Notice Period: {get_notice_period_text(m)}",
        f"• Compensation Target: {format_ctc_range_lpa(m)} (confirm with candidate before final quote)",
        "",
        "VERIFIED METRICS (exact mappings — NEVER swap or change numbers):",
    ]
    for vm in metrics:
        lines.append(f"  - {vm.get('metric')}: {vm.get('context')}")

    if sbd.get("production_primary"):
        lines.append(f"\nPRODUCTION PRIMARY SKILLS: {', '.join(sbd['production_primary'])}")
    if sbd.get("production_secondary"):
        lines.append(f"PRODUCTION SECONDARY SKILLS: {', '.join(sbd['production_secondary'])}")
    if sbd.get("project_only"):
        lines.append(f"PROJECT-ONLY SKILLS (not daily Meesho stack): {', '.join(sbd['project_only'])}")
    if include_concepts and sbd.get("conceptual_study_only_needs_confirmation"):
        lines.append(
            "CONCEPTUAL / INTERVIEW STUDY TOPICS (do NOT claim shipped in production at Meesho unless confirmed): "
            + ", ".join(sbd["conceptual_study_only_needs_confirmation"])
        )
    lines.append(
        "\nLIMITATIONS / TECHNOLOGIES NOT USED IN PRODUCTION (NEVER claim experience in these): "
        + ", ".join(limits)
    )
    return "\n".join(lines)
