"""ApplyPilot database layer: schema, migrations, stats, and connection helpers.

Single source of truth for the jobs table schema. All columns from every
pipeline stage are created up front so any stage can run independently
without migration ordering issues.
"""

import logging
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from applypilot.config import DB_PATH

log = logging.getLogger(__name__)

# Thread-local connection storage — each thread gets its own connection
# (required for SQLite thread safety with parallel workers)
_local = threading.local()


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Get a thread-local cached SQLite connection with WAL mode enabled.

    Each thread gets its own connection (required for SQLite thread safety).
    Connections are cached and reused within the same thread.

    Args:
        db_path: Override the default DB_PATH. Useful for testing.

    Returns:
        sqlite3.Connection configured with WAL mode and row factory.
    """
    path = str(db_path or DB_PATH)

    if not hasattr(_local, 'connections'):
        _local.connections = {}

    conn = _local.connections.get(path)
    if conn is not None:
        try:
            conn.execute("SELECT 1")
            return conn
        except sqlite3.ProgrammingError:
            pass

    conn = sqlite3.connect(path, timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.row_factory = sqlite3.Row
    _local.connections[path] = conn
    return conn


def close_connection(db_path: Path | str | None = None) -> None:
    """Close the cached connection for the current thread."""
    path = str(db_path or DB_PATH)
    if hasattr(_local, 'connections'):
        conn = _local.connections.pop(path, None)
        if conn is not None:
            conn.close()


def init_db(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Create the full jobs table with all columns from every pipeline stage.

    This is idempotent -- safe to call on every startup. Uses CREATE TABLE IF NOT EXISTS
    so it won't destroy existing data.

    Schema columns by stage:
      - Discovery:  url, title, salary, description, location, site, strategy, discovered_at
      - Enrichment: full_description, application_url, detail_scraped_at, detail_error
      - Scoring:    fit_score, score_reasoning, scored_at
      - Tailoring:  tailored_resume_path, tailored_at, tailor_attempts
      - Cover:      cover_letter_path, cover_letter_at, cover_attempts
      - Apply:      applied_at, apply_status, apply_error, apply_attempts,
                   agent_id, last_attempted_at, apply_duration_ms, apply_task_id,
                   verification_confidence

    Args:
        db_path: Override the default DB_PATH.

    Returns:
        sqlite3.Connection with the schema initialized.
    """
    path = db_path or DB_PATH

    # Ensure parent directory exists
    Path(path).parent.mkdir(parents=True, exist_ok=True)

    conn = get_connection(path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            -- Discovery stage (smart_extract / job_search)
            url                   TEXT PRIMARY KEY,
            title                 TEXT,
            salary                TEXT,
            description           TEXT,
            location              TEXT,
            site                  TEXT,
            strategy              TEXT,
            discovered_at         TEXT,

            -- Enrichment stage (detail_scraper)
            full_description      TEXT,
            application_url       TEXT,
            detail_scraped_at     TEXT,
            detail_error          TEXT,

            -- Scoring stage (job_scorer)
            fit_score             INTEGER,
            score_reasoning       TEXT,
            scored_at             TEXT,

            -- Tailoring stage (resume tailor)
            tailored_resume_path  TEXT,
            tailored_at           TEXT,
            tailor_attempts       INTEGER DEFAULT 0,

            -- Cover letter stage
            cover_letter_path     TEXT,
            cover_letter_at       TEXT,
            cover_attempts        INTEGER DEFAULT 0,

            -- Application stage
            applied_at            TEXT,
            apply_status          TEXT,
            apply_error           TEXT,
            apply_attempts        INTEGER DEFAULT 0,
            agent_id              TEXT,
            last_attempted_at     TEXT,
            apply_duration_ms     INTEGER,
            apply_task_id         TEXT,
            verification_confidence TEXT,
            recruiter_email       TEXT
        )
    """)
    conn.commit()

    # Run migrations for any columns added after initial schema
    ensure_columns(conn)
    init_auxiliary_tables(conn)
    init_referral_followup_state(conn)
    init_funding_leads_table(conn)
    try:
        from applypilot.networking.cold_email_tracker import init_cold_email_tables
        init_cold_email_tables(conn)
    except Exception:
        pass

    return conn


def init_referral_followup_state(conn: sqlite3.Connection) -> None:
    """Initialize referral_followup_state table and indexes."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS referral_followup_state (
            job_id TEXT PRIMARY KEY,
            canonical_hash TEXT NOT NULL,
            company TEXT NOT NULL,
            title TEXT NOT NULL,
            job_url TEXT,
            is_tier_1 INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            email_used TEXT NOT NULL,
            contact_name TEXT DEFAULT '',
            contact_handle TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            last_action_at TEXT NOT NULL,
            followup_count INTEGER NOT NULL DEFAULT 0,
            next_due_at TEXT
        );
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_rfs_canonical_hash ON referral_followup_state(canonical_hash);
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_rfs_status_due ON referral_followup_state(status, next_due_at);
    """)
    conn.commit()


def compute_canonical_hash(company: str, title: str, location: str) -> str:
    """Compute canonical hash for deduplication.

    Canonical fingerprint:
    sha256(norm_company + ":" + norm_title + ":" + norm_loc)[:16]
    Strips non-alphanumerics, lowercases, normalizes remote vs city prefix ([:10]).
    """
    import hashlib

    # Normalize company: lowercase, strip common entity suffixes like "india", "pvt", "ltd", "technologies"
    comp_clean = (company or "").lower()
    for suff in ["india", "private", "pvt", "limited", "ltd", "technologies", "technology", "software", "solutions", "corp", "inc"]:
        comp_clean = re.sub(rf"\b{suff}\b", "", comp_clean)
    norm_company = re.sub(r"[^a-z0-9]", "", comp_clean)

    # Normalize title: roman numerals to digits (ii -> 2, iii -> 3, iv -> 4), strip non-alphanumerics
    title_clean = (title or "").lower()
    # word boundaries for roman numerals
    title_clean = re.sub(r"\biii\b", "3", title_clean)
    title_clean = re.sub(r"\bii\b", "2", title_clean)
    title_clean = re.sub(r"\biv\b", "4", title_clean)
    title_clean = re.sub(r"\bi\b", "1", title_clean)
    norm_title = re.sub(r"[^a-z0-9]", "", title_clean)

    # Normalize location: if contains remote, normalize to remote;
    # handle common cities: bengaluru <-> bangalore -> blr / bengaluru
    loc_clean = (location or "").lower()
    if "remote" in loc_clean:
        norm_loc = "remote"
    elif "bengaluru" in loc_clean or "bangalore" in loc_clean:
        norm_loc = "bangalore"[:10]
    else:
        norm_loc = re.sub(r"[^a-z0-9]", "", loc_clean)[:10]

    raw = f"{norm_company}:{norm_title}:{norm_loc}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def job_hash_exists(conn: sqlite3.Connection, canonical_hash: str) -> str | None:
    """Check if canonical_hash exists in referral_followup_state, returning job_id if present."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT job_id FROM referral_followup_state WHERE canonical_hash = ? LIMIT 1",
        (canonical_hash,)
    )
    row = cursor.fetchone()
    if row:
        return row[0] if isinstance(row, tuple) else row["job_id"]
    return None


