"""Deterministic job-to-profile and channel-bucket router."""

from __future__ import annotations

import re

GO_KEYWORDS = (
    "golang", "goroutine", "goroutines", "go ", " go,", " go.", "go-lang",
    "concurrency", "grpc", "gin", "echo", "fiber",
)
AI_KEYWORDS = (
    "ai ", " ai,", "llm", "llms", "rag", "agentic", "genai", "gen ai",
    "generative ai", "pytorch", "tensorflow", "langchain", "langgraph",
    "forward deployed", "machine learning", "ml engineer", "ai engineer",
)
JAVA_KEYWORDS = (
    "java", "spring boot", "springboot", "microservices", "kafka", "sde",
    "backend", "distributed systems",
)

FORM_URL_MARKERS = (
    "forms.gle", "docs.google.com/forms", "airtable.com", "tally.so", "typeform.com",
)


def classify_profile(title: str | None, description: str | None = "") -> str:
    """Classify a job into one of: go_backend, ai_backend, or java_backend."""
    text = f"{title or ''} {description or ''}".lower()

    go_hits = sum(1 for kw in GO_KEYWORDS if kw in text)
    ai_hits = sum(1 for kw in AI_KEYWORDS if kw in text)
    java_hits = sum(1 for kw in JAVA_KEYWORDS if kw in text)

    # Strong title signals take precedence
    title_lower = (title or "").lower()
    if re.search(r"\b(go|golang)\b", title_lower):
        return "go_backend"
    if any(k in title_lower for k in ("ai ", "llm", "genai", "agentic", "forward deployed", "ml ")):
        return "ai_backend"

    if go_hits > java_hits and go_hits >= 2:
        return "go_backend"
    if ai_hits > java_hits and ai_hits >= 2:
        return "ai_backend"
    return "java_backend"


def classify_channel_bucket(
    strategy: str | None,
    url: str | None,
    site: str | None = None,
) -> str:
    """Classify a job into Today's 15 channel buckets: startup_form, referral, or portal."""
    url_lower = (url or "").lower()
    strat_lower = (strategy or "").lower()
    site_lower = (site or "").lower()

    if strat_lower == "google_form" or any(m in url_lower for m in FORM_URL_MARKERS):
        return "startup_form"
    if strat_lower in ("linkedin_post", "whatsapp", "telegram", "kadegree") or "referral" in site_lower:
        return "referral"
    return "portal"
