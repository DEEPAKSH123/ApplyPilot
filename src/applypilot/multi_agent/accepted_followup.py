"""Follow-up tracker for LinkedIn connections accepted in the last N days (default 24).

Safety invariants:
- Read-only LinkedIn scrape honoring `is_linkedin_cooldown_active()` and
  `check_page_for_challenges_or_auth()` (triggers circuit breaker on challenge).
- ZERO auto-sending of DMs — drafts personalized messages for Deepak to review,
  tweak, copy, and send manually.
- Preserves existing `msg_status`, `notes`, and user-edited messages across re-syncs.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from applypilot.config import DB_PATH, load_env
from applypilot.multi_agent.contracts import call_gemini_structured, get_genai_client

load_env()
log = logging.getLogger(__name__)

DEFAULT_LOOKBACK_DAYS = 24
VALID_MSG_STATUSES = ("pending", "sent", "replied", "referred", "skipped")


class _PersonalizedDM(BaseModel):
    message: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_conn(db_path: Path | str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    ensure_accepted_schema(conn)
    return conn


def ensure_accepted_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS linkedin_accepted_connections (
            profile_url TEXT PRIMARY KEY,
            person_name TEXT NOT NULL,
            headline TEXT DEFAULT '',
            company TEXT DEFAULT '',
            connected_label TEXT DEFAULT '',
            days_ago INTEGER,
            connected_at_est TEXT,
            matched_job_rowid INTEGER,
            matched_job_title TEXT DEFAULT '',
            matched_job_url TEXT DEFAULT '',
            matched_fit_score INTEGER,
            has_tailored_pdf INTEGER NOT NULL DEFAULT 0,
            personalized_msg TEXT DEFAULT '',
            msg_status TEXT NOT NULL DEFAULT 'pending',
            notes TEXT DEFAULT '',
            synced_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def normalize_profile_url(url: str | None) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if raw.startswith("/in/"):
        raw = "https://www.linkedin.com" + raw
    raw = raw.split("?")[0].split("#")[0].rstrip("/")
    return raw


def parse_connected_days_ago(label: str | None, *, now: datetime | None = None) -> int | None:
    """Parse LinkedIn 'Connected X ... ago' or 'Connected on Mon DD, YYYY' into integer days ago."""
    text = (label or "").strip().lower()
    if not text:
        return None
    if any(k in text for k in ("today", "just now", "minute", "min ago", "hour", "hr ago")):
        return 0
    if "yesterday" in text:
        return 1
    m_day = re.search(r"(\d+)\s*d(?:ay)?s?\s*ago", text)
    if m_day:
        return int(m_day.group(1))
    m_wk = re.search(r"(\d+)\s*w(?:eek|k)?s?\s*ago", text)
    if m_wk:
        return int(m_wk.group(1)) * 7
    m_mo = re.search(r"(\d+)\s*mo(?:nth)?s?\s*ago", text)
    if m_mo:
        return int(m_mo.group(1)) * 30
    m_yr = re.search(r"(\d+)\s*y(?:ear|r)?s?\s*ago", text)
    if m_yr:
        return int(m_yr.group(1)) * 365

    # Absolute date formats like "connected on nov 28, 2026" or "connected on december 2, 2026"
    cleaned = re.sub(r"^connected\s+on\s+", "", text).strip()
    ref = now or datetime.now(timezone.utc)
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
        try:
            dt = datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
            return max(0, (ref - dt).days)
        except ValueError:
            continue
    return None


def extract_company_from_headline(headline: str | None) -> str:
    """Extract current employer cleanly from a LinkedIn headline string."""
    h = re.sub(r"\s+", " ", (headline or "")).strip()
    if not h:
        return ""

    # Prioritize "at <Company>" or "@ <Company>" with word boundary so "attended" never matches "at"
    for pat in (r"(?:^|\s)(?:\bat\s+|@\s*)([A-Za-z0-9&.,'()\- ]{2,45})",):
        m = re.search(pat, h, re.I)
        if m:
            comp = m.group(1)
            comp = re.split(r"\s*[|•·—–;/]|\b(?:ex-|formerly|prev)\b", comp, maxsplit=1)[0].strip(" ,.-")
            # Drop noisy trailing words like "Bengaluru" or "India"
            comp = re.sub(r"\s*\([^)]*\)\s*$", "", comp).strip(" ,.-")
            if 2 <= len(comp) <= 42 and comp.lower() not in ("present", "intern", "student", "india", "remote"):
                return comp

    # Fallback: check pipe-separated segments for company-like hint
    if "|" in h:
        parts = [p.strip() for p in h.split("|") if p.strip()]
        if len(parts) >= 2:
            cand = parts[0]
            m_comma = re.search(r",\s*([A-Za-z0-9&. \-]{2,35})$", cand)
            if m_comma:
                return m_comma.group(1).strip()
    return ""


def _norm_company(name: str | None) -> str:
    s = (name or "").lower()
    for suf in ("india", "private", "pvt", "limited", "ltd", "technologies", "technology", "inc", "corp", "software"):
        s = re.sub(rf"\b{suf}\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def find_matching_open_job(conn: sqlite3.Connection, company: str) -> dict[str, Any] | None:
    norm_c = _norm_company(company)
    if not norm_c or len(norm_c) < 2:
        return None
    has_jobs = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
    if not has_jobs:
        return None
    rows = conn.execute(
        """
        SELECT rowid, title, site, location, application_url, url, fit_score, tailored_resume_path
        FROM jobs
        WHERE lower(COALESCE(apply_status, '')) NOT IN ('ignored', 'skipped', 'applied')
          AND length(trim(COALESCE(applied_at, ''))) = 0
        ORDER BY COALESCE(fit_score, 0) DESC, COALESCE(discovered_at, '') DESC
        LIMIT 200
        """
    ).fetchall()
    for r in rows:
        site_n = _norm_company(r["site"])
        if site_n and norm_c == site_n:
            return dict(r)
    return None


def build_personalized_message(
    person_name: str,
    company: str,
    headline: str = "",
    matched_job: dict[str, Any] | None = None,
    *,
    use_llm: bool = False,
) -> str:
    first = (person_name or "there").strip().split()[0].rstrip(",") or "there"
    comp = (company or "").strip() or "your team"

    if matched_job:
        role = (matched_job.get("title") or "Backend Engineer").strip()
        job_url = (matched_job.get("application_url") or matched_job.get("url") or "").strip()
        base_msg = (
            f"Hi {first}, thanks for connecting! I'm Deepak (SDE-I Backend at Meesho, ~2 yrs in Java/Go/Kafka/Redis). "
            f"I saw the {role} opening at {comp} — at Meesho I cut Go reconciliation runtime ~95% and built 150K+ orders/day lending APIs. "
            f"If it feels like a match, could you refer me?{(' Job: ' + job_url) if job_url else ''} Happy to share my resume!"
        )
    else:
        base_msg = (
            f"Hi {first}, thanks for connecting! I'm Deepak, an SDE-I Backend Engineer at Meesho (~2 yrs exp in Java, Go, Spring Boot, Kafka, Redis — RVCE '25). "
            f"Recently cut Go reconciliation runtime by ~95% and scaled 150K+ orders/day lending services. "
            f"If there are any 0–3 YOE backend openings on your team at {comp}, I'd love a quick referral or pointer — happy to send my resume!"
        )

    if use_llm:
        client = get_genai_client()
        if client is not None:
            prompt = (
                "Write a warm, concise, human LinkedIn DM (under 80 words) after someone accepted Deepak's connection request.\n"
                "Ground strictly in these facts: Deepak S H, SDE-I Backend at Meesho (~2 yrs incl. 6m intern), RVCE CSE '25 (8.92 CGPA), "
                "Java/Go/Spring Boot/Kafka/Redis/MySQL, cut Go reconciliation runtime 50-60h to 2-3h (~95%), scaled 150K+ orders/day lending APIs "
                "with 40% fewer DB lookups (300ms SLA).\n"
                f"Recipient: {person_name} | Headline: {headline} | Company: {comp}\n"
                f"Matched open job: {json.dumps(matched_job) if matched_job else 'None (general referral ask)'}\n"
                "Do NOT invent any facts or add brackets/placeholders."
            )
            try:
                out = call_gemini_structured(client, prompt, _PersonalizedDM, temperature=0.3)
                if out.message and 40 <= len(out.message.strip()) <= 650:
                    return out.message.strip()
            except Exception as exc:
                log.debug("Personalized DM LLM fallback for %s: %s", person_name, exc)

    return base_msg


def save_accepted_connections(
    conn: sqlite3.Connection,
    raw_connections: list[dict[str, Any]],
    *,
    max_days: int = DEFAULT_LOOKBACK_DAYS,
    use_llm: bool = False,
) -> dict[str, Any]:
    """Filter connections <= `max_days`, match company & open jobs, and upsert cleanly."""
    now = datetime.now(timezone.utc)
    now_iso = _utc_now_iso()

    # Load known companies from referral_connection_requests (by profile URL or name)
    known_by_url: dict[str, tuple[int, str]] = {}
    known_by_name: dict[str, tuple[int, str]] = {}
    has_ref = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='referral_connection_requests'"
    ).fetchone()
    if has_ref:
        for r in conn.execute("SELECT id, company, person_name, profile_url FROM referral_connection_requests").fetchall():
            u = normalize_profile_url(r["profile_url"]).lower()
            if u:
                known_by_url[u] = (int(r["id"]), (r["company"] or "").strip())
            n = (r["person_name"] or "").strip().lower()
            if n:
                known_by_name[n] = (int(r["id"]), (r["company"] or "").strip())

    kept = 0
    matched_jobs_count = 0
    promoted_requests = 0

    for item in raw_connections:
        url = normalize_profile_url(item.get("href") or item.get("profile_url"))
        name = re.sub(r"\s+", " ", (item.get("name") or item.get("person_name") or "")).strip()
        if not url or not name:
            continue
        headline = re.sub(r"\s+", " ", (item.get("occupation") or item.get("headline") or "")).strip()
        conn_label = re.sub(r"\s+", " ", (item.get("connectedTime") or item.get("connected_label") or "")).strip()
        days_ago = parse_connected_days_ago(conn_label, now=now)

        # Keep only connections within last `max_days` (default 24). Skip clearly older ones.
        if days_ago is not None and days_ago > max_days:
            continue
        if days_ago is None:
            # Skip entries with no parseable date when max_days filtering is active
            continue

        est_dt = (now - timedelta(days=days_ago)).isoformat(timespec="seconds")

        # Determine company (known request first, else extract from headline)
        ref_match = known_by_url.get(url.lower()) or known_by_name.get(name.lower())
        company = extract_company_from_headline(headline)
        if not company and ref_match:
            company = ref_match[1]

        matched_job = find_matching_open_job(conn, company) if company else None
        if matched_job:
            matched_jobs_count += 1

        msg = build_personalized_message(name, company, headline, matched_job, use_llm=use_llm)
        has_pdf = 1 if (matched_job and (matched_job.get("tailored_resume_path") or "").strip()) else 0

        existing = conn.execute(
            "SELECT personalized_msg, msg_status, notes FROM linkedin_accepted_connections WHERE profile_url = ?",
            (url,),
        ).fetchone()

        if existing is None:
            conn.execute(
                """
                INSERT INTO linkedin_accepted_connections (
                    profile_url, person_name, headline, company, connected_label, days_ago, connected_at_est,
                    matched_job_rowid, matched_job_title, matched_job_url, matched_fit_score, has_tailored_pdf,
                    personalized_msg, msg_status, notes, synced_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, ?)
                """,
                (
                    url,
                    name,
                    headline,
                    company,
                    conn_label,
                    days_ago,
                    est_dt,
                    int(matched_job["rowid"]) if matched_job else None,
                    (matched_job.get("title") or "") if matched_job else "",
                    ((matched_job.get("application_url") or matched_job.get("url") or "") if matched_job else ""),
                    matched_job.get("fit_score") if matched_job else None,
                    has_pdf,
                    msg,
                    now_iso,
                    now_iso,
                ),
            )
        else:
            # Keep user's edited message if already set, and always preserve msg_status / notes
            keep_msg = (existing["personalized_msg"] or "").strip() or msg
            conn.execute(
                """
                UPDATE linkedin_accepted_connections
                SET person_name = ?, headline = ?, company = ?, connected_label = ?,
                    days_ago = ?, connected_at_est = ?,
                    matched_job_rowid = ?, matched_job_title = ?, matched_job_url = ?,
                    matched_fit_score = ?, has_tailored_pdf = ?,
                    personalized_msg = ?, synced_at = ?, updated_at = ?
                WHERE profile_url = ?
                """,
                (
                    name,
                    headline,
                    company,
                    conn_label,
                    days_ago,
                    est_dt,
                    int(matched_job["rowid"]) if matched_job else None,
                    (matched_job.get("title") or "") if matched_job else "",
                    ((matched_job.get("application_url") or matched_job.get("url") or "") if matched_job else ""),
                    matched_job.get("fit_score") if matched_job else None,
                    has_pdf,
                    keep_msg,
                    now_iso,
                    now_iso,
                    url,
                ),
            )
        kept += 1

        if ref_match and has_ref:
            cur = conn.execute(
                """
                UPDATE referral_connection_requests
                SET status = 'accepted', accepted_at = COALESCE(accepted_at, ?)
                WHERE id = ? AND status = 'requested'
                """,
                (est_dt, ref_match[0]),
            )
            if cur.rowcount > 0:
                promoted_requests += 1

    # Remove rows older than max_days only if still pending and never sent
    conn.execute(
        "DELETE FROM linkedin_accepted_connections WHERE days_ago > ? AND msg_status = 'pending'",
        (max_days,),
    )
    conn.commit()
    return {
        "scraped": len(raw_connections),
        "kept_within_days": kept,
        "matched_open_jobs": matched_jobs_count,
        "promoted_requests": promoted_requests,
    }


def sync_accepted_last_days(
    *,
    max_days: int = DEFAULT_LOOKBACK_DAYS,
    max_scrolls: int = 8,
    headless: bool = True,
    use_llm: bool = False,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Fetch LinkedIn connections accepted in the last `max_days` (read-only) and store follow-ups."""
    from playwright.sync_api import sync_playwright
    from applypilot.apply.chrome import acquire_browser_lock, launch_isolated_playwright_context
    from applypilot.networking.linkedin import (
        check_page_for_challenges_or_auth,
        get_stored_cookies,
        is_linkedin_cooldown_active,
        trigger_linkedin_circuit_breaker,
    )

    is_cooling, cool_reason = is_linkedin_cooldown_active()
    if is_cooling:
        return {"status": "error", "message": f"LinkedIn cooldown active: {cool_reason}"}

    extracted: list[dict[str, Any]] = []
    try:
        with acquire_browser_lock():
            with sync_playwright() as p:
                context = launch_isolated_playwright_context(
                    p,
                    headless=headless,
                    color_scheme="dark",
                    viewport={"width": 1280, "height": 900},
                )
                cookies = get_stored_cookies()
                if cookies:
                    try:
                        context.add_cookies(cookies)
                    except Exception:
                        pass

                page = context.pages[0] if context.pages else context.new_page()
                resp = page.goto(
                    "https://www.linkedin.com/mynetwork/invite-connect/connections/",
                    wait_until="domcontentloaded",
                    timeout=35000,
                )
                page.wait_for_timeout(4000)

                status_code = resp.status if resp else None
                is_ch, ch_reason = check_page_for_challenges_or_auth(page, status_code=status_code)
                if is_ch:
                    trigger_linkedin_circuit_breaker(f"accepted_followup: {ch_reason}", trigger_url=page.url)
                    context.close()
                    return {"status": "error", "message": f"LinkedIn auth/challenge: {ch_reason}"}

                # Gently scroll (including last card into view for inner scroll panes) to cover up to `max_days`
                prev_count = 0
                for _ in range(max_scrolls):
                    cur_count = page.evaluate("() => document.querySelectorAll('a[href*=\"/in/\"]').length")
                    page.evaluate(
                        """() => {
                            const links = document.querySelectorAll('a[href*="/in/"]');
                            if (links.length) links[links.length - 1].scrollIntoView({ behavior: 'instant', block: 'end' });
                            window.scrollTo(0, document.body.scrollHeight);
                        }"""
                    )
                    page.wait_for_timeout(1500)
                    clicked_more = False
                    for btn_sel in ("button:has-text('Load more')", "button:has-text('Show more results')", "button:has-text('Show more')"):
                        btn = page.locator(btn_sel).first
                        try:
                            if btn.count() > 0 and btn.is_visible():
                                btn.click(timeout=2000)
                                page.wait_for_timeout(1500)
                                clicked_more = True
                                break
                        except Exception:
                            pass

                    # Stop early if the oldest visible card clearly exceeds `max_days`
                    last_labels = page.evaluate(
                        """() => {
                            const out = [];
                            document.querySelectorAll('time, span.time-badge, p, span').forEach(el => {
                                const t = (el.innerText || '').trim();
                                if (/^connected\\s+(today|yesterday|\\d+|on\\s)/i.test(t) && t.length < 48) out.push(t);
                            });
                            return out.slice(-3);
                        }"""
                    )
                    if last_labels:
                        oldest_days = [parse_connected_days_ago(x) for x in last_labels]
                        oldest_days = [d for d in oldest_days if d is not None]
                        if oldest_days and max(oldest_days) > max_days + 3:
                            break
                    new_count = page.evaluate("() => document.querySelectorAll('a[href*=\"/in/\"]').length")
                    if not clicked_more and new_count == cur_count and new_count == prev_count:
                        break
                    prev_count = cur_count

                extracted = page.evaluate(
                    """() => {
                        const seen = new Set();
                        const results = [];

                        // 1. Classic LinkedIn connections DOM
                        document.querySelectorAll('li.mn-connection-card, div.mn-connection-card').forEach(card => {
                            const nameEl = card.querySelector('.mn-connection-card__name, span.mn-connection-card__name');
                            const linkEl = card.querySelector('a.mn-connection-card__link, a[href*="/in/"]');
                            const occupEl = card.querySelector('.mn-connection-card__occupation, div.mn-connection-card__occupation');
                            const timeEl = card.querySelector('time, span.time-badge');
                            const href = linkEl ? linkEl.href.split('?')[0].replace(/\\/+$/, '') : '';
                            if (!href || seen.has(href)) return;
                            seen.add(href);
                            results.push({
                                name: nameEl ? nameEl.innerText.trim() : (linkEl ? linkEl.innerText.trim() : ''),
                                href,
                                occupation: occupEl ? occupEl.innerText.trim() : '',
                                connectedTime: timeEl ? timeEl.innerText.trim() : '',
                            });
                        });

                        // 2. Newer SDUI DOM fallback (anchor pointing to /in/ inside card with "Connected ...")
                        if (results.length === 0) {
                            document.querySelectorAll('a[href*="/in/"]').forEach(a => {
                                const href = a.href.split('?')[0].replace(/\\/+$/, '');
                                if (!href || seen.has(href)) return;
                                let box = a.parentElement;
                                for (let i = 0; i < 6 && box; i++) {
                                    const txt = (box.innerText || '').trim();
                                    if (/connected\\s+(today|yesterday|\\d+|on\\s)/i.test(txt) && txt.length < 400) {
                                        const lines = txt.split(/\\n+/).map(s => s.trim()).filter(Boolean);
                                        const connLine = lines.find(l => /connected\\s+(today|yesterday|\\d+|on\\s)/i.test(l)) || '';
                                        const nameLine = lines[0] || '';
                                        const occLine = lines.find(l => l !== nameLine && l !== connLine && !/^message$/i.test(l)) || '';
                                        if (nameLine && nameLine.length < 80) {
                                            seen.add(href);
                                            results.push({ name: nameLine, href, occupation: occLine, connectedTime: connLine });
                                        }
                                        break;
                                    }
                                    box = box.parentElement;
                                }
                            });
                        }
                        return results;
                    }"""
                ) or []
                context.close()
    except Exception as exc:
        log.error("Accepted connections sync failed: %s", exc)
        return {"status": "error", "message": str(exc)[:260]}

    conn = get_conn(db_path)
    try:
        stats = save_accepted_connections(conn, extracted, max_days=max_days, use_llm=use_llm)
    finally:
        conn.close()

    return {"status": "ok", "max_days": max_days, **stats}


