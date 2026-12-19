"""Shared Pydantic contracts, atomic JSON I/O, and Gemini structured-call helpers.

Mirrors `D:\\Youtube agents\\metadata_contracts.py` so every agent communicates
through strict typed schemas and crash-safe `.tmp` + `os.replace()` JSON artifacts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field

from applypilot.config import APP_DIR, load_env

log = logging.getLogger(__name__)

MULTI_AGENT_DIR = APP_DIR / "multi_agent"
MULTI_AGENT_LOGS_DIR = MULTI_AGENT_DIR / "logs"

STRATEGY_PROFILE_FILE = MULTI_AGENT_DIR / "candidate_strategy_profile.json"
SCOUTED_CANDIDATES_FILE = MULTI_AGENT_DIR / "scouted_candidates.json"
DRAFT_PACKS_FILE = MULTI_AGENT_DIR / "draft_packs.json"
APPLICATION_PACKS_FILE = MULTI_AGENT_DIR / "application_packs.json"
OUTREACH_FEEDBACK_FILE = MULTI_AGENT_DIR / "outreach_feedback.json"
OPTIMIZED_OUTREACH_FILE = MULTI_AGENT_DIR / "optimized_outreach.json"
APPLY_RESULTS_FILE = MULTI_AGENT_DIR / "apply_run_results.json"
LAST_RUN_STATUS_FILE = MULTI_AGENT_LOGS_DIR / "last_run_status.json"
PIPELINE_LOCK_FILE = MULTI_AGENT_DIR / "pipeline.lock"

DEFAULT_FALLBACK_MODELS = ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.1-flash-lite")

TModel = TypeVar("TModel", bound=BaseModel)


def ensure_multi_agent_dirs() -> None:
    """Create runtime directories for multi-agent JSON artifacts and logs."""
    MULTI_AGENT_DIR.mkdir(parents=True, exist_ok=True)
    MULTI_AGENT_LOGS_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Agent 1: Funnel Analytics & Strategy Learning Profile
# ---------------------------------------------------------------------------

class SourceStat(BaseModel):
    source: str
    total_jobs: int = 0
    applied: int = 0
    responses: int = 0
    positive: int = 0
    rejections: int = 0
    response_rate_pct: float = 0.0


class CandidateLearningProfile(BaseModel):
    updated_at: str
    total_jobs_in_db: int = 0
    total_applied: int = 0
    total_responses: int = 0
    interviews_and_positive: int = 0
    active_oas: int = 0
    rejections: int = 0
    response_rate_pct: float = 0.0
    avg_turnaround_days: float | None = None
    top_stacks: list[str] = Field(default_factory=list)
    winning_sources: list[str] = Field(default_factory=list)
    avoid_sources: list[str] = Field(default_factory=list)
    winning_patterns: list[str] = Field(default_factory=list)
    avoid_patterns: list[str] = Field(default_factory=list)
    source_breakdown: list[SourceStat] = Field(default_factory=list)
    profile_counts: dict[str, int] = Field(default_factory=dict)
    strategy_takeaways: str = ""


# ---------------------------------------------------------------------------
# Agent 2: Fresh Job Scout
# ---------------------------------------------------------------------------

class ScoutedJob(BaseModel):
    rowid: int
    url: str
    application_url: str
    title: str
    company: str
    location: str
    site: str = ""
    strategy: str = ""
    matched_profile: str = "java_backend"
    bucket: str = "portal"
    fit_score: int = 0
    scout_score: float = 0.0
    num_applicants: int | None = None
    discovered_at: str = ""
    is_referral_community: bool = False
    has_tailored_resume: bool = False
    tailored_resume_path: str = ""
    cover_letter_path: str = ""
    matched_skills: list[str] = Field(default_factory=list)
    why_chosen: str = ""
    risk_flags: list[str] = Field(default_factory=list)
    description_excerpt: str = ""


# ---------------------------------------------------------------------------
# Agent 3: Application Pack Crafter
# ---------------------------------------------------------------------------

class ScreeningQA(BaseModel):
    question: str
    answer: str


class ApplicationPackDraft(BaseModel):
    rowid: int
    company: str
    title: str
    location: str
    matched_profile: str = "java_backend"
    bucket: str = "portal"
    target_url: str
    is_referral_community: bool = False
    resume_path: str = ""
    cover_letter_path: str = ""
    why_chosen: str = ""
    pitch_summary: str
    screening_answers: list[ScreeningQA] = Field(default_factory=list)
    draft_subject: str
    draft_email_body: str
    linkedin_dm_draft: str
    keyword_alignment: list[str] = Field(default_factory=list)
    factual_claims_used: list[str] = Field(default_factory=list)
    word_count: int = 0
    revision_attempt: int = 1


# ---------------------------------------------------------------------------
# Agent 4: Application Critic / Quality Gate
# ---------------------------------------------------------------------------

class PackCriticScores(BaseModel):
    role_fit: float = Field(ge=0.0, le=2.5)
    experience_alignment: float = Field(ge=0.0, le=2.5)
    tech_stack_match: float = Field(ge=0.0, le=2.0)
    pitch_specificity: float = Field(ge=0.0, le=1.5)
    grounding_and_clarity: float = Field(ge=0.0, le=1.5)


class PackCriticEvaluation(BaseModel):
    rowid: int
    scores: PackCriticScores
    total_score: float = Field(ge=0.0, le=10.0)
    passed: bool
    decision: Literal["PASS", "REWRITE_PACK", "SWAP_JOB"]
    factual_accuracy_ok: bool = True
    hallucination_flags: list[str] = Field(default_factory=list)
    hard_check_failures: list[str] = Field(default_factory=list)
    weaknesses: list[str] = Field(default_factory=list)
    fix_instructions: str = ""
    attempt: int = 1


class FinalApplicationPack(BaseModel):
    rowid: int
    draft: ApplicationPackDraft
    critic: PackCriticEvaluation
    scout_score: float = 0.0
    fit_score: int = 0
    num_applicants: int | None = None
    history_attempts: int = 1
    status: Literal["passed", "needs_review"] = "needs_review"


# ---------------------------------------------------------------------------
# Agent 5a & 5b: Outreach Critic (critic only) + Outreach Optimizer
# ---------------------------------------------------------------------------

class SubjectReview(BaseModel):
    score: float = Field(..., ge=0.0, le=10.0)
    char_count: int = Field(..., ge=0)
    issues: list[str] = Field(default_factory=list)
    feedback: str


class BodyReview(BaseModel):
    score: float = Field(..., ge=0.0, le=10.0)
    word_count: int = Field(..., ge=0)
    issues: list[str] = Field(default_factory=list)
    feedback: str


class DmReview(BaseModel):
    score: float = Field(..., ge=0.0, le=10.0)
    char_count: int = Field(..., ge=0)
    issues: list[str] = Field(default_factory=list)
    feedback: str


class OutreachFeedback(BaseModel):
    rowid: int
    overall_score: float = Field(..., ge=0.0, le=10.0)
    subject_review: SubjectReview
    body_review: BodyReview
    dm_review: DmReview
    alignment_check: str


class OutreachPayload(BaseModel):
    subject: str
    email_body: str
    linkedin_dm: str


class OutreachChangesApplied(BaseModel):
    subject: str
    email_body: str
    linkedin_dm: str


class OptimizedOutreachOutput(BaseModel):
    rowid: int
    company: str = ""
    title: str = ""
    original: OutreachPayload
    optimized: OutreachPayload
    changes_applied: OutreachChangesApplied
    critic_overall_score_before: float = Field(..., ge=0.0, le=10.0)


# ---------------------------------------------------------------------------
# Atomic JSON I/O
# ---------------------------------------------------------------------------

def atomic_write_json(path: str | Path, data: BaseModel | dict[str, Any] | list[Any]) -> Path:
    """Atomically write JSON to `path` via a `.tmp` file and `os.replace()`."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.tmp")
    if isinstance(data, BaseModel):
        payload: Any = data.model_dump()
    elif isinstance(data, list):
        payload = [item.model_dump() if isinstance(item, BaseModel) else item for item in data]
    else:
        payload = data
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_path, target)
    return target