# Complete column registry: column_name -> SQL type with optional default.
# This is the single source of truth. Adding a column here is all that's needed
# for it to appear in both new databases and migrated ones.
_ALL_COLUMNS: dict[str, str] = {
    # Discovery
    "url": "TEXT PRIMARY KEY",
    "title": "TEXT",
    "salary": "TEXT",
    "description": "TEXT",
    "location": "TEXT",
    "site": "TEXT",
    "strategy": "TEXT",
    "discovered_at": "TEXT",
    # Enrichment
    "full_description": "TEXT",
    "application_url": "TEXT",
    "detail_scraped_at": "TEXT",
    "detail_error": "TEXT",
    # Scoring
    "fit_score": "INTEGER",
    "score_reasoning": "TEXT",
    "scored_at": "TEXT",
    # Tailoring
    "tailored_resume_path": "TEXT",
    "tailored_at": "TEXT",
    "tailor_attempts": "INTEGER DEFAULT 0",
    # Cover letter
    "cover_letter_path": "TEXT",
    "cover_letter_at": "TEXT",
    "cover_attempts": "INTEGER DEFAULT 0",
    # Application
    "applied_at": "TEXT",
    "apply_status": "TEXT",
    "apply_error": "TEXT",
    "apply_attempts": "INTEGER DEFAULT 0",
    "agent_id": "TEXT",
    "last_attempted_at": "TEXT",
    "apply_duration_ms": "INTEGER",
    "apply_task_id": "TEXT",
    "verification_confidence": "TEXT",
    "recruiter_email": "TEXT",
    "half_applied_at": "TEXT",
    "application_stage": "TEXT",
    "calendar_event_id": "TEXT",
    "calendar_event_link": "TEXT",
    "num_applicants": "INTEGER",
    "ignore_reason": "TEXT",
    "required_skills": "TEXT",
    "matched_profile": "TEXT",
    "channel_bucket": "TEXT",
}


