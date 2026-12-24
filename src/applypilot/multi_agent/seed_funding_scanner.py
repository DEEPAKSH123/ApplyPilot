"""India / Bengaluru Seed & Early-Stage Funding News Scanner + Cold Email & Follow-up Tracker.

Inspired by the highest-ROI startup hiring playbook:
- Zero API keys, zero OAuth, zero auth — uses 5 free live RSS feeds (`Google News India`,
  `Inc42`, `Entrackr`, `YourStory`, `TechCrunch India`).
- Filters strictly for fresh early-stage startup raises (pre-seed, seed, pre-Series A, Series A)
  and skips VC fund raises, IPOs, debt rounds, policy news, and current employer (`Meesho`).
- Pre-drafts an editable, blunt, non-AI-sounding `tldr;` cold email + 4-day follow-up bump
  grounded strictly in Deepak's real Meesho metrics.
- ZERO auto-sending: opens a pre-filled Gmail Compose link or 1-click Copy Email so Deepak
  reviews and clicks Send manually, while tracking `followup_due_at` automatically (+4 days).
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import logging
import re
import sqlite3
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from applypilot.config import DB_PATH
from applypilot.multi_agent.auto_pipeline import HTTP_HEADERS, get_db_conn
from applypilot.multi_agent.contracts import call_gemini_structured, get_genai_client

log = logging.getLogger(__name__)

RSS_FEEDS: tuple[tuple[str, str], ...] = (
    (
        "google_news",
        "https://news.google.com/rss/search?q=(India+OR+Bengaluru+OR+Bangalore)+(raises+OR+funding+OR+seed+OR+%22pre-seed%22+OR+%22Series+A%22)+startup+when:14d&hl=en-IN&gl=IN&ceid=IN:en",
    ),
    ("inc42", "https://inc42.com/buzz/feed/"),
    ("entrackr", "https://entrackr.com/rss"),
    ("yourstory", "https://yourstory.com/feed"),
    ("techcrunch_india", "https://techcrunch.com/tag/india/feed/"),
)

VALID_FUNDING_STATUSES = (
    "new",
    "drafted",
    "sent",
    "followed_up",
    "replied",
    "interview",
    "skipped",
)

EXCLUDED_NAMES = {"meesho", "flipkart", "amazon", "google", "microsoft", "swiggy", "zomato"}

FUNDING_SIGNAL_RE = re.compile(
    r"\b(raises?|raised|bags?|secures?|snags?|closes?|funding|pre[\s-]?seed|seed round|seed funding|pre[\s-]?series\s*a|series\s*a|angel round)\b",
    re.I,
)
SKIP_NOISE_RE = re.compile(
    r"\b(ipo|drhp|seb[i]|mutual fund|vc fund|(?:first|second|third|fourth|fifth|new|maiden)\s+fund|fundraise for its fund|closes?\s+(?:its\s+)?(?:\$?\d+\s*(?:m|mn|b|bn)\s+)?fund|layoff|layoffs|fired|resigns?|profit|loss|q[1-4]\s+fy|revenue|acquires?|acquisition|merger|policy|rbi|shutdown|shuts?\s+down|debt\s+round|ncd|venture\s+debt|ice\s+cream\s+brand|pet\s+care\s+brand|food\s+brand|apparel\s+brand|fashion\s+brand|beverage|innobev)\b",
    re.I,
)
AMOUNT_RE = re.compile(
    r"((?:US)?\$\s?\d+(?:\.\d+)?\s*(?:Mn|M|mn|million|K|k|B|Bn|billion)?|(?:INR|Rs\.?|₹)\s?\d+(?:\.\d+)?\s*(?:Cr|crore|crores|Lakh|lakhs|M)?)",
    re.I,
)


class _ParsedFundingLead(BaseModel):
    company_name: str
    round_label: str = "Seed"
    amount: str = ""
    one_liner: str = ""
    is_relevant_startup_raise: bool = True


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat(timespec="seconds")


def ensure_funding_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seed_funding_leads (
            company_key TEXT PRIMARY KEY,
            company_name TEXT NOT NULL,
            round_label TEXT DEFAULT '',
            amount TEXT DEFAULT '',
            one_liner TEXT DEFAULT '',
            headline TEXT NOT NULL,
            article_url TEXT NOT NULL,
            source_feed TEXT DEFAULT '',
            published_at TEXT DEFAULT '',
            founder_search_url TEXT DEFAULT '',
            email_search_url TEXT DEFAULT '',
            gmail_compose_url TEXT DEFAULT '',
            email_subject TEXT DEFAULT '',
            email_body TEXT DEFAULT '',
            followup_msg TEXT DEFAULT '',
            contact_email TEXT DEFAULT '',
            outreach_status TEXT NOT NULL DEFAULT 'new',
            sent_at TEXT DEFAULT '',
            followup_due_at TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            synced_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def _strip_tags(raw: str | None) -> str:
    txt = html_lib.unescape(str(raw or ""))
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _company_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _parse_pubdate(raw: str | None) -> tuple[str, datetime | None]:
    text = (raw or "").strip()
    if not text:
        return "", None
    try:
        dt = parsedate_to_datetime(text)
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds"), dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds"), dt.astimezone(timezone.utc)
    except Exception:
        return "", None


def _heuristic_extract(title: str, summary: str) -> tuple[str, str, str, str] | None:
    """Extract (company_name, round_label, amount, one_liner) cleanly from funding headline."""
    clean_title = re.sub(r"\s+[-|–]\s+[A-Za-z0-9 .]+$", "", title).strip()
    blob = f"{clean_title} {summary}".strip()
    if not FUNDING_SIGNAL_RE.search(clean_title):
        return None
    if SKIP_NOISE_RE.search(clean_title):
        return None

    m = re.match(
        r"^(?:Exclusive:\s*|Breaking:\s*|\[?Funding\]?\s*:?\s*)?([A-Z][A-Za-z0-9&.()\- ]{1,42}?)\s+(?:raises?|raised|bags?|secures?|snags?|closes?|nets?|picks?\s+up|gets?|lands?)\b",
        clean_title,
    )
    if not m:
        return None
    comp = m.group(1).strip(" ,:-–—|")
    # Drop trailing descriptive clauses like "AI startup Foo" -> "Foo"
    m_st = re.search(r"\b(?:startup|platform|fintech|firm|company)\s+([A-Z][A-Za-z0-9.&\- ]{1,28})$", comp, re.I)
    if m_st:
        comp = m_st.group(1).strip()
    if len(comp) < 2 or len(comp) > 36 or comp.lower() in EXCLUDED_NAMES:
        return None
    if any(bad in comp.lower() for bad in ("startup", "india", "report", "exclusive", "vc ", "week", "fund", "ventures", "investment advisor", "brands", "brand ", "set to", "chennai-based", "bengaluru-based")):
        return None

    m_amt = AMOUNT_RE.search(clean_title)
    amount = m_amt.group(1).strip() if m_amt else ""
    round_label = "Funding"
    for lbl, pat in (
        ("Pre-Seed", r"pre[\s-]?seed"),
        ("Seed", r"\bseed\b"),
        ("Pre-Series A", r"pre[\s-]?series\s*a"),
        ("Series A", r"series\s*a"),
        ("Series B", r"series\s*b"),
        ("Series C+", r"series\s*[c-z]"),
    ):
        if re.search(pat, blob, re.I):
            round_label = lbl
            break

    # Skip late-stage Series B/C+ unless user wants them? Prefer early-stage where founders hire directly
    if round_label in ("Series B", "Series C+"):
        return None

    one_liner = summary[:150].strip() if summary else clean_title[:150]
    return comp, round_label, amount, one_liner


def _build_gmail_compose_url(subject: str, body: str, to_email: str = "") -> str:
    params = {"view": "cm", "fs": "1", "su": subject, "body": body}
    if to_email.strip():
        params["to"] = to_email.strip()
    return "https://mail.google.com/mail/?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def build_funding_cold_email(company: str, round_label: str, amount: str, one_liner: str) -> tuple[str, str, str]:
    """Return `(subject, body, followup_msg)` in Deepak's blunt, human `tldr;` style."""
    raise_txt = " ".join(x for x in (amount, round_label.lower() if round_label and round_label != "Funding" else "round") if x).strip()
    short_hook = (one_liner or "").split(".")[0].strip()[:110]
    subject = f"backend eng (meesho) — congrats on the {raise_txt}"[:85]
    body = (
        f"tldr;\n"
        f"I'm a backend eng at Meesho (~2 yrs, Go/Java/Kafka/Redis). Saw {company} just raised {raise_txt} — "
        f"want to join a lean team early and ship fast. Happy to do a 10-min call or build something small to prove it.\n\n"
        f"Hey {company} team,\n\n"
        f"Congrats on the {raise_txt}!{(f' Caught the news about {short_hook}.') if short_hook else ''}\n\n"
        f"At Meesho I work on Pay Later lending and financial reconciliation: re-architected our Go reconciliation pipeline "
        f"(goroutines + adaptive RPS control) from 50-60h down to 2-3h (~95%), built BNPL/EMI APIs handling 150K+ orders/day, "
        f"and cut onboarding DB lookups by 40% under a 300 ms SLA.\n\n"
        f"Resume PDF attached. Open to a quick chat if you're hiring backend early?\n\n"
        f"Best,\nDeepak S H | linkedin.com/in/deepak-s-h-82b772254"
    )
    followup = (
        f"Hey — quick bump on my note after {company}'s {raise_txt}. "
        f"Still happy to hold Tue 10:00-11:30 AM or Wed 2:00-4:00 PM IST for a quick 10-min chat if you're adding backend engineers. — Deepak"
    )
    return subject, body, followup