def load_json_safe(path: str | Path, default: Any = None) -> Any:
    """Load UTF-8 JSON file or return `default` cleanly if missing or malformed."""
    target = Path(path)
    if not target.is_file():
        return default
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("Could not load JSON %s: %s", target, exc)
        return default


# ---------------------------------------------------------------------------
# Shared Gemini helper (mirrors YouTube agents' google.genai structured mode)
# ---------------------------------------------------------------------------

def count_words(text: str) -> int:
    return len(re.findall(r"\b\w+(?:'\w+)?\b", text or ""))


def get_preferred_model() -> str:
    """Return configured Gemini model from env, defaulting to gemini-2.5-flash."""
    load_env()
    env_model = (os.getenv("LLM_MODEL") or "").strip()
    if env_model:
        return env_model
    return DEFAULT_FALLBACK_MODELS[0]


def get_genai_client() -> Any | None:
    """Create a Google GenAI client if GEMINI_API_KEY / GOOGLE_API_KEY is configured."""
    load_env()
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        return None
    from google import genai

    return genai.Client(api_key=api_key)


def call_gemini_structured(
    client: Any,
    prompt: str,
    schema: type[TModel],
    *,
    system_instruction: str = "",
    model: str | None = None,
    temperature: float = 0.2,
    retries: int = 2,
) -> TModel:
    """Call Gemini with strict Pydantic `response_schema`, trying fallback models on 404/unavailable."""
    from google.genai import types

    candidates: list[str] = []
    primary = (model or get_preferred_model()).strip()
    if primary:
        candidates.append(primary)
    for fb in DEFAULT_FALLBACK_MODELS:
        if fb not in candidates:
            candidates.append(fb)

    last_exc: Exception | None = None
    for candidate_model in candidates:
        for attempt in range(1, retries + 1):
            try:
                cfg = types.GenerateContentConfig(
                    system_instruction=system_instruction or None,
                    response_mime_type="application/json",
                    response_schema=schema,
                    temperature=temperature,
                )
                resp = client.models.generate_content(
                    model=candidate_model,
                    contents=prompt,
                    config=cfg,
                )
                raw = (resp.text or "").strip()
                return schema.model_validate_json(raw)
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                if "not found" in msg or "404" in msg or "not supported" in msg:
                    log.warning("Model %s unavailable (%s); trying fallback model.", candidate_model, exc)
                    break
                if ("429" in msg or "quota" in msg or "503" in msg or "resource_exhausted" in msg) and attempt < retries:
                    m_delay = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+)", str(exc))
                    wait_s = min(float(m_delay.group(1)) + 1.0 if m_delay else 6.0 * attempt, 20.0)
                    log.warning("Gemini transient error on %s (%s); retrying in %.1fs...", candidate_model, exc, wait_s)
                    time.sleep(wait_s)
                    continue
                if attempt < retries:
                    time.sleep(1.5)
                    continue
                break

    raise RuntimeError(f"Gemini structured call failed for {schema.__name__}: {last_exc}")
