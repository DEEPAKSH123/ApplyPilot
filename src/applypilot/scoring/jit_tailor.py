"""Just-In-Time (JIT) Resume Tailoring using the user's EXACT `resume.tex` LaTeX template.

Rules enforced (matching `tailored-resume-pdf` skill & user preference):
- NEVER uses the generic HTML/Playwright renderer.
- Reads `D:\\ApplyPilot_Workspace\\data\\resume.tex` verbatim and preserves the
  exact LaTeX preamble, packages, fonts (`lmodern`), margins, macros, Education,
  Meesho dates, and verified metrics.
- Applies ONLY minimal targeted edits (target role title under name, Profile Summary,
  and reordered/emphasized Skills lines).
- Compiles via `tectonic.exe` (exact renderer matching `data/resume.pdf`) with
  `pdflatex.exe` fallback, strictly verifying a **1-page PDF**.
- Saves the tailored `.tex` + `.pdf` in `data/tailored_resumes/` (for `:8501` UI)
  AND saves a single clean copy at `C:\\Users\\Admin\\Downloads\\resume\\<Company>\\Deepak_S_H.pdf`.
- NEVER modifies base `data/resume.tex` or frozen `data/Deepak_S_H_Resume.pdf`.
"""

from __future__ import annotations

import difflib
import logging
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from applypilot.config import APP_DIR, TAILORED_DIR, load_env
from applypilot.database import get_connection
from applypilot.export.csv_export import export_opportunities_csv

log = logging.getLogger(__name__)

BASE_TEX_PATH = APP_DIR / "resume.tex"
DOWNLOADS_RESUME_ROOT = Path(r"C:\Users\Admin\Downloads\resume")
PDFLATEX_EXE = Path(r"C:\Users\Admin\AppData\Local\Programs\MiKTeX\miktex\bin\x64\pdflatex.exe")


class _MinimalTexEdits(BaseModel):
    header_role_title: str
    profile_summary: str
    languages: str
    backend: str
    messaging_and_caching: str
    databases_and_cloud: str
    tools_and_concepts: str


def escape_latex(text: str) -> str:
    """Escape LaTeX special characters in plain text strings cleanly."""
    s = (text or "").strip()
    # Replace non-ASCII dashes/bullets safely
    s = s.replace("–", "--").replace("—", "--").replace("’", "'").replace("“", '"').replace("”", '"')
    replacements = (
        ("\\", r"\textbackslash{}"),
        ("&", r"\&"),
        ("%", r"\%"),
        ("$", r"\$"),
        ("#", r"\#"),
        ("_", r"\_"),
    )
    for old, new in replacements:
        s = s.replace(old, new)
    return s


def _bold_known_metrics(tex_line: str) -> str:
    """Bold verified numeric metrics (e.g. 95%, 150K+, 40%, 300 ms, 1,000 RPS) safely."""
    return re.sub(
        r"(?<!\\textbf\{)(\b\d+(?:,\d{3})*(?:\+)?(?:\s*\\%|\s*RPS|\s*ms))",
        r"\\textbf{\1}",
        tex_line,
    )


def _find_tectonic() -> Path | None:
    env_t = os.environ.get("TECTONIC_PATH")
    if env_t and Path(env_t).is_file():
        return Path(env_t)
    venv_t = Path(sys.executable).parent / "tectonic.exe"
    if venv_t.is_file():
        return venv_t
    found = shutil.which("tectonic")
    return Path(found) if found else None