def fetch_rss_items(feeds: tuple[tuple[str, str], ...] = RSS_FEEDS, max_age_days: int = 14) -> list[dict[str, str]]:
    cutoff = _utc_now() - timedelta(days=max_age_days)
    items: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    with httpx.Client(headers=HTTP_HEADERS, timeout=12.0, follow_redirects=True) as client:
        for feed_name, url in feeds:
            try:
                r = client.get(url)
                if r.status_code != 200:
                    log.debug("RSS %s HTTP %d", feed_name, r.status_code)
                    continue
                root = ET.fromstring(r.content)
                for node in root.findall(".//item"):
                    title = _strip_tags(node.findtext("title"))
                    link = (node.findtext("link") or "").strip()
                    desc = _strip_tags(node.findtext("description"))
                    pub_raw = node.findtext("pubDate") or node.findtext("{http://purl.org/dc/elements/1.1/}date")
                    pub_iso, pub_dt = _parse_pubdate(pub_raw)
                    if not title or not link or link in seen_urls:
                        continue
                    if pub_dt is not None and pub_dt < cutoff:
                        continue
                    seen_urls.add(link)
                    items.append(
                        {
                            "feed": feed_name,
                            "title": title,
                            "url": link,
                            "summary": desc[:400],
                            "published_at": pub_iso,
                        }
                    )
            except Exception as exc:
                log.debug("RSS %s failed: %s", feed_name, exc)

    items.sort(key=lambda x: x.get("published_at") or "", reverse=True)
    return items