def init_auxiliary_tables(conn: sqlite3.Connection) -> None:
    """Initialize user activity logs and interview calls tables."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_activity_logs (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id        TEXT,
            date              TEXT,
            action            TEXT,
            duration_seconds  INTEGER DEFAULT 0,
            timestamp         TEXT,
            metadata          TEXT
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS interview_calls_log (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            company           TEXT,
            role_title        TEXT,
            call_type         TEXT,
            date_received     TEXT,
            scheduled_at      TEXT,
            recruiter_name    TEXT,
            recruiter_contact TEXT,
            notes             TEXT,
            calendar_event_id TEXT,
            calendar_event_link TEXT,
            gsheet_synced     INTEGER DEFAULT 0,
            created_at        TEXT
        )
    """)

    try:
        conn.execute("ALTER TABLE application_responses ADD COLUMN calendar_event_id TEXT")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE application_responses ADD COLUMN calendar_event_link TEXT")
    except Exception:
        pass

    conn.commit()


def ensure_columns(conn: sqlite3.Connection | None = None) -> list[str]:
    """Add any missing columns to the jobs table (forward migration).

    Reads the current table schema via PRAGMA table_info and compares against
    the full column registry. Any missing columns are added with ALTER TABLE.

    This makes it safe to upgrade the database from any previous version --
    columns are only added, never removed or renamed.

    Args:
        conn: Database connection. Uses get_connection() if None.

    Returns:
        List of column names that were added (empty if schema was already current).
    """
    if conn is None:
        conn = get_connection()

    existing = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    added = []

    for col, dtype in _ALL_COLUMNS.items():
        if col not in existing:
            # PRIMARY KEY columns can't be added via ALTER TABLE, but url
            # is always created with the table itself so this is safe
            if "PRIMARY KEY" in dtype:
                continue
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {dtype}")
            added.append(col)

    if added:
        conn.commit()

    return added


