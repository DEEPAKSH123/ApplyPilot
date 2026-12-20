"""Paste-any-job-link checker: Fetch JD -> Rate /10 -> Auto-Tailor PDF -> Referral + Warm Matches.

Handles links Deepak finds manually on WhatsApp, Telegram, LinkedIn, X, or career sites
that automated scrapers might miss.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from applypilot.config import APP_DIR, DB_PATH, RESUME_PATH
from applypilot.multi_agent.accepted_followup import _norm_company
from applypilot.multi_agent.agent_scout import is_valid_http_url
from applypilot.multi_agent.auto_pipeline import (
    HTTP_HEADERS,
    JobFitRating,
    _deterministic_fit_rating,
    _utc_now_iso,
    build_linkedin_people_url,
    build_referral_message,
    fetch_job_description_http,
    get_db_conn,
    strip_html_clean,
)
from applypilot.multi_agent.contracts import call_gemini_structured, get_genai_client

log = logging.getLogger(__name__)


class _ExtractedJobMeta(BaseModel):
    title: str
    company: str
    location: str = ""


def _fetch_structured_meta(url: str) -> dict[str, str]:
    """Extract clean {title, company, location, full_description} from known ATS APIs or HTML."""
    meta = {"title": "", "company": "", "location": "", "full_description": ""}
    if not is_valid_http_url(url):
        return meta

    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    try:
        with httpx.Client(headers=HTTP_HEADERS, timeout=12.0, follow_redirects=True) as http:
            # Greenhouse (direct boards URL OR custom domain with ?gh_jid=...)
            gh_id = (qs.get("gh_jid") or [None])[0]
            gh_slug = None
            m_gh = re.search(r"greenhouse\.io/([^/]+)/jobs/(\d+)", url, re.I)
            if m_gh:
                gh_slug, gh_id = m_gh.group(1), m_gh.group(2)
            elif gh_id:
                host = parsed.netloc.lower().replace("www.", "")
                gh_slug = re.sub(r"[^a-z0-9]+", "", host.split(".")[0])
            if gh_slug and gh_id:
                r = http.get(f"https://boards-api.greenhouse.io/v1/boards/{gh_slug}/jobs/{gh_id}")
                if r.status_code == 200:
                    d = r.json()
                    loc_obj = d.get("location") or {}
                    meta["title"] = str(d.get("title") or "").strip()
                    meta["company"] = str(d.get("company_name") or gh_slug).strip()
                    meta["location"] = str(loc_obj.get("name") if isinstance(loc_obj, dict) else loc_obj).strip()
                    meta["full_description"] = strip_html_clean(d.get("content") or "")[:12000]
                    return meta

            # Lever
            m_lev = re.search(r"jobs\.lever\.co/([^/]+)/([a-f0-9-]+)", url, re.I)
            if m_lev:
                slug, jid = m_lev.group(1), m_lev.group(2)
                for base in ("https://api.lever.co", "https://api.eu.lever.co"):
                    r = http.get(f"{base}/v0/postings/{slug}/{jid}")
                    if r.status_code == 200:
                        d = r.json()
                        cats = d.get("categories") or {}
                        parts = [d.get("descriptionPlain") or strip_html_clean(d.get("description") or "")]
                        for lst in (d.get("lists") or []):
                            parts.append(str(lst.get("text") or ""))
                            parts.append(strip_html_clean(str(lst.get("content") or "")))
                        meta["title"] = str(d.get("text") or "").strip()
                        meta["company"] = slug.replace("-", " ").title()
                        meta["location"] = str(cats.get("location") or "").strip()
                        meta["full_description"] = "\n\n".join(p for p in parts if p).strip()[:12000]
                        return meta

            # SmartRecruiters
            m_sr = re.search(r"jobs\.smartrecruiters\.com/([^/]+)/(\d+)", url, re.I)
            if m_sr:
                slug, jid = m_sr.group(1), m_sr.group(2)
                r = http.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{jid}")
                if r.status_code == 200:
                    d = r.json()
                    lo = d.get("location") or {}
                    sections = (d.get("jobAd") or {}).get("sections") or {}
                    desc = "\n\n".join(strip_html_clean(s.get("text") or "") for s in sections.values() if isinstance(s, dict))
                    meta["title"] = str(d.get("name") or "").strip()
                    meta["company"] = str((d.get("company") or {}).get("name") or slug).strip()
                    meta["location"] = ", ".join(x for x in (lo.get("city"), lo.get("country")) if x)
                    meta["full_description"] = desc[:12000]
                    return meta

            # Ashby
            m_ash = re.search(r"jobs\.ashbyhq\.com/([^/]+)/([a-f0-9-]+)", url, re.I)
            if m_ash:
                slug, jid = m_ash.group(1), m_ash.group(2)
                r = http.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
                if r.status_code == 200:
                    for j in (r.json().get("jobs") or []):
                        if str(j.get("id")) == jid:
                            meta["title"] = str(j.get("title") or "").strip()
                            meta["company"] = slug.replace("-", " ").title()
                            meta["location"] = str(j.get("location") or "").strip()
                            meta["full_description"] = (j.get("descriptionPlain") or strip_html_clean(j.get("descriptionHtml") or ""))[:12000]
                            return meta

            # Fallback: generic HTML title + JSON-LD + JD fetcher
            meta["full_description"] = fetch_job_description_http(url, client=http)
            r = http.get(url)
            if r.status_code == 200 and r.text:
                m_t = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.I | re.S)
                if m_t:
                    raw_title = strip_html_clean(m_t.group(1))
                    meta["title"] = raw_title.split(" | ")[0].split(" - ")[0][:120].strip()
                for m_ld in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', r.text, re.I | re.S):
                    try:
                        blob = json.loads(m_ld.group(1).strip())
                        for it in (blob if isinstance(blob, list) else [blob]):
                            if isinstance(it, dict) and "JobPosting" in str(it.get("@type") or ""):
                                meta["title"] = str(it.get("title") or meta["title"]).strip()
                                org = it.get("hiringOrganization") or {}
                                if isinstance(org, dict) and org.get("name"):
                                    meta["company"] = str(org["name"]).strip()
                                jl = it.get("jobLocation") or {}
                                if isinstance(jl, list) and jl:
                                    jl = jl[0]
                                addr = (jl.get("address") or {}) if isinstance(jl, dict) else {}
                                if isinstance(addr, dict):
                                    meta["location"] = ", ".join(x for x in (addr.get("addressLocality"), addr.get("addressCountry")) if x)
                                if not meta["full_description"] and it.get("description"):
                                    meta["full_description"] = strip_html_clean(it["description"])[:12000]
                                return meta
                    except Exception:
                        continue
    except Exception as exc:
        log.debug("Meta fetch warning for %s: %s", url, exc)

    if not meta["company"]:
        host = parsed.netloc.lower().replace("www.", "")
        meta["company"] = host.split(".")[0].title() if host else "Company"
    return meta


def _find_warm_accepted_connections(conn: Any, company: str) -> list[dict[str, str]]:
    """Return any LinkedIn connections accepted in last 24d at the exact same company."""
    norm_c = _norm_company(company)
    if not norm_c or len(norm_c) < 2:
        return []
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='linkedin_accepted_connections'"
    ).fetchone()
    if not has_tbl:
        return []
    rows = conn.execute(
        "SELECT person_name, profile_url, company, headline, connected_label, msg_status FROM linkedin_accepted_connections WHERE company != ''"
    ).fetchall()
    hits = []
    for r in rows:
        if _norm_company(r["company"]) == norm_c:
            hits.append(dict(r))
    return hits


def check_job_link(
    url: str,
    *,
    pasted_jd: str = "",
    threshold: int = 7,
    auto_tailor: bool = True,
    use_llm: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Check a single user-provided job link: Fetch JD -> Rate /10 -> Tailor PDF -> Referral + Warm Matches."""
    clean_url = (url or "").strip()
    if not is_valid_http_url(clean_url):
        return {"status": "error", "message": "Please paste a valid http:// or https:// job link."}

    meta = _fetch_structured_meta(clean_url)
    jd = (pasted_jd or "").strip() or meta["full_description"]
    title = meta["title"]
    company = meta["company"]
    location = meta["location"]

    if not jd or len(jd) < 80:
        return {
            "status": "needs_jd",
            "message": "This site blocked automatic JD reading. Paste the job description text in the box below and click Check again.",
            "url": clean_url,
            "title": title,
            "company": company,
        }

    client = get_genai_client() if use_llm else None

    # Clean up title/company/location via Gemini if missing or looked like a domain slug
    if client is not None and (not title or company.lower() in ("jobs", "careers", "boards", "linkedin", "company")):
        try:
            ext = call_gemini_structured(
                client,
                f"Extract exact job title, company name, and location from this posting.\nURL: {clean_url}\nTEXT:\n{jd[:2500]}",
                _ExtractedJobMeta,
                temperature=0.0,
            )
            title = ext.title.strip() or title
            company = ext.company.strip() or company
            location = ext.location.strip() or location
        except Exception:
            pass

    title = title or "Software Engineer"
    company = company or "Company"
    resume_text = RESUME_PATH.read_text(encoding="utf-8") if RESUME_PATH.is_file() else ""

    rating: JobFitRating | None = None
    if client is not None:
        prompt = (
            "Evaluate this job strictly against the candidate resume for a 2-YOE Backend Engineer (Meesho).\n"
            "Score 1-10 (9-10 strong backend/payments/lending/distributed match 0-4 YOE; 7-8 Good Fit; 5-6 Maybe; 1-4 Not a Fit).\n"
            "verdict MUST be 'Good Fit' (>=7), 'Maybe' (5-6), or 'Not a Fit' (<=4). Give 2 crisp sentences.\n\n"
            f"RESUME:\n{resume_text[:4500]}\n\n"
            f"JOB:\nTitle: {title}\nCompany: {company}\nLocation: {location}\nDescription:\n{jd[:6500]}"
        )
        try:
            rating = call_gemini_structured(client, prompt, JobFitRating, temperature=0.15)
            rating.verdict = "Good Fit" if rating.fit_score >= 7 else ("Maybe" if rating.fit_score >= 5 else "Not a Fit")
        except Exception as exc:
            log.warning("Link checker LLM rating fallback: %s", exc)

    if rating is None:
        rating = _deterministic_fit_rating(title, location, jd)

    ref_msg = build_referral_message(title, company, rating.matched_skills)
    people_url = build_linkedin_people_url(company)
    now = _utc_now_iso()

    conn = get_db_conn(db_path or DB_PATH)
    try:
        existing = conn.execute(
            "SELECT rowid, tailored_resume_path FROM jobs WHERE url = ? OR application_url = ? LIMIT 1",
            (clean_url, clean_url),
        ).fetchone()
        if existing:
            rowid = int(existing["rowid"])
            existing_pdf = (existing["tailored_resume_path"] or "").strip()
            conn.execute(
                """
                UPDATE jobs SET title=?, site=?, location=?, full_description=?, description=?,
                                fit_score=?, score_reasoning=?, scored_at=?, required_skills=?,
                                detail_scraped_at=?, apply_status=CASE WHEN apply_status='ignored' THEN NULL ELSE apply_status END
                WHERE rowid=?
                """,
                (title, company, location, jd[:12000], jd[:500], rating.fit_score, rating.reason.strip(), now, json.dumps(rating.matched_skills), now, rowid),
            )
        else:
            existing_pdf = ""
            cur = conn.execute(
                """
                INSERT INTO jobs (
                    url, application_url, title, site, location, strategy, discovered_at,
                    full_description, description, detail_scraped_at,
                    fit_score, score_reasoning, scored_at, required_skills
                ) VALUES (?, ?, ?, ?, ?, 'manual_link', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (clean_url, clean_url, title, company, location, now, jd[:12000], jd[:500], now, rating.fit_score, rating.reason.strip(), now, json.dumps(rating.matched_skills)),
            )
            rowid = int(cur.lastrowid)

        conn.execute(
            """
            INSERT INTO job_rating_details (job_rowid, verdict, matched_skills_json, missing_skills_json, referral_message, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_rowid) DO UPDATE SET
                verdict=excluded.verdict,
                matched_skills_json=excluded.matched_skills_json,
                missing_skills_json=excluded.missing_skills_json,
                referral_message=excluded.referral_message,
                updated_at=excluded.updated_at
            """,
            (rowid, rating.verdict, json.dumps(rating.matched_skills), json.dumps(rating.missing_skills), ref_msg, now),
        )
        conn.commit()
        warm_conns = _find_warm_accepted_connections(conn, company)
    finally:
        conn.close()

    tailored_pdf_path = existing_pdf
    tailor_note = ""
    if auto_tailor and rating.fit_score >= threshold and not existing_pdf:
        try:
            from applypilot.scoring.jit_tailor import tailor_single_job
            tres = tailor_single_job(rowid)
            if tres.get("status") == "ok" and tres.get("tailored_resume_path"):
                tailored_pdf_path = str(tres["tailored_resume_path"])
                tailor_note = "Tailored resume PDF generated automatically."
            else:
                tailor_note = f"Tailoring warning: {tres.get('message')}"
        except Exception as exc:
            tailor_note = f"Tailoring error: {exc}"
    elif rating.fit_score < threshold:
        tailor_note = f"Skipped auto-tailor (score {rating.fit_score} < cutoff {threshold})."

    has_pdf = False
    if tailored_pdf_path:
        p = Path(tailored_pdf_path)
        has_pdf = (p if p.is_absolute() else APP_DIR / p).is_file()

    return {
        "status": "ok",
        "rowid": rowid,
        "title": title,
        "company": company,
        "location": location,
        "url": clean_url,
        "fit_score": rating.fit_score,
        "verdict": rating.verdict,
        "reason": rating.reason.strip(),
        "matched_skills": rating.matched_skills,
        "missing_skills": rating.missing_skills,
        "has_pdf": has_pdf,
        "resume_url": f"/api/resume/{rowid}" if has_pdf else "",
        "tailor_note": tailor_note,
        "linkedin_people_url": people_url,
        "referral_message": ref_msg,
        "warm_connections": warm_conns,
    }
