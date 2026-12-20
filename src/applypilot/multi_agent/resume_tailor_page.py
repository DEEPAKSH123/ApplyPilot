"""Focused single-screen UI for Link/JD -> Exact `resume.tex` -> 1-Page PDF + Copy Path."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from applypilot.config import TAILORED_DIR
from applypilot.multi_agent.agent_scout import is_valid_http_url
from applypilot.multi_agent.auto_pipeline import _deterministic_fit_rating
from applypilot.multi_agent.contracts import call_gemini_structured, get_genai_client
from applypilot.multi_agent.link_checker import _ExtractedJobMeta, _fetch_structured_meta
from applypilot.scoring.jit_tailor import (
    BASE_TEX_PATH,
    _build_tex_diff,
    _resolve_downloads_pdf,
    _safe_slug,
    list_recent_tailored,
    recompile_custom_tex,
    tailor_from_jd,
)

log = logging.getLogger(__name__)


def _heuristic_meta_from_jd(jd_text: str) -> tuple[str, str]:
    """Fallback title/company extraction from raw pasted JD when no URL or LLM is available."""
    title = ""
    company = ""
    head = (jd_text or "").splitlines()[:25]
    for raw in head:
        line = raw.strip()
        if not line:
            continue
        m_c = re.match(r"^(?:company|organization|about)\s*[:\-]\s*(.+)$", line, re.I)
        if m_c and not company:
            val = m_c.group(1).strip()
            if 1 < len(val) <= 60:
                company = val
        m_t = re.match(r"^(?:role|job title|title|position)\s*[:\-]\s*(.+)$", line, re.I)
        if m_t and not title:
            val = m_t.group(1).strip()
            if 2 < len(val) <= 80:
                title = val
    if not title:
        for raw in head:
            line = raw.strip(" -–—|:*#")
            if 3 <= len(line) <= 75 and re.search(
                r"\b(engineer|developer|sde|swe|backend|platform|systems|architect|programmer)\b",
                line,
                re.I,
            ):
                m_at = re.match(r"^(.+?)\s+(?:at|@)\s+(.+)$", line, re.I)
                if m_at:
                    title = m_at.group(1).strip()
                    if not company:
                        company = m_at.group(2).strip()[:50]
                else:
                    title = line
                break
    return title, company


def generate_tailored_from_input(
    *,
    url: str = "",
    pasted_jd: str = "",
    company: str = "",
    title: str = "",
    use_llm: bool = True,
) -> dict[str, Any]:
    """Fetch URL (if given) and/or read pasted JD, check fit, edit `resume.tex`, compile 1-page PDF."""
    clean_url = (url or "").strip()
    clean_jd = (pasted_jd or "").strip()
    clean_company = (company or "").strip()
    clean_title = (title or "").strip()
    location = ""
    fetched_from = "pasted_jd"

    if clean_url:
        if not is_valid_http_url(clean_url):
            return {"status": "error", "message": "Please enter a valid http:// or https:// job URL (or leave URL blank and paste the JD)."}
        meta = _fetch_structured_meta(clean_url)
        fetched_jd = (meta.get("full_description") or "").strip()
        if not clean_jd:
            clean_jd = fetched_jd
            fetched_from = "url"
        else:
            fetched_from = "url+pasted_jd"
        if not clean_title:
            clean_title = (meta.get("title") or "").strip()
        if not clean_company:
            comp_raw = (meta.get("company") or "").strip()
            if comp_raw.lower() not in ("jobs", "careers", "boards", "linkedin", "company", "wellfound", "naukri"):
                clean_company = comp_raw
        location = (meta.get("location") or "").strip()

    if not clean_jd or len(clean_jd) < 40:
        if clean_url:
            return {
                "status": "needs_jd",
                "message": "This link blocked automatic reading. Paste the job description text below and click Generate again.",
                "url": clean_url,
                "company": clean_company,
                "job_title": clean_title,
                "location": location,
            }
        return {"status": "error", "message": "Paste a job link or a job description (at least a few lines) first."}

    # Infer missing company/role cleanly from JD
    if (not clean_title or not clean_company) and use_llm:
        client = get_genai_client()
        if client is not None:
            try:
                ext = call_gemini_structured(
                    client,
                    f"Extract exact job title, company name, and location from this job description.\nURL: {clean_url}\nJD:\n{clean_jd[:2500]}",
                    _ExtractedJobMeta,
                    temperature=0.0,
                )
                if not clean_title and ext.title.strip():
                    clean_title = ext.title.strip()
                if not clean_company and ext.company.strip():
                    clean_company = ext.company.strip()
                if not location and ext.location.strip():
                    location = ext.location.strip()
            except Exception as exc:
                log.debug("JD meta extraction skipped: %s", exc)

    if not clean_title or not clean_company:
        htitle, hcomp = _heuristic_meta_from_jd(clean_jd)
        clean_title = clean_title or htitle or "Backend Software Engineer"
        clean_company = clean_company or hcomp or "Company"

    fit = _deterministic_fit_rating(clean_title, location, clean_jd)
    fit_warning = ""
    if re.search(r"\b(?:[5-9]|1[0-5])\+?\s*(?:years?|yrs?)\b", clean_jd, re.I):
        fit_warning = "Heads up: this JD mentions 5+ years of experience (you have ~2 yrs)."
    elif fit.fit_score <= 4:
        fit_warning = f"Heads up: fit looks low ({fit.fit_score}/10 — {fit.verdict}). Still generated your PDF."

    res = tailor_from_jd(clean_title, clean_company, clean_jd, use_llm=use_llm)
    if res.get("status") != "ok":
        return res

    res.update(
        {
            "source_url": clean_url,
            "location": location,
            "fetched_from": fetched_from,
            "jd_text": clean_jd[:16000],
            "fit_score": fit.fit_score,
            "verdict": fit.verdict,
            "fit_reason": fit.reason,
            "fit_warning": fit_warning,
        }
    )
    return res


def load_saved_tailored(prefix: str) -> dict[str, Any]:
    """Load an existing tailored `.tex` + `.pdf` pair from `TAILORED_DIR` safely."""
    clean_prefix = _safe_slug(prefix, "", max_len=68)
    if not clean_prefix:
        return {"status": "error", "message": "Invalid resume name."}
    tex_path = (TAILORED_DIR / f"{clean_prefix}.tex").resolve()
    pdf_path = (TAILORED_DIR / f"{clean_prefix}.pdf").resolve()
    try:
        tex_path.relative_to(TAILORED_DIR.resolve())
        pdf_path.relative_to(TAILORED_DIR.resolve())
    except ValueError:
        return {"status": "error", "message": "Forbidden path."}
    if not tex_path.is_file() or not pdf_path.is_file():
        return {"status": "error", "message": f"Saved resume '{clean_prefix}' not found."}

    tex_content = tex_path.read_text(encoding="utf-8", errors="replace")
    base_tex = BASE_TEX_PATH.read_text(encoding="utf-8", errors="replace") if BASE_TEX_PATH.is_file() else ""

    # Recover best-effort Downloads path & company/role labels
    recent_match = next((x for x in list_recent_tailored(limit=100) if x["prefix"] == clean_prefix), None)
    safe_company = (recent_match or {}).get("safe_company") or clean_prefix.split("_", 1)[0]
    dl_pdf = (recent_match or {}).get("downloads_pdf_path") or _resolve_downloads_pdf(safe_company)
    role_guess = clean_prefix[len(safe_company) :].strip("_").replace("_", " ") or "Software Engineer"

    return {
        "status": "ok",
        "prefix": clean_prefix,
        "safe_company": safe_company,
        "company": safe_company.replace("_", " "),
        "job_title": role_guess,
        "pages": 1,
        "tex_path": str(tex_path),
        "pdf_path": str(pdf_path),
        "downloads_pdf_path": dl_pdf,
        "pdf_url": f"/api/tailor/pdf?name={clean_prefix}.pdf",
        "tex_content": tex_content,
        "diff_text": _build_tex_diff(base_tex, tex_content) if base_tex else "",
    }


TAILOR_HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>ApplyPilot — Tailored Resume Builder</title>
<style>
  :root {
    --bg:#0d1117; --card:#161b22; --card2:#11161e; --border:#30363d;
    --text:#e6edf3; --muted:#8b949e; --accent:#58a6ff;
    --green:#3fb950; --green-bg:#238636; --amber:#e3b341; --red:#f85149;
  }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.45; }
  header { padding:12px 22px; border-bottom:1px solid var(--border); background:var(--card2); display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; position:sticky; top:0; z-index:20; }
  h1 { margin:0; font-size:17px; }
  h2 { margin:0 0 8px; font-size:14.5px; }
  .sub { color:var(--muted); font-size:12px; }
  main { max-width:1380px; margin:0 auto; padding:18px 20px 42px; display:grid; gap:16px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px 18px; }
  .row { display:flex; gap:9px; flex-wrap:wrap; align-items:center; }
  .grid2 { display:grid; grid-template-columns:1.1fr 1fr; gap:10px; }
  .split { display:grid; grid-template-columns:1fr 1fr; gap:14px; align-items:start; }
  @media (max-width:980px) { .grid2, .split { grid-template-columns:1fr; } }
  label.fld { display:block; font-size:11.5px; color:var(--muted); margin-bottom:4px; font-weight:600; }
  input[type=text], textarea {
    width:100%; background:#0d1117; color:var(--text); border:1px solid var(--border);
    border-radius:7px; padding:8px 10px; font-size:13px; font-family:inherit;
  }
  input[type=text]:focus, textarea:focus { outline:none; border-color:var(--accent); }
  textarea.jd { min-height:115px; resize:vertical; font-size:12.5px; }
  textarea.tex {
    min-height:560px; resize:vertical;
    font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
    font-size:12px; line-height:1.45; tab-size:2;
  }
  pre.diff {
    margin:0; padding:10px 12px; background:#0d1117; border:1px solid var(--border);
    border-radius:7px; min-height:560px; max-height:660px; overflow:auto;
    font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:11.5px; white-space:pre-wrap;
  }
  .btn {
    border:1px solid var(--border); background:#21262d; color:var(--text);
    padding:7px 14px; border-radius:7px; cursor:pointer; font-size:12.5px; font-weight:600;
    text-decoration:none; display:inline-flex; align-items:center; gap:6px;
  }
  .btn:hover { border-color:var(--accent); }
  .btn.primary { background:#1f6feb; border-color:#388bfd; color:#fff; }
  .btn.green { background:var(--green-bg); border-color:#2ea043; color:#fff; }
  .btn.small { padding:5px 10px; font-size:12px; }
  .btn:disabled { opacity:.6; cursor:not-allowed; }
  .path-box {
    display:flex; gap:8px; align-items:center; flex-wrap:wrap;
    background:#0d1117; border:1px solid rgba(63,185,80,.5); border-radius:8px; padding:10px 12px; margin:12px 0;
  }
  .path-box input {
    flex:1; min-width:260px; border:none; background:transparent; padding:2px 4px;
    font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:12.5px; color:#7ee787;
  }
  .badge { display:inline-block; padding:2px 9px; border-radius:999px; font-size:11.5px; font-weight:700; }
  .b-ok { background:rgba(46,160,67,.2); color:var(--green); }
  .b-warn { background:rgba(210,153,34,.2); color:var(--amber); }
  .b-err { background:rgba(248,81,73,.2); color:var(--red); }
  .b-idle { background:#21262d; color:var(--muted); }
  .warn-banner { margin-top:8px; padding:8px 11px; border-radius:7px; background:rgba(210,153,34,.12); border:1px solid rgba(210,153,34,.4); color:var(--amber); font-size:12.5px; }
  .err-banner { margin-top:8px; padding:8px 11px; border-radius:7px; background:rgba(248,81,73,.12); border:1px solid rgba(248,81,73,.4); color:#ff7b72; font-size:12.5px; }
  iframe.pdf-frame { width:100%; height:620px; border:1px solid var(--border); border-radius:8px; background:#fff; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; }
  th, td { text-align:left; padding:7px 8px; border-bottom:1px solid var(--border); vertical-align:middle; }
  th { color:var(--muted); font-size:11px; text-transform:uppercase; }
  .toast { position:fixed; bottom:18px; right:18px; background:var(--green-bg); color:#fff; padding:9px 15px; border-radius:8px; font-size:12.5px; font-weight:600; display:none; z-index:99; }
</style>
</head>
<body>
<header>
  <div>
    <h1>ApplyPilot &mdash; Tailored Resume Builder</h1>
    <div class="sub">Base template locked: <code>data\resume.tex</code> &rarr; 1-page LaTeX PDF &rarr; <code>C:\Users\Admin\Downloads\resume\&lt;Company&gt;\Deepak_S_H.pdf</code></div>
  </div>
  <div class="row">
    <a class="btn small" href="/queue" title="Existing scanned jobs, Applied, LinkedIn &amp; YC view">Full Queue</a>
  </div>
</header>

<main>
  <!-- Step 1: Paste Link or JD -->
  <section class="card">
    <div class="grid2" style="margin-bottom:10px;">
      <div>
        <label class="fld" for="jobUrl">Job Link (optional &mdash; opens &amp; extracts JD automatically)</label>
        <input type="text" id="jobUrl" placeholder="https://boards.greenhouse.io/... or Lever / Ashby / SmartRecruiters / career URL" />
      </div>
      <div class="row" style="align-items:flex-end;">
        <div style="flex:1;min-width:130px;">
          <label class="fld" for="companyIn">Company (auto if blank)</label>
          <input type="text" id="companyIn" placeholder="e.g. Stripe" />
        </div>
        <div style="flex:1;min-width:150px;">
          <label class="fld" for="roleIn">Role Title (auto if blank)</label>
          <input type="text" id="roleIn" placeholder="e.g. Backend Engineer" />
        </div>
      </div>
    </div>

    <label class="fld" for="jdIn">Job Description (paste here if no link, or if a site blocks reading)</label>
    <textarea class="jd" id="jdIn" placeholder="Paste the full job description text here..."></textarea>

    <div class="row" style="justify-content:space-between;margin-top:11px;">
      <div class="row">
        <button class="btn primary" id="btnGenerate" onclick="generatePdf()">Generate Tailored Resume PDF</button>
        <button class="btn small" onclick="clearForm()">Clear</button>
      </div>
      <span class="sub" id="genHint">Only edits role title, summary, and allowed skill ordering. Never invents skills or metrics.</span>
    </div>
    <div id="msgBox"></div>
  </section>

  <!-- Step 2: Path Reference + Editable LaTeX Text + Live 1-Page PDF Preview -->
  <section class="card" id="resultCard" style="display:none;">
    <div class="row" style="justify-content:space-between;">
      <div class="row">
        <h2 style="margin:0;" id="resTitle">-</h2>
        <span class="badge b-ok" id="resPages">1 page</span>
        <span class="badge b-idle" id="resFit"></span>
      </div>
      <span class="sub" id="resMeta"></span>
    </div>
    <div id="resWarn" style="display:none;"></div>

    <!-- Centerpiece: Exact Windows PDF Path Reference -->
    <div class="path-box">
      <span class="sub" style="font-weight:700;color:#7ee787;">PDF PATH:</span>
      <input type="text" id="pdfPathOut" readonly />
      <button class="btn green small" onclick="copyTextEl('pdfPathOut', 'PDF path copied — paste it into upload!')">Copy PDF Path</button>
      <a class="btn small primary" id="openPdfLink" href="#" target="_blank" rel="noopener noreferrer">Open PDF</a>
      <button class="btn small" onclick="copyStr(CURRENT?.tex_path || '', '.tex path copied')">Copy .tex Path</button>
    </div>

    <div class="split">
      <!-- Left: Editable .tex text / Diff -->
      <div>
        <div class="row" style="justify-content:space-between;margin-bottom:7px;">
          <div class="row" style="gap:5px;">
            <button class="btn small primary" id="tabTex" onclick="setEditorMode('tex')">Edit .tex Text</button>
            <button class="btn small" id="tabDiff" onclick="setEditorMode('diff')">Changes vs Base</button>
            <button class="btn small" id="tabJd" onclick="setEditorMode('jd')">Extracted JD</button>
          </div>
          <div class="row" style="gap:5px;">
            <button class="btn small primary" id="btnRecompile" onclick="recompileTex(false)">Recompile PDF</button>
            <button class="btn small" id="btnAutofit" onclick="recompileTex(true)">Auto-fit 1 Page</button>
          </div>
        </div>
        <textarea class="tex" id="texEditor" spellcheck="false"></textarea>
        <pre class="diff" id="diffView" style="display:none;"></pre>
        <pre class="diff" id="jdView" style="display:none;"></pre>
      </div>

      <!-- Right: Live 1-page PDF preview -->
      <div>
        <div class="row" style="justify-content:space-between;margin-bottom:7px;">
          <span class="sub"><strong>Live 1-Page Preview</strong> (exact compiled PDF)</span>
          <a class="sub" id="openPdfLink2" href="#" target="_blank" rel="noopener noreferrer">Open full tab &rarr;</a>
        </div>
        <iframe class="pdf-frame" id="pdfFrame" title="Tailored Resume PDF Preview"></iframe>
      </div>
    </div>
  </section>

  <!-- Compact Recent Tailored PDFs -->
  <section class="card">
    <div class="row" style="justify-content:space-between;margin-bottom:8px;">
      <h2 style="margin:0;">Recent Tailored Resumes <span class="sub" id="recentCount"></span></h2>
      <button class="btn small" onclick="loadRecent()">Refresh</button>
    </div>
    <div id="recentWrap" class="sub">Loading...</div>
  </section>
</main>
<div class="toast" id="toast"></div>

<script>
let CURRENT = null;
let EDITOR_MODE = 'tex';

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function encAttr(s) {
  return encodeURIComponent(String(s ?? '')).replace(/'/g, '%27');
}
function toast(msg, isErr=false) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.background = isErr ? '#da3633' : '#238636';
  el.style.display = 'block';
  clearTimeout(window._tt);
  window._tt = setTimeout(() => { el.style.display = 'none'; }, 2800);
}
async function copyStr(text, msg='Copied') {
  if (!text) { toast('Nothing to copy', true); return; }
  try {
    await navigator.clipboard.writeText(text);
    toast(msg);
  } catch (e) {
    toast('Clipboard blocked', true);
  }
}
async function copyTextEl(id, msg) {
  const el = document.getElementById(id);
  if (!el || !el.value) { toast('Nothing to copy', true); return; }
  el.select();
  await copyStr(el.value, msg);
}
function clearForm() {
  document.getElementById('jobUrl').value = '';
  document.getElementById('companyIn').value = '';
  document.getElementById('roleIn').value = '';
  document.getElementById('jdIn').value = '';
  document.getElementById('msgBox').innerHTML = '';
}
function setEditorMode(mode) {
  EDITOR_MODE = mode;
  document.getElementById('tabTex').classList.toggle('primary', mode === 'tex');
  document.getElementById('tabDiff').classList.toggle('primary', mode === 'diff');
  document.getElementById('tabJd').classList.toggle('primary', mode === 'jd');
  document.getElementById('texEditor').style.display = mode === 'tex' ? 'block' : 'none';
  document.getElementById('diffView').style.display = mode === 'diff' ? 'block' : 'none';
  document.getElementById('jdView').style.display = mode === 'jd' ? 'block' : 'none';
}
function renderResult(d) {
  CURRENT = d;
  document.getElementById('resultCard').style.display = 'block';
  document.getElementById('resTitle').textContent = `${d.company || 'Company'} — ${d.job_title || 'Role'}`;
  const pg = Number(d.pages || 1);
  const pgEl = document.getElementById('resPages');
  pgEl.textContent = pg === 1 ? '1 page ✓' : `${pg} pages!`;
  pgEl.className = 'badge ' + (pg === 1 ? 'b-ok' : 'b-warn');

  const fitEl = document.getElementById('resFit');
  if (d.fit_score != null) {
    fitEl.style.display = 'inline-block';
    fitEl.textContent = `Fit ${d.fit_score}/10 • ${d.verdict || ''}`;
    fitEl.className = 'badge ' + (d.fit_score >= 7 ? 'b-ok' : (d.fit_score >= 5 ? 'b-warn' : 'b-err'));
  } else {
    fitEl.style.display = 'none';
  }

  document.getElementById('resMeta').textContent = d.fetched_from
    ? `Source: ${d.fetched_from}${d.location ? ' • ' + d.location : ''}`
    : '';

  const warnBox = document.getElementById('resWarn');
  const warnings = [d.fit_warning, d.warning].filter(Boolean);
  if (warnings.length) {
    warnBox.style.display = 'block';
    warnBox.innerHTML = warnings.map(w => `<div class="warn-banner">${esc(w)}</div>`).join('');
  } else {
    warnBox.style.display = 'none';
    warnBox.innerHTML = '';
  }

  const dlPath = d.downloads_pdf_path || d.pdf_path || '';
  document.getElementById('pdfPathOut').value = dlPath;
  const bustUrl = `${d.pdf_url}${d.pdf_url.includes('?') ? '&' : '?'}t=${Date.now()}`;
  document.getElementById('openPdfLink').href = bustUrl;
  document.getElementById('openPdfLink2').href = bustUrl;
  document.getElementById('pdfFrame').src = bustUrl;

  document.getElementById('texEditor').value = d.tex_content || '';
  document.getElementById('diffView').textContent = d.diff_text || '(No differences from data/resume.tex)';
  if (d.jd_text) {
    document.getElementById('jdView').textContent = d.jd_text;
  }
  setEditorMode('tex');
}

async function generatePdf() {
  const url = document.getElementById('jobUrl').value.trim();
  const pasted_jd = document.getElementById('jdIn').value.trim();
  const company = document.getElementById('companyIn').value.trim();
  const title = document.getElementById('roleIn').value.trim();
  const msgBox = document.getElementById('msgBox');
  if (!url && !pasted_jd) {
    msgBox.innerHTML = `<div class="err-banner">Paste a job URL or a job description first.</div>`;
    return;
  }
  const btn = document.getElementById('btnGenerate');
  btn.disabled = true;
  btn.textContent = 'Generating 1-page PDF...';
  msgBox.innerHTML = `<div class="sub" style="margin-top:8px;">Opening link / reading JD &rarr; editing <code>data\\resume.tex</code> &rarr; compiling via LaTeX...</div>`;
  try {
    const r = await fetch('/api/tailor/generate', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ url, pasted_jd, company, title, use_llm: true })
    });
    const d = await r.json();
    if (d.status === 'needs_jd') {
      msgBox.innerHTML = `<div class="warn-banner">${esc(d.message)}</div>`;
      if (d.company && !company) document.getElementById('companyIn').value = d.company;
      if (d.job_title && !title) document.getElementById('roleIn').value = d.job_title;
      document.getElementById('jdIn').focus();
      return;
    }
    if (!r.ok || d.status !== 'ok') {
      msgBox.innerHTML = `<div class="err-banner">${esc(d.message || 'Generation failed')}</div>`;
      return;
    }
    msgBox.innerHTML = '';
    if (d.company) document.getElementById('companyIn').value = d.company;
    if (d.job_title) document.getElementById('roleIn').value = d.job_title;
    renderResult(d);
    toast('Tailored 1-page PDF ready!');
    loadRecent();
  } catch (e) {
    msgBox.innerHTML = `<div class="err-banner">Request error: ${esc(e.message || e)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = 'Generate Tailored Resume PDF';
  }
}

async function recompileTex(autoTighten) {
  if (!CURRENT) return;
  const tex_content = document.getElementById('texEditor').value;
  const btn = document.getElementById(autoTighten ? 'btnAutofit' : 'btnRecompile');
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Compiling...';
  const msgBox = document.getElementById('msgBox');
  try {
    const r = await fetch('/api/tailor/recompile', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        tex_content,
        company: CURRENT.company || document.getElementById('companyIn').value.trim(),
        title: CURRENT.job_title || document.getElementById('roleIn').value.trim(),
        prefix: CURRENT.prefix || '',
        auto_tighten: Boolean(autoTighten),
      })
    });
    const d = await r.json();
    if (!r.ok || d.status !== 'ok') {
      msgBox.innerHTML = `<div class="err-banner">${esc(d.message || 'LaTeX compile failed')}</div>`;
      toast('Compile error', true);
      return;
    }
    msgBox.innerHTML = '';
    renderResult({ ...CURRENT, ...d });
    toast(d.pages === 1 ? 'Recompiled cleanly (1 page)!' : `Recompiled (${d.pages} pages)`);
    loadRecent();
  } catch (e) {
    msgBox.innerHTML = `<div class="err-banner">Compile request error: ${esc(e.message || e)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
}

async function loadSaved(prefix) {
  const r = await fetch('/api/tailor/load?prefix=' + encodeURIComponent(prefix));
  const d = await r.json();
  if (!r.ok || d.status !== 'ok') {
    toast(d.message || 'Could not load resume', true);
    return;
  }
  document.getElementById('companyIn').value = d.company || '';
  document.getElementById('roleIn').value = d.job_title || '';
  renderResult(d);
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

async function loadRecent() {
  const r = await fetch('/api/tailor/recent');
  const data = await r.json();
  const items = data.items || [];
  document.getElementById('recentCount').textContent = `(${items.length})`;
  if (!items.length) {
    document.getElementById('recentWrap').innerHTML = `<div class="sub">No tailored LaTeX resumes generated yet.</div>`;
    return;
  }
  let html = `<table><thead><tr><th>Resume</th><th>PDF Path Reference</th><th style="width:260px;">Actions</th></tr></thead><tbody>`;
  for (const it of items) {
    const pth = it.downloads_pdf_path || it.pdf_path;
    html += `<tr>
      <td><strong>${esc(it.label)}</strong></td>
      <td style="font-family:ui-monospace,Consolas,monospace;font-size:11.5px;color:#7ee787;">${esc(pth)}</td>
      <td>
        <div class="row" style="gap:5px;">
          <button class="btn small green" onclick="copyStr(decodeURIComponent('${encAttr(pth)}'), 'PDF path copied')">Copy Path</button>
          <button class="btn small" onclick="loadSaved(decodeURIComponent('${encAttr(it.prefix)}'))">Edit .tex</button>
          <a class="btn small" href="${esc(it.pdf_url)}" target="_blank" rel="noopener noreferrer">Open PDF</a>
        </div>
      </td>
    </tr>`;
  }
  html += `</tbody></table>`;
  document.getElementById('recentWrap').innerHTML = html;
}

loadRecent();
</script>
</body>
</html>
"""