def get_stats(conn: sqlite3.Connection | None = None) -> dict:
    """Return job counts by pipeline stage.

    Provides a snapshot of how many jobs are at each stage, useful for
    dashboard display and pipeline progress tracking.

    Args:
        conn: Database connection. Uses get_connection() if None.

    Returns:
        Dictionary with keys:
            total, by_site, pending_detail, with_description,
            scored, unscored, tailored, untailored_eligible,
            with_cover_letter, applied, score_distribution
    """
    if conn is None:
        conn = get_connection()

    stats: dict = {}

    # Total jobs
    stats["total"] = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    # By site breakdown
    rows = conn.execute(
        "SELECT site, COUNT(*) as cnt FROM jobs GROUP BY site ORDER BY cnt DESC"
    ).fetchall()
    stats["by_site"] = [(row[0], row[1]) for row in rows]

    # Enrichment stage
    stats["pending_detail"] = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE detail_scraped_at IS NULL"
    ).fetchone()[0]

    stats["with_description"] = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE full_description IS NOT NULL"
    ).fetchone()[0]

    stats["detail_errors"] = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE detail_error IS NOT NULL"
    ).fetchone()[0]

    # Scoring stage
    stats["scored"] = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE fit_score IS NOT NULL"
    ).fetchone()[0]

    stats["unscored"] = conn.execute(
        "SELECT COUNT(*) FROM jobs "
        "WHERE full_description IS NOT NULL AND fit_score IS NULL"
    ).fetchone()[0]

    # Score distribution
    dist_rows = conn.execute(
        "SELECT fit_score, COUNT(*) as cnt FROM jobs "
        "WHERE fit_score IS NOT NULL "
        "GROUP BY fit_score ORDER BY fit_score DESC"
    ).fetchall()
    stats["score_distribution"] = [(row[0], row[1]) for row in dist_rows]

    # Tailoring stage
    stats["tailored"] = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE tailored_resume_path IS NOT NULL"
    ).fetchone()[0]

    stats["untailored_eligible"] = conn.execute(
        "SELECT COUNT(*) FROM jobs "
        "WHERE fit_score >= 7 AND full_description IS NOT NULL "
        "AND tailored_resume_path IS NULL"
    ).fetchone()[0]

    stats["tailor_exhausted"] = conn.execute(
        "SELECT COUNT(*) FROM jobs "
        "WHERE COALESCE(tailor_attempts, 0) >= 5 "
        "AND tailored_resume_path IS NULL"
    ).fetchone()[0]

    # Cover letter stage
    stats["with_cover_letter"] = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE cover_letter_path IS NOT NULL"
    ).fetchone()[0]

    stats["cover_exhausted"] = conn.execute(
        "SELECT COUNT(*) FROM jobs "
        "WHERE COALESCE(cover_attempts, 0) >= 5 "
        "AND (cover_letter_path IS NULL OR cover_letter_path = '')"
    ).fetchone()[0]

    # Application stage
    stats["applied"] = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE applied_at IS NOT NULL"
    ).fetchone()[0]

    stats["apply_errors"] = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE apply_error IS NOT NULL"
    ).fetchone()[0]

    stats["ready_to_apply"] = conn.execute(
        "SELECT COUNT(*) FROM jobs "
        "WHERE tailored_resume_path IS NOT NULL "
        "AND applied_at IS NULL "
        "AND application_url IS NOT NULL"
    ).fetchone()[0]

    return stats



def normalize_company(name: str | None) -> str:
    """Normalize company name for cross-source matching."""
    if not name:
        return ""
    n = name.lower().strip()
    for drop in ("systems", "technologies", "technology", "global tech", "corporation", "corp", "inc", "ltd", "private", "pvt", "llc"):
        n = re.sub(r"\b" + drop + r"\b", "", n)
    return re.sub(r"[^\w]", "", n)


def normalize_title(title: str | None) -> str:
    """Normalize job title for cross-source matching."""
    if not title:
        return ""
    t = title.lower().strip()
    # Remove common brackets/tags like (Backend), [Hybrid]
    t = re.sub(r"\(.*?\)", "", t)
    t = re.sub(r"\[.*?\]", "", t)
    t = re.sub(r"[-–|].*$", "", t)
    return re.sub(r"[^\w]", "", t)


def normalize_loc(loc: str | None) -> str:
    """Normalize location for cross-source matching."""
    if not loc:
        return ""
    l = loc.lower().strip()
    if "bangalore" in l or "bengaluru" in l:
        return "bengaluru"
    if "pune" in l:
        return "pune"
    if "hyderabad" in l:
        return "hyderabad"
    if "remote" in l:
        return "remote"
    if "mumbai" in l:
        return "mumbai"
    return re.sub(r"[^\w]", "", l)[:8]


