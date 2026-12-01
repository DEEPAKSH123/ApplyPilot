"""Automated Startup Forms Discovery (Google Forms, Airtable, Tally, Typeform).

Runs Google X-Ray queries for fresh (<48h) startup hiring forms in Bengaluru/Remote
and extracts form URLs from community messages (WhatsApp / Telegram).
"""

from __future__ import annotations

import logging
import re
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from bs4 import BeautifulSoup

from applypilot.database import get_connection, store_jobs_deduped
from applypilot.networking.linkedin_post_intake import extract_links_and_emails
from applypilot.scoring.router import classify_profile

log = logging.getLogger(__name__)

XRAY_QUERIES = [
    'site:docs.google.com/forms ("backend" OR "sde" OR "java" OR "golang" OR "ai engineer") ("bengaluru" OR "bangalore" OR "remote")',
    'site:forms.gle ("backend" OR "sde" OR "software engineer" OR "golang" OR "java") ("bengaluru" OR "bangalore" OR "remote")',
    'site:airtable.com ("backend" OR "sde" OR "software engineer" OR "ai engineer") ("bengaluru" OR "bangalore" OR "remote")',
    'site:tally.so ("backend" OR "sde" OR "software engineer" OR "ai engineer") ("bengaluru" OR "bangalore" OR "remote")',
]


def _search_google_xray(query: str, num_results: int = 10) -> list[dict[str, str]]:
    """Lightweight Google X-Ray search for fresh (<48h) form links."""
    import urllib.request

    params = urllib.parse.urlencode({"q": query, "tbs": "qdr:d2", "num": num_results})
    url = f"https://www.google.com/search?{params}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        )
    }
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        log.debug("X-Ray search failed for %s: %s", query[:40], e)
        return []

    soup = BeautifulSoup(html, "html.parser")
    results: list[dict[str, str]] = []
    for a in soup.select("a[href]"):
        href = a.get("href", "")
        if "/url?q=" in href:
            href = href.split("/url?q=", 1)[1].split("&", 1)[0]
            href = urllib.parse.unquote(href)
        if any(d in href.lower() for d in ("docs.google.com/forms", "forms.gle", "airtable.com", "tally.so", "typeform.com")):
            title = a.get_text(" ", strip=True) or "Startup Hiring Form"
            results.append({"url": href, "title": title[:120]})
    return results


def promote_community_forms(conn=None) -> int:
    """Scan existing WhatsApp/Telegram jobs for embedded form URLs and promote them to startup_form."""
    if conn is None:
        conn = get_connection()
    rows = conn.execute(
        """
        SELECT url, title, site, description, full_description
        FROM jobs
        WHERE strategy IN ('whatsapp', 'telegram', 'linkedin_post')
          AND (channel_bucket IS NULL OR channel_bucket != 'startup_form')
        ORDER BY discovered_at DESC
        LIMIT 200
        """
    ).fetchall()

    promoted = 0
    new_jobs: list[dict[str, Any]] = []
    for row in rows:
        text = f"{row['description'] or ''}\n{row['full_description'] or ''}"
        _, form_links, _ = extract_links_and_emails(text)
        for flink in form_links:
            matched_profile = classify_profile(row["title"], text)
            new_jobs.append({
                "url": flink,
                "title": row["title"] or "Startup Hiring Form",
                "site": f"Startup Form ({row['site'] or 'Community'})",
                "location": "Bengaluru / Remote India",
                "description": (row["description"] or "")[:500],
                "full_description": row["full_description"] or row["description"] or "",
                "strategy": "google_form",
                "application_url": flink,
                "matched_profile": matched_profile,
                "channel_bucket": "startup_form",
                "discovered_at": datetime.now(timezone.utc).isoformat(),
            })

    if new_jobs:
        promoted = store_jobs_deduped(conn, new_jobs, site="Startup Form", strategy="google_form")
    return promoted


def run_forms_discovery() -> dict[str, int]:
    """Run X-Ray startup form discovery and community form promotion."""
    conn = get_connection()
    xray_jobs: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for q in XRAY_QUERIES:
        for item in _search_google_xray(q):
            u = item["url"]
            if u in seen_urls:
                continue
            seen_urls.add(u)
            matched_profile = classify_profile(item["title"], q)
            xray_jobs.append({
                "url": u,
                "title": item["title"],
                "site": "Google X-Ray Form",
                "location": "Bengaluru / Remote India",
                "description": f"Discovered via X-Ray: {q}",
                "strategy": "google_form",
                "application_url": u,
                "matched_profile": matched_profile,
                "channel_bucket": "startup_form",
                "discovered_at": datetime.now(timezone.utc).isoformat(),
            })

    xray_new = store_jobs_deduped(conn, xray_jobs, site="Google X-Ray Form", strategy="google_form") if xray_jobs else 0
    promoted_new = promote_community_forms(conn=conn)
    log.info("Forms discovery: %d X-Ray new, %d community promoted.", xray_new, promoted_new)
    return {"xray_new": xray_new, "community_promoted": promoted_new}