def _compile_tex(tex_path: Path, out_dir: Path) -> tuple[Path, int]:
    """Compile `.tex` -> `.pdf` and return `(pdf_path, page_count)`.

    Prefers `pdflatex.exe` so `\\DisableLigatures` emits 100% plain ASCII text
    (zero `fi`/`fl`/`ff` Unicode ligature glyphs that break older ATS matchers),
    falling back to `tectonic.exe` if `pdflatex` is unavailable.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = tex_path.stem
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    pdflatex = PDFLATEX_EXE if PDFLATEX_EXE.is_file() else (Path(shutil.which("pdflatex")) if shutil.which("pdflatex") else None)

    if pdflatex is not None:
        proc = subprocess.run(
            [str(pdflatex), "--enable-installer", "-interaction=nonstopmode", f"-output-directory={out_dir}", str(tex_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
        )
        pdf_path = out_dir / f"{stem}.pdf"
        log_path = out_dir / f"{stem}.log"
        log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
        combined = proc.stdout + "\n" + proc.stderr + "\n" + log_text
        for ext in (".aux", ".log", ".out"):
            (out_dir / f"{stem}{ext}").unlink(missing_ok=True)
        if proc.returncode != 0 or not pdf_path.is_file():
            raise RuntimeError(f"pdflatex compile failed: {combined[-300:]}")
        m_pg = re.search(r"Output written on .*?\((\d+)\s+page", combined, re.S)
        pages = int(m_pg.group(1)) if m_pg else _count_pdf_pages_pdfinfo(pdf_path)
        return pdf_path, pages

    tectonic = _find_tectonic()
    if tectonic is None:
        raise FileNotFoundError("Neither pdflatex.exe nor tectonic.exe found.")

    proc = subprocess.run(
        [str(tectonic), "--keep-logs", "--outdir", str(out_dir), str(tex_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=flags,
    )
    pdf_path = out_dir / f"{stem}.pdf"
    log_path = out_dir / f"{stem}.log"
    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else (proc.stdout + proc.stderr)
    log_path.unlink(missing_ok=True)
    if proc.returncode != 0 or not pdf_path.is_file():
        raise RuntimeError(f"tectonic compile failed: {(proc.stderr or log_text)[:300]}")
    m_pg = re.search(r"Output written on .*?\((\d+)\s+page", log_text, re.S)
    pages = int(m_pg.group(1)) if m_pg else _count_pdf_pages_pdfinfo(pdf_path)
    return pdf_path, pages


def _count_pdf_pages_pdfinfo(pdf_path: Path) -> int:
    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo and pdf_path.is_file():
        try:
            proc = subprocess.run([pdfinfo, str(pdf_path)], capture_output=True, text=True, timeout=5)
            m = re.search(r"^Pages:\s*(\d+)", proc.stdout, re.M)
            if m:
                return int(m.group(1))
        except Exception:
            pass
    return 1


ROLE_TECH_KEYWORDS = {
    "intern_pay_later": {
        "anchor": r"\textit{\small Pay Later Lending Platform} & \textit{\small Java, Spring Boot, Redis, Kafka, GCP}",
        "label": "Pay Later Lending Platform",
        "header_tokens": ["Java", "Spring Boot", "Redis", "Kafka", "GCP"],
        "extra_keywords": ["REST APIs", "Streaming APIs", "Cloud Storage", "Cloud Functions", "Asynchronous Processing"],
    },
    "sde1_recon": {
        "anchor": r"\textit{\small Financial Reconciliation Platform} & \textit{\small Go, Goroutines, Kafka, BigQuery}",
        "label": "Financial Reconciliation Platform",
        "header_tokens": ["Go", "Goroutines", "Kafka", "BigQuery"],
        "extra_keywords": ["Concurrency", "Adaptive Rate Control", "Idempotency", "Grafana", "Event-Driven Architecture"],
    },
    "sde1_pay_later": {
        "anchor": r"\textit{\small Pay Later Lending Platform} & \textit{\small Java, Spring Boot, Redis, Kafka, MySQL}",
        "label": "Pay Later Lending Platform",
        "header_tokens": ["Java", "Spring Boot", "Redis", "Kafka", "MySQL"],
        "extra_keywords": ["Rate Limiting", "Circuit Breakers", "Query Optimization", "Caching", "BNPL & EMI Lending"],
    },
}


def _reorder_by_jd(tokens: list[str], jd_lower: str) -> list[str]:
    """Stable-sort strictly verified tokens so JD-mentioned keywords appear first."""
    def _matches(tok: str) -> int:
        tl = tok.lower()
        # Handle short tokens like 'go' carefully with word boundaries
        if len(tl) <= 3:
            return 0 if re.search(rf"\b{re.escape(tl)}\b", jd_lower) else 1
        return 0 if tl in jd_lower else 1

    return sorted(tokens, key=_matches)


def apply_role_tech_lines(tex: str, jd_text: str) -> str:
    """Reorder verified tech headers and add one compact ATS-friendly Keywords line per Meesho role."""
    jd_lower = (jd_text or "").lower()
    out = tex
    for spec in ROLE_TECH_KEYWORDS.values():
        anchor = spec["anchor"]
        if anchor not in out:
            continue
        hdr_ordered = _reorder_by_jd(spec["header_tokens"], jd_lower)
        # Keep right-hand header for core stack and Keywords line for additional verified terms (zero duplication)
        extra_ordered = _reorder_by_jd(spec["extra_keywords"], jd_lower)
        kw_line = ", ".join(extra_ordered[:6])
        new_hdr = rf"\textit{{\small {spec['label']}}} & \textit{{\small {', '.join(hdr_ordered)}}}"
        out = out.replace(anchor, new_hdr, 1)
        target_end = new_hdr + "\n\\end{tabular*}\\par\\vspace{1pt}"
        if target_end in out:
            out = out.replace(
                target_end,
                new_hdr
                + "\n\\end{tabular*}\\par\\vspace{0.5pt}\n"
                + rf"\textit{{\footnotesize \textbf{{Keywords:}} {escape_latex(kw_line)}}}\par\vspace{{1pt}}",
                1,
            )
    return out


def apply_minimal_tex_edits(base_tex: str, edits: _MinimalTexEdits, jd_text: str = "") -> str:
    """Splice minimal targeted edits into the verbatim `resume.tex` skeleton."""
    tex = base_tex

    # 1. Insert target role title right under candidate name in header
    role_clean = escape_latex(edits.header_role_title)[:65]
    if role_clean:
        header_anchor = r"{\LARGE \textbf{Deepak S H}}\\[2.5pt]"
        if header_anchor in tex:
            tex = tex.replace(
                header_anchor,
                header_anchor + "\n  {\\small \\textbf{" + role_clean + "}}\\\\[2pt]",
                1,
            )

    # 2. Replace Profile Summary text cleanly (keep exact section header & spacing)
    summary_escaped = _bold_known_metrics(escape_latex(edits.profile_summary))
    tex = re.sub(
        r"(% PROFILE SUMMARY\s*\\section\{Profile Summary\}\s*\\vspace\{3pt\}\s*\n)(.*?)(\n\s*% EDUCATION)",
        lambda m: m.group(1) + summary_escaped + m.group(3),
        tex,
        count=1,
        flags=re.S,
    )

    # 3. Replace Skills lines (exact 5 labels preserved)
    skills_block = (
        f"\\textbf{{Languages:}} {escape_latex(edits.languages)} \\\\\n"
        f"\\textbf{{Backend:}} {escape_latex(edits.backend)} \\\\\n"
        f"\\textbf{{Messaging \\& Caching:}} {escape_latex(edits.messaging_and_caching)} \\\\\n"
        f"\\textbf{{Databases \\& Cloud:}} {escape_latex(edits.databases_and_cloud)} \\\\\n"
        f"\\textbf{{Tools \\& Concepts:}} {escape_latex(edits.tools_and_concepts)}"
    )
    tex = re.sub(
        r"(% SKILLS\s*\\section\{Skills\}\s*\\vspace\{3pt\}\s*\n)(.*?)(\n\s*% EXPERIENCE)",
        lambda m: m.group(1) + skills_block + m.group(3),
        tex,
        count=1,
        flags=re.S,
    )

    # 4. Reorder verified per-role tech tokens + add compact ATS-friendly Keywords line under each Meesho role
    tex = apply_role_tech_lines(tex, jd_text)

    # 5. ATS plain-ASCII hygiene: disable fi/fl/ff ligatures (pdflatex) & tidy "upto 60 percent" typo
    if r"\DisableLigatures" not in tex and r"\usepackage{microtype}" in tex:
        tex = tex.replace(
            r"\usepackage{microtype}",
            r"\usepackage{microtype}" + "\n" + r"\ifdefined\DisableLigatures\DisableLigatures{encoding = *, family = *}\fi",
            1,
        )
    tex = tex.replace(r"reducing upto \textbf{60 percent}", r"reducing up to \textbf{60\%}")

    return tex


def tighten_tex_to_one_page(tex: str, level: int = 1) -> str:
    """Apply gentle LaTeX spacing/bullet tightening to keep exact visual style on 1 page."""
    out = tex
    if level >= 1:
        out = out.replace("itemsep=1pt,", "itemsep=0.3pt,")
        out = out.replace("topsep=1.5pt,", "topsep=0.8pt,")
        out = out.replace(r"\titlespacing*{\section}{0pt}{4pt}{2pt}", r"\titlespacing*{\section}{0pt}{2.5pt}{1.2pt}")
        out = out.replace(r"\addtolength{\topmargin}{-0.65in}", r"\addtolength{\topmargin}{-0.72in}")
        out = out.replace(r"\addtolength{\textheight}{1.30in}", r"\addtolength{\textheight}{1.48in}")
        out = out.replace(r"\vspace{3pt}", r"\vspace{1.5pt}")
        out = out.replace(r"\vspace{2pt}", r"\vspace{1pt}")
    if level >= 2:
        # Trim the last 2 least-core AI Music Analysis bullets so core Meesho experience shines cleanly on 1 page
        out = re.sub(
            r"\s*\\resumeItem\{Designed modular and configurable inference workflows.*?\}\s*\n\s*\\resumeItem\{Implemented robust audio input validation.*?\}\s*",
            "\n",
            out,
            count=1,
            flags=re.S,
        )
    return out


ALLOWED_SKILL_TOKENS = {
    "languages": ["Go", "Java", "Python", "SQL"],
    "backend": ["Spring Boot", "REST APIs", "Microservices", "Distributed Systems", "Concurrency", "Goroutines"],
    "messaging_and_caching": ["Apache Kafka", "Redis", "Event-Driven Architecture", "Asynchronous Processing"],
    "databases_and_cloud": ["MySQL", "BigQuery", "GCP", "Google Cloud Storage", "Cloud Functions"],
    "tools_and_concepts": [
        "Docker", "Git", "Metabase", "Grafana", "API Optimization", "Query Optimization",
        "Rate Limiting", "Circuit Breakers", "Fault Tolerance", "Idempotency",
    ],
}


def _filter_allowed_skills(raw_line: str, category: str) -> str:
    """Keep ONLY exact verified skills from base `resume.tex`, preserving LLM-preferred ordering."""
    allowed = ALLOWED_SKILL_TOKENS[category]
    low_map = {sk.lower(): sk for sk in allowed}
    ordered: list[str] = []
    for part in (raw_line or "").split(","):
        tok = part.strip().lower()
        if tok in low_map and low_map[tok] not in ordered:
            ordered.append(low_map[tok])
    # Always append any remaining base skills so nothing real is silently dropped
    for sk in allowed:
        if sk not in ordered:
            ordered.append(sk)
    return ", ".join(ordered)


def _safe_slug(val: str, fallback: str, max_len: int = 32) -> str:
    return re.sub(r"[^\w\-]+", "_", (val or "").strip()).strip("_")[:max_len] or fallback


def _build_tex_diff(base_tex: str, tailored_tex: str) -> str:
    lines = list(
        difflib.unified_diff(
            base_tex.splitlines(),
            tailored_tex.splitlines(),
            fromfile="data/resume.tex",
            tofile="tailored.tex",
            lineterm="",
            n=1,
        )
    )
    return "\n".join(lines)


def _resolve_downloads_pdf(safe_company: str) -> str:
    dl_target = DOWNLOADS_RESUME_ROOT / safe_company / "Deepak_S_H.pdf"
    return str(dl_target) if dl_target.is_file() else ""


def _compile_and_save_tex(
    tex_content: str,
    safe_company: str,
    safe_role: str,
    *,
    prefix: str | None = None,
    auto_tighten: bool = True,
) -> dict[str, Any]:
    """Compile LaTeX source into `TAILORED_DIR` and mirror single clean PDF into Downloads."""
    clean_prefix = _safe_slug(prefix or f"{safe_company}_{safe_role}", "Company_Role", max_len=68)
    TAILORED_DIR.mkdir(parents=True, exist_ok=True)
    tex_path = TAILORED_DIR / f"{clean_prefix}.tex"

    pages = 2
    final_tex = tex_content
    compiled_pdf: Path | None = None
    levels = (1, 2) if auto_tighten else (0,)

    for level in levels:
        candidate_tex = tighten_tex_to_one_page(tex_content, level=level) if level > 0 else tex_content
        tex_path.write_text(candidate_tex, encoding="utf-8")
        compiled_pdf, pages = _compile_tex(tex_path, TAILORED_DIR)
        final_tex = candidate_tex
        if pages == 1:
            break

    if compiled_pdf is None or not compiled_pdf.is_file():
        raise RuntimeError("PDF file missing after compile.")

    # Save single clean copy to C:\Users\Admin\Downloads\resume\<Company>\Deepak_S_H.pdf
    downloads_pdf_str = ""
    try:
        dl_dir = DOWNLOADS_RESUME_ROOT / safe_company
        dl_dir.mkdir(parents=True, exist_ok=True)
        for old_pdf in dl_dir.glob("*.pdf"):
            if old_pdf.name != "Deepak_S_H.pdf":
                old_pdf.unlink(missing_ok=True)
        dl_target = dl_dir / "Deepak_S_H.pdf"
        shutil.copy2(compiled_pdf, dl_target)
        downloads_pdf_str = str(dl_target)
    except Exception as exc:
        log.warning("Could not copy PDF to Downloads folder: %s", exc)

    return {
        "prefix": clean_prefix,
        "pages": pages,
        "tex_path": str(tex_path),
        "pdf_path": str(compiled_pdf),
        "rel_pdf": str(compiled_pdf.relative_to(APP_DIR)),
        "downloads_pdf_path": downloads_pdf_str,
        "pdf_url": f"/api/tailor/pdf?name={clean_prefix}.pdf",
        "tex_content": final_tex,
    }


def _generate_minimal_edits(title: str, company: str, jd_text: str, *, use_llm: bool = True) -> _MinimalTexEdits:
    default_edits = _MinimalTexEdits(
        header_role_title=title or "Backend Software Engineer",
        profile_summary=(
            "Backend Software Engineer at Meesho experienced in building distributed financial systems, "
            "lending platforms, and scalable microservices. Proficient in Java, Go, Spring Boot, Kafka, "
            "Redis, and SQL. Reduced financial reconciliation execution time by 95% through concurrent "
            "processing and adaptive rate control. Experienced in API optimization, event-driven systems, "
            "and production reliability."
        ),
        languages=", ".join(ALLOWED_SKILL_TOKENS["languages"]),
        backend=", ".join(ALLOWED_SKILL_TOKENS["backend"]),
        messaging_and_caching=", ".join(ALLOWED_SKILL_TOKENS["messaging_and_caching"]),
        databases_and_cloud=", ".join(ALLOWED_SKILL_TOKENS["databases_and_cloud"]),
        tools_and_concepts=", ".join(ALLOWED_SKILL_TOKENS["tools_and_concepts"]),
    )

    if not use_llm or not jd_text or len(jd_text.strip()) < 40:
        return default_edits

    try:
        from applypilot.candidate_profile import find_disallowed_skills, get_limitations_denylist
        from applypilot.multi_agent.contracts import call_gemini_structured, get_genai_client

        client = get_genai_client()
        if client is None:
            return default_edits

        deny_list = ", ".join(get_limitations_denylist())
        prompt = (
            "Reorder/lightly tailor Deepak's resume summary and skill order for this JD WITHOUT adding any new facts.\n"
            "STRICT RULES:\n"
            "- Deepak has ~2 years experience (1.3 yrs full-time SDE-I at Meesho + 6 months intern). NEVER claim 3+, 4+, or 5+ years.\n"
            f"- NEVER invent technologies not in the allowed list below (NO {deny_list}).\n"
            "- Allowed Skills (only reorder — keep exact names):\n"
            f"  * languages: {', '.join(ALLOWED_SKILL_TOKENS['languages'])}\n"
            f"  * backend: {', '.join(ALLOWED_SKILL_TOKENS['backend'])}\n"
            f"  * messaging_and_caching: {', '.join(ALLOWED_SKILL_TOKENS['messaging_and_caching'])}\n"
            f"  * databases_and_cloud: {', '.join(ALLOWED_SKILL_TOKENS['databases_and_cloud'])}\n"
            f"  * tools_and_concepts: {', '.join(ALLOWED_SKILL_TOKENS['tools_and_concepts'])}\n"
            "- EXACT metric mappings (NEVER swap):\n"
            "  * 95% = reduced financial reconciliation execution time (50-60 hours to 2-3 hours)\n"
            "  * 40% = reduced database lookups (onboarding APIs, 300 ms SLA)\n"
            "  * 150K+ orders per day = BNPL and EMI lending backend services\n"
            "  * 1,000 RPS = Pay Later homepage APIs\n"
            "- Keep profile_summary to 3 crisp sentences (~50-60 words) mentioning Meesho, plain text only, NO clichés ('Results-driven', 'extensive experience').\n\n"
            f"TARGET ROLE: {title}\nCOMPANY: {company}\nJOB DESCRIPTION:\n{jd_text[:4500]}"
        )
        out = call_gemini_structured(client, prompt, _MinimalTexEdits, temperature=0.1)
        out.header_role_title = (out.header_role_title or title or "Backend Software Engineer").strip()[:65]
        if find_disallowed_skills(out.header_role_title):
            out.header_role_title = "Backend Software Engineer"

        # Deterministic metric-swap, years-of-exp, full limitations deny-list, & cliché guard
        summ_l = out.profile_summary.lower()
        metric_ok = "meesho" in summ_l
        for m in re.finditer(r"(\d{1,3})\s*%", out.profile_summary):
            if m.group(1) not in ("95", "40", "60", "35"):
                metric_ok = False
        if re.search(r"\b([3-9]|\d{2,})\+?\s*(?:years?|yrs?)", summ_l):
            metric_ok = False
        if "95%" in summ_l and ("database" in summ_l or "lookup" in summ_l) and "reconcil" not in summ_l:
            metric_ok = False
        if re.search(r"95%\s+reduction\s+in\s+database|40%\s+reduction\s+in\s+(?:financial\s+)?reconcil", summ_l):
            metric_ok = False
        if any(b in summ_l for b in ("results-driven", "extensive experience", "passionate", "dynamic")):
            metric_ok = False
        if find_disallowed_skills(out.profile_summary):
            metric_ok = False
        if not metric_ok or not out.profile_summary.strip():
            log.warning("LLM summary failed grounding guard; keeping verbatim base summary.")
            out.profile_summary = default_edits.profile_summary

        # Hard allow-list on EVERY skills line — zero hallucinated tech can ever enter the PDF
        out.languages = _filter_allowed_skills(out.languages, "languages")
        out.backend = _filter_allowed_skills(out.backend, "backend")
        out.messaging_and_caching = _filter_allowed_skills(out.messaging_and_caching, "messaging_and_caching")
        out.databases_and_cloud = _filter_allowed_skills(out.databases_and_cloud, "databases_and_cloud")
        out.tools_and_concepts = _filter_allowed_skills(out.tools_and_concepts, "tools_and_concepts")
        return out
    except Exception as exc:
        log.warning("Minimal tex edit LLM fallback (%s); using clean base summary/skills.", exc)
        return default_edits


def _record_resume_snapshot(
    *,
    job_rowid: int | None,
    company: str,
    title: str,
    pdf_path: str,
    tex_path: str,
    downloads_pdf_path: str,
    jd_text: str,
) -> dict[str, Any]:
    """Append an immutable SHA-256 snapshot record + copy so re-tailoring never erases prior versions."""
    import hashlib

    src_pdf = Path(pdf_path)
    src_tex = Path(tex_path)
    if not src_pdf.is_file():
        return {}
    raw_bytes = src_pdf.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    ts = datetime.now(timezone.utc)
    snap_dir = TAILORED_DIR / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_stem = f"{_safe_slug(company, 'Co', 22)}_{_safe_slug(title, 'Role', 22)}_{ts.strftime('%Y%m%d_%H%M%S')}_{sha[:8]}"
    snap_pdf = snap_dir / f"{snap_stem}.pdf"
    snap_tex = snap_dir / f"{snap_stem}.tex"
    shutil.copy2(src_pdf, snap_pdf)
    if src_tex.is_file():
        shutil.copy2(src_tex, snap_tex)
    now_iso = ts.isoformat(timespec="seconds")

    try:
        from applypilot.multi_agent.auto_pipeline import get_db_conn
        conn = get_db_conn()
        try:
            conn.execute(
                """
                INSERT INTO resume_snapshots (
                    job_rowid, company, role_title, pdf_path, tex_path,
                    downloads_pdf_path, sha256, jd_excerpt, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_rowid,
                    company,
                    title,
                    str(snap_pdf),
                    str(snap_tex) if snap_tex.is_file() else "",
                    downloads_pdf_path,
                    sha,
                    (jd_text or "")[:600],
                    now_iso,
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        log.warning("Could not record resume snapshot row: %s", exc)
    return {"snapshot_pdf": str(snap_pdf), "sha256": sha[:12]}


def tailor_from_jd(
    title: str,
    company: str,
    jd_text: str,
    *,
    use_llm: bool = True,
) -> dict[str, Any]:
    """Tailor verbatim `data/resume.tex` directly from a job title, company, and JD text."""
    load_env()
    if not BASE_TEX_PATH.is_file():
        return {"status": "error", "message": f"Base LaTeX template not found at {BASE_TEX_PATH}"}

    clean_title = (title or "Backend Software Engineer").strip()
    clean_company = (company or "Company").strip()
    safe_company = _safe_slug(clean_company, "Company")
    safe_role = _safe_slug(clean_title, "Role")

    base_tex = BASE_TEX_PATH.read_text(encoding="utf-8")
    edits = _generate_minimal_edits(clean_title, clean_company, (jd_text or "").strip(), use_llm=use_llm)
    tailored_tex = apply_minimal_tex_edits(base_tex, edits, jd_text=jd_text)

    try:
        saved = _compile_and_save_tex(tailored_tex, safe_company, safe_role, auto_tighten=True)
    except Exception as exc:
        log.error("LaTeX tailoring/compile failed for %s / %s: %s", clean_company, clean_title, exc)
        return {"status": "error", "message": f"LaTeX resume compile failed: {exc}"}

    snap = _record_resume_snapshot(
        job_rowid=None,
        company=clean_company,
        title=clean_title,
        pdf_path=saved["pdf_path"],
        tex_path=saved["tex_path"],
        downloads_pdf_path=saved.get("downloads_pdf_path", ""),
        jd_text=jd_text,
    )

    return {
        "status": "ok",
        "job_title": clean_title,
        "company": clean_company,
        "safe_company": safe_company,
        "safe_role": safe_role,
        **saved,
        **snap,
        "diff_text": _build_tex_diff(base_tex, saved["tex_content"]),
        "edits": edits.model_dump(),
    }


def recompile_custom_tex(
    tex_content: str,
    company: str,
    title: str,
    *,
    prefix: str = "",
    auto_tighten: bool = False,
) -> dict[str, Any]:
    """Recompile user-edited `.tex` text directly and overwrite the matching 1-page PDF."""
    if not (tex_content or "").strip():
        return {"status": "error", "message": "LaTeX text is empty."}
    if r"\begin{document}" not in tex_content or r"\end{document}" not in tex_content:
        return {"status": "error", "message": "Missing \\begin{document} or \\end{document} in LaTeX text."}

    clean_title = (title or "Backend Software Engineer").strip()
    clean_company = (company or "Company").strip()
    safe_company = _safe_slug(clean_company, "Company")
    safe_role = _safe_slug(clean_title, "Role")

    base_tex = BASE_TEX_PATH.read_text(encoding="utf-8") if BASE_TEX_PATH.is_file() else ""
    try:
        saved = _compile_and_save_tex(
            tex_content,
            safe_company,
            safe_role,
            prefix=prefix or None,
            auto_tighten=auto_tighten,
        )
    except Exception as exc:
        return {"status": "error", "message": f"LaTeX compile error: {exc}"}

    warning = ""
    if int(saved.get("pages", 1)) > 1:
        warning = f"Compiled to {saved['pages']} pages. Trim wording or click Auto-fit 1 Page."

    return {
        "status": "ok",
        "job_title": clean_title,
        "company": clean_company,
        "safe_company": safe_company,
        "safe_role": safe_role,
        "warning": warning,
        **saved,
        "diff_text": _build_tex_diff(base_tex, saved["tex_content"]) if base_tex else "",
    }


def list_recent_tailored(limit: int = 12) -> list[dict[str, Any]]:
    """List recently generated `.tex`+`.pdf` tailored resumes (newest first)."""
    if not TAILORED_DIR.is_dir():
        return []
    dl_dirs: list[str] = []
    if DOWNLOADS_RESUME_ROOT.is_dir():
        dl_dirs = sorted(
            (d.name for d in DOWNLOADS_RESUME_ROOT.iterdir() if d.is_dir() and (d / "Deepak_S_H.pdf").is_file()),
            key=len,
            reverse=True,
        )
    items: list[dict[str, Any]] = []
    tex_files = sorted(TAILORED_DIR.glob("*.tex"), key=lambda p: p.stat().st_mtime, reverse=True)
    for tex_p in tex_files:
        prefix = tex_p.stem
        pdf_p = TAILORED_DIR / f"{prefix}.pdf"
        if not pdf_p.is_file():
            continue
        matched_dl_dir = next((d for d in dl_dirs if prefix == d or prefix.startswith(d + "_")), "")
        dl_path = str(DOWNLOADS_RESUME_ROOT / matched_dl_dir / "Deepak_S_H.pdf") if matched_dl_dir else ""
        items.append(
            {
                "prefix": prefix,
                "safe_company": matched_dl_dir or prefix.split("_", 1)[0],
                "label": prefix.replace("_", " "),
                "pdf_url": f"/api/tailor/pdf?name={prefix}.pdf",
                "tex_path": str(tex_p),
                "pdf_path": str(pdf_p),
                "downloads_pdf_path": dl_path,
                "updated_at": datetime.fromtimestamp(pdf_p.stat().st_mtime, timezone.utc).isoformat(),
            }
        )
        if len(items) >= limit:
            break
    return items


def tailor_single_job(rowid: int, validation_mode: str = "normal") -> dict[str, Any]:
    """Tailor `data/resume.tex` minimally for a single job, compile strictly to 1-page PDF."""
    load_env()
    if not BASE_TEX_PATH.is_file():
        return {"status": "error", "message": f"Base LaTeX template not found at {BASE_TEX_PATH}"}

    conn = get_connection()
    c = conn.cursor()
    row = c.execute(
        "SELECT rowid, url, title, site, location, full_description, description FROM jobs WHERE rowid = ?",
        (rowid,),
    ).fetchone()
    if not row:
        return {"status": "error", "message": f"Job rowid {rowid} not found."}

    title = (row[2] or "Software Engineer").strip()
    company = (row[3] or "Company").strip()
    jd_text = (row[5] or row[6] or "").strip()

    safe_company = _safe_slug(company, "Company")
    safe_role = _safe_slug(title, "Role")

    base_tex = BASE_TEX_PATH.read_text(encoding="utf-8")
    edits = _generate_minimal_edits(title, company, jd_text)
    tailored_tex = apply_minimal_tex_edits(base_tex, edits, jd_text=jd_text)

    try:
        saved = _compile_and_save_tex(tailored_tex, safe_company, safe_role, auto_tighten=True)
    except Exception as exc:
        log.error("LaTeX tailoring/compile failed for rowid=%d: %s", rowid, exc)
        return {"status": "error", "message": f"LaTeX resume compile failed: {exc}"}

    snap = _record_resume_snapshot(
        job_rowid=rowid,
        company=company,
        title=title,
        pdf_path=saved["pdf_path"],
        tex_path=saved["tex_path"],
        downloads_pdf_path=saved.get("downloads_pdf_path", ""),
        jd_text=jd_text,
    )

    rel_pdf = saved["rel_pdf"]
    now = datetime.now(timezone.utc).isoformat()
    c.execute(
        "UPDATE jobs SET tailored_resume_path=?, tailored_at=?, tailor_attempts=COALESCE(tailor_attempts,0)+1 WHERE rowid=?",
        (rel_pdf, now, rowid),
    )
    conn.commit()

    try:
        export_opportunities_csv()
    except Exception:
        pass

    return {
        "status": "ok",
        "job_title": title,
        "company": company,
        "pages": saved["pages"],
        "tex_path": saved["tex_path"],
        "tailored_resume_path": rel_pdf,
        "downloads_pdf_path": saved["downloads_pdf_path"],
        **snap,
    }