def store_jobs_deduped(conn: sqlite3.Connection, jobs: list[dict],
                       site: str, strategy: str,
                       now_time: datetime | str | None = None) -> tuple[int, int, int]:
    """Store discovered jobs with cross-source deduplication.

    Deduplicates by:
      1. Exact URL
      2. Normalized (Company + Title + Location)

    If a cross-source duplicate is found, the existing record is updated with
    application_url and full_description if available, avoiding duplicate applications.

    Returns:
        (new_count, url_dupe_count, cross_source_dupe_count)
    """
    if now_time is not None:
        now = now_time.isoformat() if isinstance(now_time, datetime) else str(now_time)
    else:
        now = datetime.now(timezone.utc).isoformat()
    new = 0
    url_dupes = 0
    cross_dupes = 0

    for job in jobs:
        url = job.get("url")
        if not url:
            continue

        raw_title = job.get("title", "")
        raw_loc = job.get("location", "")
        job_site = job.get("site") or site
        full_desc = job.get("full_description")
        app_url = job.get("application_url") or url

        # 1. Check exact URL dupe
        existing = conn.execute("SELECT url FROM jobs WHERE url = ?", (url,)).fetchone()
        if existing:
            url_dupes += 1
            continue

        # 2. Check cross-source match on (normalized site + title + location)
        norm_c = normalize_company(job_site)
        norm_t = normalize_title(raw_title)
        norm_l = normalize_loc(raw_loc)

        cross_match = None
        if norm_c and norm_t:
            # Query candidate rows with similar site
            rows = conn.execute("SELECT url, site, title, location, full_description, application_url FROM jobs").fetchall()
            for r_url, r_site, r_title, r_loc, r_desc, r_app in rows:
                if normalize_company(r_site) == norm_c and normalize_title(r_title) == norm_t:
                    # Check location compatibility
                    if not norm_l or not normalize_loc(r_loc) or norm_l == normalize_loc(r_loc):
                        cross_match = (r_url, r_desc, r_app)
                        break

        if cross_match:
            cross_dupes += 1
            m_url, m_desc, m_app = cross_match
            # Enrich existing record if new info is available
            updates = []
            params = []
            if full_desc and not m_desc:
                updates.append("full_description = ?")
                params.append(full_desc)
            if app_url and not m_app:
                updates.append("application_url = ?")
                params.append(app_url)
            if updates:
                params.append(m_url)
                conn.execute(f"UPDATE jobs SET {', '.join(updates)} WHERE url = ?", tuple(params))
            continue

        # 3. Insert new unique job
        try:
            conn.execute(
                "INSERT INTO jobs (url, title, salary, description, location, site, strategy, discovered_at, full_description, application_url, recruiter_email, fit_score) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (url, raw_title, job.get("salary"), job.get("description"),
                 raw_loc, job_site, strategy, now, full_desc, app_url, job.get("recruiter_email"), job.get("fit_score")),
            )
            new += 1
            try:
                from applypilot.config import is_tier_1_employer
                from applypilot.networking.followup_engine import ReferralFollowUpEngine

                fe = ReferralFollowUpEngine(db_path=conn)
                fe.register_job(
                    job_id=url,
                    company=job_site,
                    title=raw_title,
                    job_url=app_url or url,
                    location=raw_loc or "",
                    is_tier_1=is_tier_1_employer(job_site),
                    now=now,
                )
            except Exception as fe_err:
                log.warning("Followup engine auto-registration warning for %s: %s", url, fe_err)
        except sqlite3.IntegrityError:
            url_dupes += 1

    conn.commit()
    return new, url_dupes, cross_dupes

def store_jobs(conn: sqlite3.Connection, jobs: list[dict],
               site: str, strategy: str,
               now_time: datetime | str | None = None) -> tuple[int, int]:
    """Store discovered jobs, skipping duplicates by URL.

    Args:
        conn: Database connection.
        jobs: List of job dicts with keys: url, title, salary, description, location.
        site: Source site name (e.g. "RemoteOK", "Dice").
        strategy: Extraction strategy used (e.g. "json_ld", "api_response", "css_selectors").

    Returns:
        Tuple of (new_count, duplicate_count).
    """
    if now_time is not None:
        now = now_time.isoformat() if isinstance(now_time, datetime) else str(now_time)
    else:
        now = datetime.now(timezone.utc).isoformat()
    new = 0
    existing = 0

    for job in jobs:
        url = job.get("url")
        if not url:
            continue
        try:
            conn.execute(
                "INSERT INTO jobs (url, title, salary, description, location, site, strategy, discovered_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (url, job.get("title"), job.get("salary"), job.get("description"),
                 job.get("location"), site, strategy, now),
            )
            new += 1
            try:
                from applypilot.config import is_tier_1_employer
                from applypilot.networking.followup_engine import ReferralFollowUpEngine

                fe = ReferralFollowUpEngine(db_path=conn)
                fe.register_job(
                    job_id=url,
                    company=site,
                    title=job.get("title") or "",
                    job_url=job.get("application_url") or url,
                    location=job.get("location") or "",
                    is_tier_1=is_tier_1_employer(site),
                    now=now,
                )
            except Exception as fe_err:
                log.warning("Followup engine auto-registration warning for %s: %s", url, fe_err)
        except sqlite3.IntegrityError:
            existing += 1

    conn.commit()
    return new, existing