def save_funding_leads(
    conn: sqlite3.Connection,
    raw_items: list[dict[str, str]],
    *,
    use_llm: bool = False,
    max_items: int = 40,
) -> dict[str, int]:
    """Filter funding items, extract company/round/amount, upsert preserving user outreach state."""
    ensure_funding_schema(conn)
    now_iso = _utc_now_iso()
    client = get_genai_client() if use_llm else None
    saved = 0
    new_leads = 0

    seen_keys: set[str] = set()
    for it in raw_items:
        if saved >= max_items:
            break
        title = it.get("title") or ""
        summary = it.get("summary") or ""
        parsed = _heuristic_extract(title, summary)
        if not parsed:
            continue
        comp, round_label, amount, one_liner = parsed
        ckey = _company_key(comp)
        if not ckey or ckey in seen_keys or ckey in EXCLUDED_NAMES:
            continue

        # Optional LLM polish on one_liner/company if available (capped cheaply)
        if client is not None and saved < 8:
            try:
                ext = call_gemini_structured(
                    client,
                    (
                        "Extract exact startup name, funding round (Pre-Seed/Seed/Pre-Series A/Series A), amount, and a clean 1-line summary of what the startup builds.\n"
                        "Set is_relevant_startup_raise=false if it is a VC fund raise, debt round, IPO, or late-stage Series B+.\n"
                        f"HEADLINE: {title}\nSUMMARY: {summary}"
                    ),
                    _ParsedFundingLead,
                    temperature=0.0,
                )
                if not ext.is_relevant_startup_raise:
                    continue
                if ext.company_name.strip():
                    comp = ext.company_name.strip()
                    ckey = _company_key(comp)
                if ext.round_label.strip():
                    round_label = ext.round_label.strip()
                if ext.amount.strip():
                    amount = ext.amount.strip()
                if ext.one_liner.strip():
                    one_liner = ext.one_liner.strip()
            except Exception as exc:
                log.debug("Funding LLM extract skipped: %s", exc)

        if not ckey or ckey in seen_keys or ckey in EXCLUDED_NAMES:
            continue
        seen_keys.add(ckey)

        q_founder = urllib.parse.quote(f'"{comp}" (founder OR co-founder OR CTO OR "engineering lead")')
        founder_url = f"https://www.linkedin.com/search/results/people/?keywords={q_founder}"
        email_url = "https://www.google.com/search?q=" + urllib.parse.quote(f'"{comp}" founder OR careers email OR "@"')
        subj, body, followup = build_funding_cold_email(comp, round_label, amount, one_liner)
        gmail_url = _build_gmail_compose_url(subj, body)

        exists = conn.execute("SELECT 1 FROM seed_funding_leads WHERE company_key = ?", (ckey,)).fetchone()
        if exists is None:
            conn.execute(
                """
                INSERT INTO seed_funding_leads (
                    company_key, company_name, round_label, amount, one_liner, headline,
                    article_url, source_feed, published_at, founder_search_url, email_search_url,
                    gmail_compose_url, email_subject, email_body, followup_msg,
                    outreach_status, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
                """,
                (
                    ckey, comp, round_label, amount, one_liner, title,
                    it.get("url") or "", it.get("feed") or "", it.get("published_at") or "",
                    founder_url, email_url, gmail_url, subj, body, followup, now_iso,
                ),
            )
            new_leads += 1
        else:
            # Preserve user's edited email_body, contact_email, outreach_status, sent_at, followup_due_at, notes
            conn.execute(
                """
                UPDATE seed_funding_leads
                SET published_at = CASE WHEN excluded_pub != '' THEN excluded_pub ELSE published_at END,
                    synced_at = ?
                WHERE company_key = ?
                """.replace("excluded_pub", "?"),
                (it.get("published_at") or "", it.get("published_at") or "", now_iso, ckey),
            )
        saved += 1

    conn.commit()
    return {"checked_items": len(raw_items), "saved_leads": saved, "new_leads": new_leads}