def is_likely_student_or_noise(headline: str | None, company: str | None) -> bool:
    """Identify students, campus clubs, college-only entries, or blank-company profiles."""
    comp = (company or "").strip()
    head = (headline or "").strip()
    comp_l = comp.lower()
    head_l = head.lower()

    if not comp:
        return True
    if any(k in comp_l for k in ("rvce", "r v ", "r.v.", "university", "college", "institute", "school", "gdg on campus", "dsc ", "ieee", "club", "chapter")):
        return True
    if re.search(r"\b(student|undergrad(?:uate)?|b\.?e\.?\b|b\.?tech|m\.?tech|class of 202\d|final year|aspiring|seeking opportunities|open to work|campus ambassador|fresher)\b", head_l):
        # Allow if clearly working full-time at a real company (SDE/Software Engineer/Recruiter)
        if not re.search(r"\b(sde|software engineer|backend engineer|recruiter|talent acquisition|founder|cto|hiring manager|engineering manager)\b", head_l):
            return True
    return False


def list_accepted_connections(
    db_path: Path | str | None = None,
    *,
    max_days: int = DEFAULT_LOOKBACK_DAYS,
    status_filter: str = "",
    hide_noise: bool = True,
) -> dict[str, Any]:
    conn = get_conn(db_path)
    try:
        clauses = ["(days_ago IS NULL OR days_ago <= ?)"]
        params: list[Any] = [max_days]
        if status_filter.strip() and status_filter in VALID_MSG_STATUSES:
            clauses.append("msg_status = ?")
            params.append(status_filter.strip())

        rows = conn.execute(
            f"""
            SELECT * FROM linkedin_accepted_connections
            WHERE {' AND '.join(clauses)}
            ORDER BY
                CASE msg_status WHEN 'pending' THEN 0 WHEN 'sent' THEN 1 WHEN 'replied' THEN 2 WHEN 'referred' THEN 3 ELSE 4 END,
                COALESCE(days_ago, 999) ASC,
                matched_job_rowid IS NULL ASC
            """,
            params,
        ).fetchall()

        counts_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN msg_status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN msg_status = 'sent' THEN 1 ELSE 0 END) AS sent,
                SUM(CASE WHEN msg_status IN ('replied', 'referred') THEN 1 ELSE 0 END) AS positive,
                SUM(CASE WHEN matched_job_rowid IS NOT NULL THEN 1 ELSE 0 END) AS with_open_job
            FROM linkedin_accepted_connections
            WHERE (days_ago IS NULL OR days_ago <= ?)
            """,
            (max_days,),
        ).fetchone()
    finally:
        conn.close()

    now = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    noise_hidden = 0
    followup_due = 0
    for r in rows:
        d = dict(r)
        is_noise = is_likely_student_or_noise(d.get("headline"), d.get("company"))
        d["is_noise"] = is_noise
        # Flag sent DMs older than 4 days for follow-up bump
        is_due = False
        if d.get("msg_status") == "sent" and d.get("updated_at"):
            try:
                upd = datetime.fromisoformat(str(d["updated_at"]).replace("Z", "+00:00"))
                if not upd.tzinfo:
                    upd = upd.replace(tzinfo=timezone.utc)
                is_due = (now - upd).days >= 4
            except Exception:
                pass
        d["is_followup_due"] = is_due
        if is_due:
            followup_due += 1
        if hide_noise and is_noise and d.get("matched_job_rowid") is None and d.get("msg_status") == "pending":
            noise_hidden += 1
            continue
        items.append(d)

    return {
        "summary": {
            "total": int(counts_row["total"] or 0),
            "pending": int(counts_row["pending"] or 0),
            "sent": int(counts_row["sent"] or 0),
            "positive": int(counts_row["positive"] or 0),
            "with_open_job": int(counts_row["with_open_job"] or 0),
            "noise_hidden": noise_hidden,
            "followup_due": followup_due,
        },
        "items": items,
    }


def update_accepted_followup(
    profile_url: str,
    *,
    msg_status: str | None = None,
    personalized_msg: str | None = None,
    company: str | None = None,
    notes: str | None = None,
    db_path: Path | str | None = None,
) -> bool:
    url = normalize_profile_url(profile_url)
    if msg_status is not None and msg_status not in VALID_MSG_STATUSES:
        raise ValueError(f"Invalid msg_status: {msg_status}")
    conn = get_conn(db_path)
    try:
        updates = ["updated_at = ?"]
        params: list[Any] = [_utc_now_iso()]
        if msg_status is not None:
            updates.append("msg_status = ?")
            params.append(msg_status)
        if personalized_msg is not None:
            updates.append("personalized_msg = ?")
            params.append(personalized_msg)
        if company is not None:
            updates.append("company = ?")
            params.append(company.strip())
        if notes is not None:
            updates.append("notes = ?")
            params.append(notes)
        params.append(url)
        cur = conn.execute(
            f"UPDATE linkedin_accepted_connections SET {', '.join(updates)} WHERE profile_url = ?",
            params,
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync LinkedIn connections accepted in the last N days")
    parser.add_argument("--days", type=int, default=DEFAULT_LOOKBACK_DAYS)
    parser.add_argument("--use-llm", action="store_true")
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args(argv)

    res = sync_accepted_last_days(max_days=args.days, headless=not args.headed, use_llm=args.use_llm)
    print(json.dumps(res, indent=2))
    return 0 if res.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