def get_jobs_by_stage(conn: sqlite3.Connection | None = None,
                      stage: str = "discovered",
                      min_score: int | None = None,
                      limit: int = 100) -> list[dict]:
    """Fetch jobs filtered by pipeline stage.

    Args:
        conn: Database connection. Uses get_connection() if None.
        stage: One of "discovered", "enriched", "scored", "tailored", "applied".
        min_score: Minimum fit_score filter (only relevant for scored+ stages).
        limit: Maximum number of rows to return.

    Returns:
        List of job dicts.
    """
    if conn is None:
        conn = get_connection()

    conditions = {
        "discovered": "1=1",
        "pending_detail": "detail_scraped_at IS NULL",
        "enriched": "full_description IS NOT NULL",
        "pending_score": "full_description IS NOT NULL AND fit_score IS NULL",
        "scored": "fit_score IS NOT NULL",
        "pending_tailor": (
            "fit_score >= ? AND full_description IS NOT NULL "
            "AND tailored_resume_path IS NULL AND COALESCE(tailor_attempts, 0) < 5"
        ),
        "tailored": "tailored_resume_path IS NOT NULL",
        "pending_apply": (
            "tailored_resume_path IS NOT NULL AND applied_at IS NULL "
            "AND application_url IS NOT NULL"
        ),
        "applied": "applied_at IS NOT NULL",
    }

    where = conditions.get(stage, "1=1")
    params: list = []

    if "?" in where and min_score is not None:
        params.append(min_score)
    elif "?" in where:
        params.append(7)  # default min_score

    if min_score is not None and "fit_score" not in where and stage in ("scored", "tailored", "applied"):
        where += " AND fit_score >= ?"
        params.append(min_score)

    query = f"SELECT * FROM jobs WHERE {where} ORDER BY fit_score DESC NULLS LAST, discovered_at DESC"
    if limit > 0:
        query += " LIMIT ?"
        params.append(limit)

    rows = conn.execute(query, params).fetchall()

    # Convert sqlite3.Row objects to dicts
    if rows:
        columns = rows[0].keys()
        return [dict(zip(columns, row)) for row in rows]
    return []


def prune_old_jobs(days: int = 15, conn: "sqlite3.Connection | None" = None) -> dict:
    """Delete stale jobs that are older than `days` days and not in an active pipeline state.

    Safe states that are NEVER pruned regardless of age:
      applied, interview, asked_referral, approved, offer, half_applied

    Args:
        days: Age threshold in days. Rows with discovered_at older than this are deleted.
        conn: Optional connection. Uses get_connection() if None.

    Returns:
        dict with keys: deleted (int), threshold_date (str)
    """
    if conn is None:
        conn = get_connection()

    threshold = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    # Build threshold ISO string; SQLite stores TEXT in ISO format
    from datetime import timedelta
    cutoff = (threshold - timedelta(days=days)).isoformat()

    safe_statuses = ("applied", "interview", "asked_referral", "approved", "offer", "half_applied")
    placeholders = ",".join("?" * len(safe_statuses))

    result = conn.execute(
        f"""DELETE FROM jobs
            WHERE discovered_at < ?
              AND (apply_status IS NULL OR apply_status NOT IN ({placeholders}))
        """,
        (cutoff, *safe_statuses)
    )
    conn.commit()
    deleted = result.rowcount
    log.info("prune_old_jobs: removed %d stale jobs older than %d days (cutoff=%s)", deleted, days, cutoff)
    return {"deleted": deleted, "threshold_date": cutoff, "days": days}


def init_funding_leads_table(conn: sqlite3.Connection) -> None:
    """Initialize funding_leads table for startup radar."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS funding_leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_hash TEXT UNIQUE NOT NULL,
            company TEXT NOT NULL,
            source TEXT NOT NULL,
            headline TEXT NOT NULL,
            article_url TEXT NOT NULL,
            round_amount TEXT DEFAULT '',
            product_focus TEXT DEFAULT '',
            target_team_pitch TEXT DEFAULT '',
            ats_provider TEXT DEFAULT '',
            ats_slug TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'NEW',
            discovered_at TEXT NOT NULL
        )
    """)
    conn.commit()