def run_seed_funding_scan(
    *,
    db_path: Path | str | None = None,
    max_age_days: int = 14,
    use_llm: bool = False,
) -> dict[str, Any]:
    raw_items = fetch_rss_items(max_age_days=max_age_days)
    if not raw_items:
        return {"status": "error", "message": "No RSS items returned", "found": 0, "new": 0}
    conn = get_db_conn(db_path or DB_PATH)
    try:
        stats = save_funding_leads(conn, raw_items, use_llm=use_llm)
    finally:
        conn.close()
    return {"status": "ok", "found": stats["saved_leads"], "new": stats["new_leads"], **stats}


def list_funding_leads(
    db_path: Path | str | None = None,
    *,
    status_filter: str = "",
    query: str = "",
    limit: int = 60,
) -> dict[str, Any]:
    conn = get_db_conn(db_path or DB_PATH)
    try:
        ensure_funding_schema(conn)
        now_iso = _utc_now_iso()
        clauses = ["1=1"]
        params: list[Any] = []
        if status_filter == "followup_due":
            clauses.append("outreach_status = 'sent' AND followup_due_at != '' AND followup_due_at <= ?")
            params.append(now_iso)
        elif status_filter.strip() and status_filter in VALID_FUNDING_STATUSES:
            clauses.append("outreach_status = ?")
            params.append(status_filter.strip())
        if query.strip():
            like = f"%{query.strip().lower()}%"
            clauses.append("(lower(company_name) LIKE ? OR lower(one_liner) LIKE ? OR lower(headline) LIKE ? OR lower(round_label) LIKE ?)")
            params.extend([like, like, like, like])
        params.append(max(1, min(int(limit), 150)))

        rows = conn.execute(
            f"""
            SELECT * FROM seed_funding_leads
            WHERE {' AND '.join(clauses)}
            ORDER BY
                CASE WHEN outreach_status = 'sent' AND followup_due_at != '' AND followup_due_at <= ? THEN 0 ELSE 1 END,
                published_at DESC,
                synced_at DESC
            LIMIT ?
            """,
            [now_iso, *params],
        ).fetchall()

        counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN outreach_status IN ('new', 'drafted') THEN 1 ELSE 0 END) AS ready,
                SUM(CASE WHEN outreach_status = 'sent' THEN 1 ELSE 0 END) AS sent,
                SUM(CASE WHEN outreach_status = 'sent' AND followup_due_at != '' AND followup_due_at <= ? THEN 1 ELSE 0 END) AS followup_due,
                SUM(CASE WHEN outreach_status IN ('replied', 'interview') THEN 1 ELSE 0 END) AS replied
            FROM seed_funding_leads
            """,
            (now_iso,),
        ).fetchone()
    finally:
        conn.close()

    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["is_followup_due"] = bool(
            d.get("outreach_status") == "sent"
            and d.get("followup_due_at")
            and str(d["followup_due_at"]) <= now_iso
        )
        d["gmail_compose_url"] = _build_gmail_compose_url(
            d.get("email_subject") or "",
            d.get("email_body") or "",
            d.get("contact_email") or "",
        )
        items.append(d)

    return {
        "summary": {
            "total": int(counts["total"] or 0),
            "ready": int(counts["ready"] or 0),
            "sent": int(counts["sent"] or 0),
            "followup_due": int(counts["followup_due"] or 0),
            "replied": int(counts["replied"] or 0),
        },
        "items": items,
    }


def update_funding_lead(
    company_key: str,
    *,
    outreach_status: str | None = None,
    contact_email: str | None = None,
    email_body: str | None = None,
    followup_msg: str | None = None,
    notes: str | None = None,
    db_path: Path | str | None = None,
) -> bool:
    if outreach_status is not None and outreach_status not in VALID_FUNDING_STATUSES:
        raise ValueError(f"Invalid outreach_status: {outreach_status}")
    conn = get_db_conn(db_path or DB_PATH)
    try:
        ensure_funding_schema(conn)
        updates: list[str] = []
        params: list[Any] = []
        now = _utc_now()
        if outreach_status is not None:
            updates.append("outreach_status = ?")
            params.append(outreach_status)
            if outreach_status == "sent":
                updates.append("sent_at = ?")
                params.append(now.isoformat(timespec="seconds"))
                updates.append("followup_due_at = ?")
                params.append((now + timedelta(days=4)).isoformat(timespec="seconds"))
            elif outreach_status in ("followed_up", "replied", "interview", "skipped"):
                updates.append("followup_due_at = ''")
        if contact_email is not None:
            updates.append("contact_email = ?")
            params.append(contact_email.strip())
        if email_body is not None:
            updates.append("email_body = ?")
            params.append(email_body)
        if followup_msg is not None:
            updates.append("followup_msg = ?")
            params.append(followup_msg)
        if notes is not None:
            updates.append("notes = ?")
            params.append(notes)
        if not updates:
            return False
        params.append(company_key.strip().lower())
        cur = conn.execute(
            f"UPDATE seed_funding_leads SET {', '.join(updates)} WHERE company_key = ?",
            params,
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan India/Bengaluru seed & early-stage funding news RSS feeds")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--use-llm", action="store_true")
    args = parser.parse_args(argv)
    res = run_seed_funding_scan(max_age_days=args.days, use_llm=args.use_llm)
    print(json.dumps(res, indent=2))
    return 0 if res.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
