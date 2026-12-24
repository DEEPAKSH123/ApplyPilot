"""Single-screen UI for ApplyPilot (http://127.0.0.1:8501).

Everything lives on ONE scrolling page — zero tab clicking required:
  1. Compact Paste-Any-Link checker (`Check Fit & Tailor`) + KPI counters
  2. Jobs To Apply (Link | Fit /10 & Reason | Open PDF | Apply | Referral & Msg)
  3. Applied Tracker (visible right on the same screen so applying shows immediately)
  4. Accepted LinkedIn Connections (last 24d) — editable personalized DMs + status
  5. YC India Hiring Startups — newest batches first + WAAS + 4-line founder emails

Zero Google Sheets / OAuth / Drive dependencies. Matches `D:\\Youtube agents` reliability.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import re
import subprocess
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from applypilot.config import APP_DIR, DB_PATH, TAILORED_DIR, load_env
from applypilot.multi_agent.accepted_followup import (
    DEFAULT_LOOKBACK_DAYS,
    list_accepted_connections,
    sync_accepted_last_days,
    update_accepted_followup,
)
from applypilot.multi_agent.auto_pipeline import (
    AUTO_LOG_FILE,
    AUTO_STATUS_FILE,
    get_config,
    get_db_conn,
    list_pipeline_jobs,
    load_search_preferences,
    run_auto_pipeline,
    save_config,
    update_apply_status,
    update_referral_tracking,
)
from applypilot.multi_agent.contracts import load_json_safe
from applypilot.multi_agent.link_checker import check_job_link
from applypilot.multi_agent.resume_tailor_page import (
    TAILOR_HTML_PAGE,
    generate_tailored_from_input,
    load_saved_tailored,
)
from applypilot.multi_agent.seed_funding_scanner import (
    list_funding_leads,
    run_seed_funding_scan,
    update_funding_lead,
)
from applypilot.scoring.jit_tailor import list_recent_tailored, recompile_custom_tex
from applypilot.multi_agent.yc_scanner import (
    list_yc_companies,
    run_yc_india_scan,
    update_yc_outreach,
)

load_env()

_RUN_LOCK = threading.Lock()
_IS_RUNNING = False
_LAST_TAILOR_MSG = ""
_SYNC_LOCK = threading.Lock()
_IS_SYNCING_ACCEPTED = False
_LAST_SYNC_RESULT: dict[str, Any] = {}
_YC_LOCK = threading.Lock()
_IS_SYNCING_YC = False
_LAST_YC_RESULT: dict[str, Any] = {}
_FUND_LOCK = threading.Lock()
_IS_SYNCING_FUND = False
_LAST_FUND_RESULT: dict[str, Any] = {}


def _read_log_tail(max_lines: int = 45) -> str:
    if not AUTO_LOG_FILE.is_file():
        return "(no log yet)"
    lines = AUTO_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max_lines:])


def _query_schedule_info() -> dict[str, str]:
    info: dict[str, str] = {"status": "Not scheduled", "next_run": "-"}
    try:
        proc = subprocess.run(
            ["schtasks", "/query", "/tn", "ApplyPilot_Auto_Pipeline", "/fo", "LIST"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )
        if proc.returncode != 0:
            return info
        info["status"] = "Ready"
        for line in proc.stdout.splitlines():
            if line.startswith("Status:"):
                info["status"] = line.split(":", 1)[1].strip()
            elif line.startswith("Next Run Time:"):
                info["next_run"] = line.split(":", 1)[1].strip()
    except Exception:
        pass
    return info


def _launch_pipeline_bg() -> tuple[bool, str]:
    global _IS_RUNNING
    with _RUN_LOCK:
        if _IS_RUNNING:
            return False, "Auto pipeline is already running."
        _IS_RUNNING = True

    def _runner() -> None:
        global _IS_RUNNING
        try:
            run_auto_pipeline()
        finally:
            with _RUN_LOCK:
                _IS_RUNNING = False

    threading.Thread(target=_runner, daemon=True, name="auto-pipeline-bg").start()
    return True, "Started background run (Prune → Scan → Filter → Fetch JD → Rate → Tailor)."


def _launch_single_tailor_bg(rowid: int) -> tuple[bool, str]:
    def _runner() -> None:
        global _LAST_TAILOR_MSG
        try:
            from applypilot.scoring.jit_tailor import tailor_single_job
            res = tailor_single_job(rowid)
            _LAST_TAILOR_MSG = f"Tailored #{rowid}: {res.get('status')}"
        except Exception as exc:
            _LAST_TAILOR_MSG = f"Tailor #{rowid} error: {exc}"

    threading.Thread(target=_runner, daemon=True, name=f"tailor-{rowid}").start()
    return True, f"Tailoring resume PDF for job #{rowid} in background..."


def _launch_accepted_sync_bg(max_days: int = DEFAULT_LOOKBACK_DAYS) -> tuple[bool, str]:
    global _IS_SYNCING_ACCEPTED, _LAST_SYNC_RESULT
    with _SYNC_LOCK:
        if _IS_SYNCING_ACCEPTED:
            return False, "LinkedIn accepted sync is already running."
        _IS_SYNCING_ACCEPTED = True

    def _runner() -> None:
        global _IS_SYNCING_ACCEPTED, _LAST_SYNC_RESULT
        try:
            _LAST_SYNC_RESULT = sync_accepted_last_days(max_days=max_days, headless=True, use_llm=False)
        except Exception as exc:
            _LAST_SYNC_RESULT = {"status": "error", "message": str(exc)}
        finally:
            with _SYNC_LOCK:
                _IS_SYNCING_ACCEPTED = False

    threading.Thread(target=_runner, daemon=True, name="accepted-sync-bg").start()
    return True, f"Syncing LinkedIn connections accepted in the last {max_days} days..."


def _launch_yc_sync_bg() -> tuple[bool, str]:
    global _IS_SYNCING_YC, _LAST_YC_RESULT
    with _YC_LOCK:
        if _IS_SYNCING_YC:
            return False, "YC India scan is already running."
        _IS_SYNCING_YC = True

    def _runner() -> None:
        global _IS_SYNCING_YC, _LAST_YC_RESULT
        try:
            _LAST_YC_RESULT = run_yc_india_scan(probe_ats=True, max_days=14)
        except Exception as exc:
            _LAST_YC_RESULT = {"status": "error", "message": str(exc)}
        finally:
            with _YC_LOCK:
                _IS_SYNCING_YC = False

    threading.Thread(target=_runner, daemon=True, name="yc-sync-bg").start()
    return True, "Scanning YC India hiring startups + probing ATS boards..."


def _launch_funding_sync_bg() -> tuple[bool, str]:
    global _IS_SYNCING_FUND, _LAST_FUND_RESULT
    with _FUND_LOCK:
        if _IS_SYNCING_FUND:
            return False, "Seed funding scan is already running."
        _IS_SYNCING_FUND = True

    def _runner() -> None:
        global _IS_SYNCING_FUND, _LAST_FUND_RESULT
        try:
            _LAST_FUND_RESULT = run_seed_funding_scan(max_age_days=14, use_llm=False)
        except Exception as exc:
            _LAST_FUND_RESULT = {"status": "error", "message": str(exc)}
        finally:
            with _FUND_LOCK:
                _IS_SYNCING_FUND = False

    threading.Thread(target=_runner, daemon=True, name="funding-sync-bg").start()
    return True, "Scanning India/Bengaluru seed & Series A funding RSS feeds..."


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>ApplyPilot — Today's Queue</title>
<style>
  :root {
    --bg:#0d1117; --card:#161b22; --card2:#11161e; --border:#30363d;
    --text:#e6edf3; --muted:#8b949e; --accent:#58a6ff;
    --green:#3fb950; --amber:#e3b341; --red:#f85149; --violet:#bc8cff;
  }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.4; }
  header { padding:12px 20px; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; align-items:center; background:var(--card2); gap:12px; flex-wrap:wrap; position:sticky; top:0; z-index:20; }
  h1 { margin:0; font-size:17px; }
  h2 { margin:0; font-size:15px; display:flex; align-items:center; gap:8px; }
  .sub { color:var(--muted); font-size:12px; }
  main { max-width:1320px; margin:0 auto; padding:16px 18px 36px; display:grid; gap:14px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px 16px; }
  .kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(135px,1fr)); gap:10px; }
  .kpi { background:var(--card); border:1px solid var(--border); border-radius:9px; padding:10px 13px; text-decoration:none; color:inherit; display:block; }
  .kpi:hover { border-color:var(--accent); }
  .kpi .n { font-size:21px; font-weight:700; }
  .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  .btn { border:1px solid var(--border); background:#21262d; color:var(--text); padding:6px 12px; border-radius:7px; cursor:pointer; font-size:12px; font-weight:600; text-decoration:none; display:inline-flex; align-items:center; gap:5px; }
  .btn:hover { border-color:var(--accent); }
  .btn.primary { background:#1f6feb; border-color:#388bfd; }
  .btn.small { padding:4px 8px; font-size:11.5px; }
  .btn.done { background:rgba(46,160,67,.18); border-color:rgba(63,185,80,.45); color:#56d364; }
  .btn:disabled { opacity:.6; cursor:not-allowed; }
  .badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; }
  .b-ok,.b-good { background:rgba(46,160,67,.2); color:var(--green); }
  .b-maybe,.b-running,.b-skipped { background:rgba(210,153,34,.18); color:var(--amber); }
  .b-bad,.b-failed { background:rgba(248,81,73,.2); color:var(--red); }
  .b-idle { background:#21262d; color:var(--muted); }
  .chip { display:inline-block; padding:1px 6px; border-radius:5px; font-size:10.5px; background:#21262d; border:1px solid var(--border); color:#c9d1d9; margin:2px 3px 0 0; }
  .chip.miss { border-color:rgba(248,81,73,.4); color:#ff7b72; }
  input[type=text], select, textarea { background:#0d1117; color:var(--text); border:1px solid var(--border); border-radius:6px; padding:5px 8px; font-size:12px; }
  input.contact { width:145px; margin-top:4px; padding:3px 6px; font-size:11px; }
  .table-wrap { overflow-x:auto; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; }
  th, td { text-align:left; padding:9px 8px; border-bottom:1px solid var(--border); vertical-align:top; }
  th { color:var(--muted); font-size:11px; text-transform:uppercase; font-weight:600; }
  a { color:var(--accent); text-decoration:none; }
  a:hover { text-decoration:underline; }
  pre { background:#0d1117; border:1px solid var(--border); border-radius:8px; padding:10px; font-size:11.5px; max-height:240px; overflow:auto; white-space:pre-wrap; margin:10px 0 0; }
  .applied-strip { border-color:rgba(63,185,80,.35); background:rgba(46,160,67,.05); }
  .toast { position:fixed; bottom:18px; right:18px; background:#238636; color:#fff; padding:9px 14px; border-radius:8px; font-size:12.5px; font-weight:600; display:none; z-index:99; }
</style>
</head>
<body>
<header>
  <div>
    <h1>ApplyPilot — Today's Queue (Everything in One Page)</h1>
    <div class="sub" id="statusLine">Loading...</div>
  </div>
  <div class="row">
    <label class="sub">Tailor &ge;</label>
    <select id="selThreshold" onchange="saveThreshold()">
      <option value="7">7 / 10</option>
      <option value="8">8 / 10</option>
    </select>
    <a class="btn" href="/">&larr; Tailor PDF</a>
    <button class="btn" id="btnSheets" onclick="syncSheets8Tab()">Sync 8-Tab</button>
    <button class="btn primary" id="btnRun" onclick="runNow()">Run Now</button>
    <button class="btn" onclick="toggleLog()">Log</button>
    <button class="btn" onclick="refresh()">Refresh</button>
  </div>
</header>

<main>
  <!-- Summary KPIs (anchor jumps on same page — zero tab switching!) -->
  <section class="kpis" id="kpiRow"></section>
  <section class="card" id="statusCard" style="display:none;"></section>

  <!-- Paste-Any-Job-Link Bar -->
  <section class="card" style="padding:11px 14px;">
    <div class="row" style="gap:8px;">
      <input type="text" id="pasteUrl" placeholder="Found a job elsewhere? Paste link here (Greenhouse, Lever, Ashby, LinkedIn, career page)..." style="flex:1;min-width:260px;" />
      <button class="btn small" onclick="const e=document.getElementById('pasteJdWrap'); e.style.display=e.style.display==='none'?'block':'none';">+ Paste JD</button>
      <button class="btn primary small" id="btnCheckLink" onclick="checkLinkNow()">Check Fit &amp; Tailor</button>
    </div>
    <div id="pasteJdWrap" style="display:none;margin-top:8px;">
      <textarea id="pasteJd" placeholder="Optional: paste JD text if the website blocks automatic reading..." style="width:100%;min-height:68px;"></textarea>
    </div>
    <div id="checkLinkResult" style="display:none;margin-top:10px;"></div>
  </section>

  <!-- 1. JOBS TO APPLY TODAY -->
  <section class="card" id="secJobs">
    <div class="row" style="justify-content:space-between;margin-bottom:10px;">
      <h2>1. Jobs To Apply Today <span class="sub" id="jobsSub"></span></h2>
      <div class="row">
        <div class="row" id="filterPills">
          <button class="btn small primary" data-view="all" onclick="setView('all')">All Unapplied</button>
          <button class="btn small" data-view="under_10" onclick="setView('under_10')">&#9889; &le;10 App</button>
          <button class="btn small" data-view="good_fit" onclick="setView('good_fit')">Good Fit</button>
          <button class="btn small" data-view="pdf_ready" onclick="setView('pdf_ready')">PDF Ready</button>
          <button class="btn small" data-view="hide_bad" onclick="setView('hide_bad')">Hide Not-a-Fit</button>
        </div>
        <input type="text" id="filterQuery" placeholder="Search role, company..." oninput="debouncedLoad()" style="min-width:190px;" />
      </div>
    </div>
    <div class="table-wrap" id="jobsWrap"></div>
  </section>

  <!-- 2. APPLIED TRACKER (ALWAYS VISIBLE ON SAME SCREEN!) -->
  <section class="card applied-strip" id="secApplied">
    <div class="row" style="justify-content:space-between;margin-bottom:8px;">
      <h2>2. Applied &amp; Tracked <span class="sub" id="appliedSub"></span></h2>
      <button class="btn small" id="btnToggleApplied" onclick="SHOW_ALL_APPLIED=!SHOW_ALL_APPLIED; renderApplied()">Show all</button>
    </div>
    <div class="table-wrap" id="appliedWrap"></div>
  </section>

  <!-- 3. LINKEDIN ACCEPTED CONNECTIONS (LAST 24 DAYS) -->
  <section class="card" id="secAccepted">
    <div class="row" style="justify-content:space-between;margin-bottom:10px;">
      <div>
        <h2>3. LinkedIn Accepted (Last 24 Days)</h2>
        <div class="sub" id="accStatusLine">Loading...</div>
      </div>
      <div class="row">
        <label class="sub" style="display:flex;align-items:center;gap:4px;"><input type="checkbox" id="accHideNoise" checked onchange="loadAccepted()" /> Hide students/blank</label>
        <select id="accFilter" onchange="loadAccepted()">
          <option value="pending">Pending DM</option>
          <option value="sent">DM Sent</option>
          <option value="replied">Replied</option>
          <option value="referred">Referred</option>
          <option value="">All (24d)</option>
        </select>
        <button class="btn small" id="btnToggleAcc" onclick="SHOW_ALL_ACC=!SHOW_ALL_ACC; renderAccepted()">Show all</button>
        <button class="btn primary small" id="btnSyncAcc" onclick="syncAcceptedNow()">Sync Last 24d</button>
      </div>
    </div>
    <div class="table-wrap" id="acceptedWrap"></div>
  </section>

  <!-- 4. YC INDIA STARTUPS (DIRECT TO FOUNDER) -->
  <section class="card" id="secYc">
    <div class="row" style="justify-content:space-between;margin-bottom:10px;">
      <div>
        <h2>4. YC India Startups Hiring (Direct to Founder)</h2>
        <div class="sub" id="ycStatusLine">Loading...</div>
      </div>
      <div class="row">
        <input type="text" id="ycQuery" placeholder="Filter company, batch..." oninput="clearTimeout(window._ycd); window._ycd=setTimeout(loadYc, 200)" style="min-width:170px;" />
        <select id="ycFilter" onchange="loadYc()">
          <option value="not_contacted">Not Contacted</option>
          <option value="emailed">Emailed</option>
          <option value="dm_sent">DM Sent</option>
          <option value="replied">Replied</option>
          <option value="interview">Interview</option>
          <option value="">All YC India</option>
        </select>
        <button class="btn small" id="btnToggleYc" onclick="SHOW_ALL_YC=!SHOW_ALL_YC; renderYc()">Show all</button>
        <button class="btn primary small" id="btnSyncYc" onclick="syncYcNow()">Sync YC India</button>
      </div>
    </div>
    <div class="table-wrap" id="ycWrap"></div>
  </section>

  <!-- 5. SEED FUNDING STARTUPS (DIRECT FOUNDER EMAILS + 4-DAY FOLLOW-UPS) -->
  <section class="card" id="secFunding">
    <div class="row" style="justify-content:space-between;margin-bottom:10px;">
      <div>
        <h2>5. Seed &amp; Early Funding News (Direct tldr; Emails + Follow-ups)</h2>
        <div class="sub" id="fundStatusLine">Loading...</div>
      </div>
      <div class="row">
        <input type="text" id="fundQuery" placeholder="Filter startup, round..." oninput="clearTimeout(window._fd); window._fd=setTimeout(loadFunding, 200)" style="min-width:170px;" />
        <select id="fundFilter" onchange="loadFunding()">
          <option value="">All Funding Leads</option>
          <option value="followup_due">Follow-up Due Now</option>
          <option value="new">New / Ready</option>
          <option value="sent">Sent</option>
          <option value="followed_up">Followed Up</option>
          <option value="replied">Replied</option>
          <option value="interview">Interview</option>
        </select>
        <button class="btn small" id="btnToggleFund" onclick="SHOW_ALL_FUND=!SHOW_ALL_FUND; renderFunding()">Show all</button>
        <button class="btn primary small" id="btnSyncFund" onclick="syncFundingNow()">Sync Funding</button>
      </div>
    </div>
    <div class="table-wrap" id="fundWrap"></div>
  </section>
</main>
<div class="toast" id="toast"></div>

<script>
let STATE = null;
let JOBS = null;
let APPLIED = null;
let ACCEPTED = null;
let YC = null;
let FUND = null;
let VIEW = 'all';
let SHOW_LOG = false;
let SHOW_ALL_APPLIED = false;
let SHOW_ALL_ACC = false;
let SHOW_ALL_YC = false;
let SHOW_ALL_FUND = false;
let _deb = null;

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
  window._tt = setTimeout(() => { el.style.display = 'none'; }, 2600);
}
function shortDate(iso) {
  if (!iso) return '-';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso).slice(0, 10);
  return d.toLocaleString('en-IN', { month:'short', day:'numeric', hour:'2-digit', minute:'2-digit' });
}
async function copyMsg(encoded, label='Message') {
  try {
    await navigator.clipboard.writeText(decodeURIComponent(encoded));
    toast(`${label} copied`);
  } catch (e) {
    toast('Clipboard blocked', true);
  }
}
async function copyFromEl(elId) {
  try {
    const val = document.getElementById(elId)?.value || '';
    await navigator.clipboard.writeText(val);
    toast('Message copied');
  } catch (e) {
    toast('Clipboard blocked', true);
  }
}
async function api(url, opts) {
  const r = await fetch(url, opts);
  const data = await r.json();
  return { ok: r.ok, data };
}
function debouncedLoad() {
  clearTimeout(_deb);
  _deb = setTimeout(loadJobs, 200);
}
function setView(v) {
  VIEW = v;
  document.querySelectorAll('#filterPills button').forEach(b => b.classList.toggle('primary', b.dataset.view === v));
  loadJobs();
}
function toggleLog() {
  SHOW_LOG = !SHOW_LOG;
  renderStatus();
}

async function saveThreshold() {
  const val = Number(document.getElementById('selThreshold').value || 7);
  const res = await api('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ tailor_threshold: val })
  });
  if (res.ok) { toast(`Auto-tailor cutoff set to ≥ ${val}/10`); await refresh(); }
}
async function runNow() {
  const res = await api('/api/run', { method:'POST', headers:{'Content-Type':'application/json'}, body:'{}' });
  toast(res.data.message || 'Started', !res.ok);
  await loadStatus();
}
async function checkLinkNow() {
  const url = (document.getElementById('pasteUrl')?.value || '').trim();
  const jd = (document.getElementById('pasteJd')?.value || '').trim();
  if (!url) { toast('Paste a job URL first', true); return; }
  const btn = document.getElementById('btnCheckLink');
  btn.disabled = true; btn.textContent = 'Checking...';
  const box = document.getElementById('checkLinkResult');
  box.style.display = 'block';
  box.innerHTML = `<span class="sub">Reading JD, rating /10, tailoring PDF if good fit, and checking warm LinkedIn matches...</span>`;
  try {
    const res = await api('/api/jobs/check_link', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ url, pasted_jd: jd })
    });
    const d = res.data || {};
    if (d.status === 'needs_jd') {
      document.getElementById('pasteJdWrap').style.display = 'block';
      box.innerHTML = `<span class="badge b-maybe">JD Blocked</span> <span class="sub">${esc(d.message)}</span>`;
      return;
    }
    if (!res.ok || d.status !== 'ok') {
      box.innerHTML = `<span class="badge b-bad">Error</span> <span class="sub">${esc(d.message || 'Could not check link')}</span>`;
      return;
    }
    const cls = d.fit_score >= 7 ? 'b-good' : (d.fit_score >= 5 ? 'b-maybe' : 'b-bad');
    const warm = (d.warm_connections || []).map(w =>
      `<a class="chip" style="border-color:rgba(63,185,80,.5);color:var(--green);" href="${esc(w.profile_url)}" target="_blank" rel="noopener noreferrer">Warm: ${esc(w.person_name)} (${esc(w.msg_status)})</a>`
    ).join('');
    box.innerHTML = `
      <div class="row" style="justify-content:space-between;align-items:flex-start;">
        <div>
          <strong>${esc(d.title)}</strong> <span class="sub">@ ${esc(d.company)}${d.location ? ' • ' + esc(d.location) : ''}</span>
          <span class="badge ${cls}" style="margin-left:6px;">${esc(d.fit_score)}/10 &bull; ${esc(d.verdict)}</span>
          <div class="sub" style="margin-top:4px;">${esc(d.reason)}</div>
          <div class="sub" style="margin-top:3px;">${esc(d.tailor_note || '')}</div>
          ${warm ? `<div style="margin-top:4px;"><span class="sub"><b>Already accepted your request here:</b> </span>${warm}</div>` : ''}
        </div>
        <div class="row">
          ${d.has_pdf ? `<a class="btn small primary" href="${esc(d.resume_url)}" target="_blank" rel="noopener noreferrer">Open PDF</a>` : ''}
          <a class="btn small" href="${esc(d.url)}" target="_blank" rel="noopener noreferrer">Open Job</a>
          <a class="btn small" href="${esc(d.linkedin_people_url)}" target="_blank" rel="noopener noreferrer">People</a>
          <button class="btn small" onclick="copyMsg('${encAttr(d.referral_message)}', 'Referral DM')">Copy Msg</button>
          <button class="btn small done" onclick="setApply(${d.rowid}, 'applied')">Mark Applied</button>
        </div>
      </div>`;
    await Promise.all([loadJobs(), loadApplied()]);
  } finally {
    btn.disabled = false; btn.textContent = 'Check Fit & Tailor';
  }
}

async function setApply(rowid, status) {
  const res = await api(`/api/jobs/${rowid}/apply`, {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ status })
  });
  toast(res.ok ? (status === 'applied' ? 'Moved to Applied & Tracked below!' : `Marked ${status.replace('_',' ')}`) : 'Update failed', !res.ok);
  await Promise.all([loadJobs(), loadApplied()]);
}
async function setRef(rowid, refStatus, contactElId) {
  const contact = document.getElementById(contactElId)?.value ?? '';
  const res = await api(`/api/jobs/${rowid}/referral`, {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ referral_status: refStatus, referral_contact: contact })
  });
  toast(res.ok ? 'Referral saved' : 'Save failed', !res.ok);
  if (res.ok) await Promise.all([loadJobs(), loadApplied()]);
}
async function tailorOne(rowid) {
  const res = await api(`/api/jobs/${rowid}/tailor`, { method:'POST', headers:{'Content-Type':'application/json'}, body:'{}' });
  toast(res.data.message || 'Tailoring...', !res.ok);
  setTimeout(loadJobs, 6000);
}
async function syncAcceptedNow() {
  const res = await api('/api/accepted/sync', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ max_days: 24 }) });
  toast(res.data.message || 'Syncing...', !res.ok);
  await loadAccepted();
}
async function saveAccepted(profileUrl, statusVal, msgId, compId) {
  const msg = msgId ? (document.getElementById(msgId)?.value ?? null) : null;
  const comp = compId ? (document.getElementById(compId)?.value ?? null) : null;
  const res = await api('/api/accepted/update', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ profile_url: profileUrl, msg_status: statusVal, personalized_msg: msg, company: comp })
  });
  toast(res.ok ? 'Saved' : 'Save failed', !res.ok);
  if (res.ok && statusVal) loadAccepted();
}
async function syncYcNow() {
  const res = await api('/api/yc/sync', { method:'POST', headers:{'Content-Type':'application/json'}, body:'{}' });
  toast(res.data.message || 'Scanning YC...', !res.ok);
  await loadYc();
}
async function saveYc(slug, statusVal, noteId) {
  const notes = noteId ? (document.getElementById(noteId)?.value ?? null) : null;
  const res = await api('/api/yc/update', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ slug, outreach_status: statusVal, notes })
  });
  toast(res.ok ? 'YC outreach saved' : 'Save failed', !res.ok);
  if (res.ok && statusVal) loadYc();
}

async function loadStatus() {
  const res = await api('/api/status');
  if (res.ok) { STATE = res.data; renderStatus(); }
}
async function loadJobs() {
  const q = document.getElementById('filterQuery')?.value || '';
  const res = await api('/api/jobs?' + new URLSearchParams({ view: VIEW, query: q, limit: '100' }).toString());
  if (res.ok) { JOBS = res.data; renderKpis(); renderJobs(); }
}
async function loadApplied() {
  const res = await api('/api/jobs?view=applied&limit=80');
  if (res.ok) { APPLIED = res.data; renderKpis(); renderApplied(); }
}
async function loadAccepted() {
  const st = document.getElementById('accFilter')?.value ?? 'pending';
  const hide = document.getElementById('accHideNoise')?.checked ? '1' : '0';
  const res = await api('/api/accepted?days=24&status=' + encodeURIComponent(st) + '&hide_noise=' + hide);
  if (res.ok) { ACCEPTED = res.data; renderKpis(); renderAccepted(); }
}
async function loadYc() {
  const q = document.getElementById('ycQuery')?.value || '';
  const st = document.getElementById('ycFilter')?.value ?? 'not_contacted';
  const res = await api('/api/yc?query=' + encodeURIComponent(q) + '&status=' + encodeURIComponent(st));
  if (res.ok) { YC = res.data; renderKpis(); renderYc(); }
}
async function syncFundingNow() {
  const res = await api('/api/funding/sync', { method:'POST', headers:{'Content-Type':'application/json'}, body:'{}' });
  toast(res.data.message || 'Scanning funding...', !res.ok);
  await loadFunding();
}
async function saveFunding(ckey, statusVal, emailId, bodyId, fuId) {
  const contact_email = emailId ? (document.getElementById(emailId)?.value ?? null) : null;
  const email_body = bodyId ? (document.getElementById(bodyId)?.value ?? null) : null;
  const followup_msg = fuId ? (document.getElementById(fuId)?.value ?? null) : null;
  const res = await api('/api/funding/update', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ company_key: ckey, outreach_status: statusVal, contact_email, email_body, followup_msg })
  });
  toast(res.ok ? (statusVal === 'sent' ? 'Marked Sent (follow-up auto-set +4d)' : 'Saved') : 'Save failed', !res.ok);
  if (res.ok && statusVal) loadFunding();
}
async function loadFunding() {
  const q = document.getElementById('fundQuery')?.value || '';
  const st = document.getElementById('fundFilter')?.value ?? '';
  const res = await api('/api/funding?query=' + encodeURIComponent(q) + '&status=' + encodeURIComponent(st));
  if (res.ok) { FUND = res.data; renderKpis(); renderFunding(); }
}
async function refresh() {
  await Promise.all([loadStatus(), loadJobs(), loadApplied(), loadAccepted(), loadYc(), loadFunding()]);
}

function renderKpis() {
  const jsum = JOBS?.summary || {};
  const asum = ACCEPTED?.summary || {};
  const ysum = YC?.summary || {};
  const fsum = FUND?.summary || {};
  const dueTotal = Number(fsum.followup_due || 0) + Number(asum.followup_due || 0);
  const thr = STATE?.config?.tailor_threshold || 7;
  document.getElementById('kpiRow').innerHTML = `
    <a class="kpi" href="#secJobs"><div class="sub">To Apply (&le;7d)</div><div class="n">${esc(jsum.recent || 0)}</div></a>
    <a class="kpi" href="#secJobs" onclick="setView('under_10')"><div class="sub">&le;10 Applicants</div><div class="n" style="color:var(--green);">${esc(jsum.under_10 || 0)}</div></a>
    <a class="kpi" href="#secJobs"><div class="sub">Good Fit (&ge;${esc(thr)})</div><div class="n" style="color:var(--green);">${esc(jsum.good_fit || 0)}</div></a>
    <a class="kpi" href="#secApplied"><div class="sub">Applied &amp; Tracked</div><div class="n" style="color:var(--violet);">${esc(jsum.applied || 0)}</div></a>
    <a class="kpi" href="#secFunding"><div class="sub">Follow-ups Due</div><div class="n" style="color:${dueTotal>0?'var(--red)':'var(--amber)'};">${esc(dueTotal)}</div></a>
    <a class="kpi" href="#secFunding"><div class="sub">Seed Funding Leads</div><div class="n" style="color:var(--accent);">${esc(fsum.total || 0)}</div></a>
    <a class="kpi" href="#secYc"><div class="sub">YC India Startups</div><div class="n">${esc(ysum.total || 0)}</div></a>
  `;
}

function renderStatus() {
  const s = STATE || {};
  const lr = s.last_run || {};
  const cfg = s.config || {};
  const sched = s.schedule || {};
  const steps = lr.steps || {};

  document.getElementById('selThreshold').value = String(cfg.tailor_threshold || 7);
  const btn = document.getElementById('btnRun');
  btn.disabled = Boolean(s.is_running);
  btn.textContent = s.is_running ? 'Running...' : 'Run Now';

  document.getElementById('statusLine').textContent = s.is_running
    ? 'Background pipeline running (Prune → Scan → Filter → Fetch JD → Rate → Tailor)...'
    : `Last auto run: ${shortDate(lr.finished_at)} (${lr.status || 'not run'}) • Next scheduled: ${sched.next_run || '-'}`;

  const chips = Object.entries(steps).map(([k, v]) => {
    const st = v.status || 'idle';
    const detail = k === 'prune' ? `${v.deleted_old ?? 0} old`
      : k === 'scan' ? `+${v.total_new ?? 0} new`
      : k === 'filter' ? `${v.kept ?? 0} kept`
      : k === 'dedup' ? `-${v.deduped ?? 0} dup`
      : k === 'verify_live' ? `${v.expired ?? 0} exp`
      : k === 'fetch_jd' ? `${v.fetched ?? 0} JDs`
      : k === 'rate' ? `${v.rated ?? 0} rated`
      : k === 'tailor' ? `${v.tailored ?? 0} PDFs`
      : st;
    return `<span class="badge ${st==='ok'?'b-ok':(st==='skipped'?'b-idle':'b-bad')}">${esc(k)}: ${esc(detail)}</span>`;
  }).join(' ');

  const card = document.getElementById('statusCard');
  if (SHOW_LOG || s.is_running || chips) {
    card.style.display = 'block';
    card.innerHTML = `<div class="row" style="justify-content:space-between;">
      <div class="row">${chips || '<span class="sub">No run summary yet. Click Run Now.</span>'}</div>
      <span class="sub">Auto schedule: ${esc(sched.status || '-')} (07:30, 13:30, 19:30 IST)</span>
    </div>${SHOW_LOG ? `<pre>${esc(s.log_tail || '(empty)')}</pre>` : ''}`;
  } else {
    card.style.display = 'none';
  }
}

function renderJobs() {
  const list = JOBS?.jobs || [];
  document.getElementById('jobsSub').textContent = `(${list.length} shown)`;
  if (!list.length) {
    document.getElementById('jobsWrap').innerHTML = `<div class="sub" style="padding:10px 0;">No unapplied jobs in this filter.</div>`;
    return;
  }
  let html = `<table><thead><tr>
    <th style="min-width:240px;">Job &amp; Link</th>
    <th style="min-width:240px;">Fit /10 &amp; Reason</th>
    <th style="min-width:105px;">Resume</th>
    <th style="min-width:145px;">Apply</th>
    <th style="min-width:225px;">Referral &amp; Msg</th>
  </tr></thead><tbody>`;

  for (const j of list) {
    const score = j.fit_score;
    const cls = !score ? 'b-idle' : (score >= 7 ? 'b-good' : (score >= 5 ? 'b-maybe' : 'b-bad'));
    const skills = (j.matched_skills || []).map(sk => `<span class="chip">${esc(sk)}</span>`).join('')
      + (j.missing_skills || []).map(sk => `<span class="chip miss">-${esc(sk)}</span>`).join('');
    const rub = j.rubric;
    const rubricHtml = rub
      ? `<div class="sub" style="margin-top:3px;font-size:10.5px;">Skills ${esc(rub.skills ?? '-')}/40 &bull; Proj ${esc(rub.project_fit ?? '-')}/25 &bull; Loc ${esc(rub.location_auth ?? '-')}/15 &bull; Comp ${rub.compensation == null ? 'N/A' : esc(rub.compensation)+'/10'} &bull; TZ ${esc(rub.timezone ?? '-')}/10${j.timezone_note ? ` (${esc(j.timezone_note)})` : ''}${j.salary_note && j.salary_note !== 'Not listed' ? ` &bull; ${esc(j.salary_note)}` : ''}</div>`
      : '';
    const fitHtml = score
      ? `<span class="badge ${cls}">${esc(score)}/10 &bull; ${esc(j.verdict || '')}</span>
         <div class="sub" style="margin-top:4px;">${esc(j.reason || '')}</div>
         ${rubricHtml}
         <div>${skills}</div>`
      : `<span class="badge b-idle">${j.has_jd ? 'Pending Rating' : 'JD Pending'}</span>`;
    const pdfHtml = j.has_pdf
      ? `<a class="btn small primary" href="/api/resume/${esc(j.rowid)}" target="_blank" rel="noopener noreferrer">Open PDF</a>`
      : (j.has_jd ? `<button class="btn small" onclick="tailorOne(${j.rowid})">Tailor</button>` : `<span class="sub">—</span>`);
    const cid = `refc_${j.rowid}`;
    const freshText = j.freshness_label || shortDate(j.discovered_at);
    const liveBadge = j.liveness_status === 'live' ? ` &bull; <span class="badge b-ok">Live</span>` : '';
    const priorBadge = j.prior_company_note ? `<div style="margin-top:3px;"><span class="badge b-maybe">${esc(j.prior_company_note)}</span></div>` : '';

    html += `<tr>
      <td>
        <a href="${esc(j.url)}" target="_blank" rel="noopener noreferrer"><strong>${esc(j.title)}</strong></a>
        <div class="sub">${esc(j.company || '-')} &bull; ${esc(j.location || '-')}</div>
        <div class="sub">${esc(j.strategy || '')} &bull; ${esc(freshText)}${j.num_applicants != null ? ` &bull; ${j.num_applicants <= 10 ? `<span class="badge b-ok">&#9889; ${esc(j.num_applicants)} app</span>` : `${esc(j.num_applicants)} app`}` : ''}${liveBadge}</div>
        ${priorBadge}
      </td>
      <td>${fitHtml}</td>
      <td>
        <div class="row" style="gap:4px;">
          ${pdfHtml}
          <button class="btn small" onclick="generatePrep(${j.rowid}, '${encAttr(j.company)}', '${encAttr(j.title)}')">Prep Pack</button>
        </div>
      </td>
      <td>
        <div class="row" style="gap:5px;">
          <button class="btn small done" onclick="setApply(${j.rowid}, 'applied')">Applied ✓</button>
          <button class="btn small" onclick="setApply(${j.rowid}, 'skipped')">Skip</button>
        </div>
      </td>
      <td>
        <div class="row" style="gap:5px;">
          <select id="refs_${j.rowid}" onchange="setRef(${j.rowid}, this.value, '${cid}')">
            <option value="not_asked" ${j.referral_status==='not_asked'?'selected':''}>Not Asked</option>
            <option value="dm_sent" ${j.referral_status==='dm_sent'?'selected':''}>DM Sent</option>
            <option value="replied" ${j.referral_status==='replied'?'selected':''}>Replied</option>
            <option value="referred" ${j.referral_status==='referred'?'selected':''}>Referred</option>
          </select>
          <a class="btn small" href="${esc(j.linkedin_people_url)}" target="_blank" rel="noopener noreferrer">People</a>
          <button class="btn small" onclick="copyMsg('${encAttr(j.referral_message)}', 'Referral DM')">Copy Msg</button>
        </div>
        <input class="contact" type="text" id="${cid}" value="${esc(j.referral_contact || '')}" placeholder="Contact name..." onblur="setRef(${j.rowid}, document.getElementById('refs_${j.rowid}').value, '${cid}')" />
      </td>
    </tr>`;
  }
  html += `</tbody></table>`;
  document.getElementById('jobsWrap').innerHTML = html;
}

async function generatePrep(rowid, encComp, encTitle) {
  const company = decodeURIComponent(encComp), title = decodeURIComponent(encTitle);
  toast(`Generating 8-section prep pack for ${company}...`);
  const r = await fetch('/api/interview_prep', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ job_rowid: rowid, company, role_title: title })
  }).then(x => x.json()).catch(() => ({ status:'error' }));
  if (r.status === 'ok') toast(`Saved: ${r.filename}`);
  else toast(r.message || 'Prep pack failed', true);
}

async function syncSheets8Tab() {
  const btn = document.getElementById('btnSheets');
  btn.disabled = true; btn.textContent = 'Syncing...';
  const r = await fetch('/api/sheets/sync', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' })
    .then(x => x.json()).catch(() => ({ status:'error' }));
  btn.disabled = false; btn.textContent = 'Sync 8-Tab';
  if (r.status === 'ok') toast(r.remote_status === 'synced' ? 'Synced 8 tabs + Google Sheet!' : `Exported 8 local CSV tabs (${r.remote_note || r.remote_status})`);
  else toast(r.message || 'Sync failed', true);
}

function renderApplied() {
  const all = APPLIED?.jobs || [];
  all.sort((a, b) => String(b.applied_at || b.discovered_at || '').localeCompare(String(a.applied_at || a.discovered_at || '')));
  const shown = SHOW_ALL_APPLIED ? all : all.slice(0, 8);
  document.getElementById('appliedSub').textContent = `(${all.length} total • newest first)`;
  document.getElementById('btnToggleApplied').textContent = SHOW_ALL_APPLIED ? 'Show top 8' : `Show all (${all.length})`;
  if (!all.length) {
    document.getElementById('appliedWrap').innerHTML = `<div class="sub">When you click <b>Applied ✓</b> on any job above, it moves right here immediately so you can track it.</div>`;
    return;
  }
  let html = `<table><thead><tr>
    <th>Role &amp; Company</th><th>Applied At</th><th>Fit</th><th>Resume</th><th>Referral Status</th><th>Undo</th>
  </tr></thead><tbody>`;
  for (const j of shown) {
    html += `<tr>
      <td><a href="${esc(j.url)}" target="_blank" rel="noopener noreferrer"><strong>${esc(j.title)}</strong></a> <span class="sub">@ ${esc(j.company)}</span></td>
      <td class="sub">${esc(shortDate(j.applied_at || j.discovered_at))}</td>
      <td>${j.fit_score ? `<b>${esc(j.fit_score)}/10</b>` : '<span class="sub">—</span>'}</td>
      <td>${j.has_pdf ? `<a class="btn small" href="/api/resume/${esc(j.rowid)}" target="_blank" rel="noopener noreferrer">PDF</a>` : '<span class="sub">—</span>'}</td>
      <td><span class="badge b-ok">${esc(j.referral_status || 'not_asked')}</span></td>
      <td><button class="btn small" onclick="setApply(${j.rowid}, 'not_applied')">Undo</button></td>
    </tr>`;
  }
  html += `</tbody></table>`;
  document.getElementById('appliedWrap').innerHTML = html;
}

function renderAccepted() {
  const data = ACCEPTED || {};
  const sum = data.summary || {};
  const all = data.items || [];
  const shown = SHOW_ALL_ACC ? all : all.slice(0, 10);
  const btn = document.getElementById('btnSyncAcc');
  btn.disabled = Boolean(data.is_syncing);
  btn.textContent = data.is_syncing ? 'Syncing...' : 'Sync Last 24d';
  document.getElementById('btnToggleAcc').textContent = SHOW_ALL_ACC ? 'Show top 10' : `Show all (${all.length})`;
  const last = data.last_sync || {};
  const info = last.status === 'ok'
    ? `Synced ${last.scraped ?? 0} → ${last.kept_within_days ?? 0} within 24d (${last.matched_open_jobs ?? 0} matched to open jobs)`
    : (last.status === 'error' ? `Sync error: ${last.message}` : `Total: ${sum.total || 0} • Pending: ${sum.pending || 0} • Sent: ${sum.sent || 0} • Replied/Ref: ${sum.positive || 0}${sum.noise_hidden ? ` • Hidden students/blank: ${sum.noise_hidden}` : ''}`);
  document.getElementById('accStatusLine').textContent = info;

  if (!all.length) {
    document.getElementById('acceptedWrap').innerHTML = `<div class="sub" style="padding:8px 0;">No items in this filter.</div>`;
    return;
  }
  let html = `<table><thead><tr>
    <th style="min-width:210px;">Person &amp; Company</th>
    <th style="min-width:170px;">Open Role in DB</th>
    <th style="min-width:340px;">Personalized Message (editable)</th>
    <th style="min-width:130px;">Status</th>
  </tr></thead><tbody>`;
  shown.forEach((it, idx) => {
    const mid = `amsg_${idx}`, cid = `acomp_${idx}`, encUrl = encAttr(it.profile_url);
    const jobCell = it.matched_job_rowid
      ? `<a href="${esc(it.matched_job_url)}" target="_blank" rel="noopener noreferrer"><strong>${esc(it.matched_job_title)}</strong></a>
         ${it.has_tailored_pdf ? `<div><a class="btn small" style="margin-top:4px;" href="/api/resume/${esc(it.matched_job_rowid)}" target="_blank" rel="noopener noreferrer">Open PDF</a></div>` : ''}`
      : `<span class="sub">No open role in DB yet</span>`;
    html += `<tr>
      <td>
        <a href="${esc(it.profile_url)}" target="_blank" rel="noopener noreferrer"><strong>${esc(it.person_name)}</strong></a>
        ${it.is_followup_due ? `<span class="badge b-bad" style="margin-left:5px;">DM DUE</span>` : ''}
        ${it.headline ? `<div class="sub" style="color:#c9d1d9;">${esc(it.headline.slice(0, 95))}</div>` : ''}
        <div class="sub">${esc(it.connected_label || '')}</div>
        <input class="contact" style="width:175px;" id="${cid}" value="${esc(it.company || '')}" placeholder="Company..." onblur="saveAccepted(decodeURIComponent('${encUrl}'), null, '${mid}', '${cid}')" />
      </td>
      <td>${jobCell}</td>
      <td>
        <textarea id="${mid}" style="width:100%;min-height:68px;" onblur="saveAccepted(decodeURIComponent('${encUrl}'), null, '${mid}', '${cid}')">${esc(it.personalized_msg || '')}</textarea>
        <div class="row" style="margin-top:4px;">
          <button class="btn small primary" onclick="copyFromEl('${mid}')">Copy Msg</button>
          <a class="btn small" href="${esc(it.profile_url)}" target="_blank" rel="noopener noreferrer">Open Profile</a>
        </div>
      </td>
      <td>
        <select onchange="saveAccepted(decodeURIComponent('${encUrl}'), this.value, '${mid}', '${cid}')">
          <option value="pending" ${it.msg_status==='pending'?'selected':''}>Pending</option>
          <option value="sent" ${it.msg_status==='sent'?'selected':''}>DM Sent</option>
          <option value="replied" ${it.msg_status==='replied'?'selected':''}>Replied</option>
          <option value="referred" ${it.msg_status==='referred'?'selected':''}>Referred</option>
          <option value="skipped" ${it.msg_status==='skipped'?'selected':''}>Skipped</option>
        </select>
      </td>
    </tr>`;
  });
  html += `</tbody></table>`;
  document.getElementById('acceptedWrap').innerHTML = html;
}

function renderYc() {
  const data = YC || {};
  const sum = data.summary || {};
  const all = data.items || [];
  const shown = SHOW_ALL_YC ? all : all.slice(0, 10);
  const btn = document.getElementById('btnSyncYc');
  btn.disabled = Boolean(data.is_syncing);
  btn.textContent = data.is_syncing ? 'Scanning...' : 'Sync YC India';
  document.getElementById('btnToggleYc').textContent = SHOW_ALL_YC ? 'Show top 10' : `Show all (${all.length})`;
  const last = data.last_sync || {};
  document.getElementById('ycStatusLine').textContent = last.status === 'ok'
    ? `${last.india_yc_hiring ?? 0} YC India hiring • ${last.ats_boards_found ?? 0} live ATS • +${last.new_jobs ?? 0} new jobs`
    : `Total: ${sum.total || 0} • With ATS: ${sum.with_ats || 0} • Contacted: ${sum.contacted || 0} (newest batches first)`;

  if (!all.length) {
    document.getElementById('ycWrap').innerHTML = `<div class="sub" style="padding:8px 0;">No YC India startups in this filter.</div>`;
    return;
  }
  let html = `<table><thead><tr>
    <th style="min-width:200px;">Company &amp; Batch</th>
    <th style="min-width:250px;">What They Build</th>
    <th style="min-width:230px;">Founder Outreach</th>
    <th style="min-width:150px;">Status / Note</th>
  </tr></thead><tbody>`;
  shown.forEach((c, idx) => {
    const nid = `ycn_${idx}`;
    html += `<tr>
      <td>
        <strong>${esc(c.name)}</strong> <span class="chip">${esc(c.batch || 'YC')}</span>
        <div class="sub">${esc(c.locations || '')}${c.team_size ? ` &bull; ${esc(c.team_size)} ppl` : ''}</div>
        ${c.ats_type ? `<span class="badge b-ok" style="margin-top:3px;">${esc(c.ats_type)}</span>` : ''}
      </td>
      <td>
        <div class="sub">${esc(c.one_liner || '-')}</div>
        <div class="row" style="margin-top:4px;gap:5px;">
          <a class="btn small" href="${esc(c.yc_jobs_url)}" target="_blank" rel="noopener noreferrer">YC / WAAS</a>
          ${c.website ? `<a class="btn small" href="${esc(c.website)}" target="_blank" rel="noopener noreferrer">Site</a>` : ''}
        </div>
      </td>
      <td>
        <div class="row" style="gap:5px;">
          <a class="btn small" href="${esc(c.founder_search_url)}" target="_blank" rel="noopener noreferrer">Find CTO/Founder</a>
          <button class="btn small primary" onclick="copyMsg('${encAttr(c.cold_email_body)}', 'Founder email')">Copy Email</button>
        </div>
        <div class="sub" style="margin-top:3px;">${esc(c.cold_email_subject || '')}</div>
      </td>
      <td>
        <select onchange="saveYc(decodeURIComponent('${encAttr(c.slug)}'), this.value, '${nid}')">
          <option value="not_contacted" ${c.outreach_status==='not_contacted'?'selected':''}>Not Contacted</option>
          <option value="emailed" ${c.outreach_status==='emailed'?'selected':''}>Emailed</option>
          <option value="dm_sent" ${c.outreach_status==='dm_sent'?'selected':''}>DM Sent</option>
          <option value="replied" ${c.outreach_status==='replied'?'selected':''}>Replied</option>
          <option value="interview" ${c.outreach_status==='interview'?'selected':''}>Interview</option>
          <option value="skipped" ${c.outreach_status==='skipped'?'selected':''}>Skipped</option>
        </select>
        <input class="contact" id="${nid}" value="${esc(c.notes || '')}" placeholder="Founder name/email..." onblur="saveYc(decodeURIComponent('${encAttr(c.slug)}'), null, '${nid}')" />
      </td>
    </tr>`;
  });
  html += `</tbody></table>`;
  document.getElementById('ycWrap').innerHTML = html;
}

function renderFunding() {
  const data = FUND || {};
  const sum = data.summary || {};
  const all = data.items || [];
  const shown = SHOW_ALL_FUND ? all : all.slice(0, 10);
  const btn = document.getElementById('btnSyncFund');
  btn.disabled = Boolean(data.is_syncing);
  btn.textContent = data.is_syncing ? 'Scanning...' : 'Sync Funding';
  document.getElementById('btnToggleFund').textContent = SHOW_ALL_FUND ? 'Show top 10' : `Show all (${all.length})`;
  const last = data.last_sync || {};
  document.getElementById('fundStatusLine').textContent = last.status === 'ok'
    ? `Scanned ${last.checked_items ?? 0} RSS items → ${last.saved_leads ?? 0} startup raises (+${last.new_leads ?? 0} new) • Follow-ups due: ${sum.followup_due || 0}`
    : `Total: ${sum.total || 0} • Ready: ${sum.ready || 0} • Sent: ${sum.sent || 0} • Follow-ups due: ${sum.followup_due || 0} (auto +4d after marking Sent)`;

  if (!all.length) {
    document.getElementById('fundWrap').innerHTML = `<div class="sub" style="padding:8px 0;">No funding leads yet. Click <b>Sync Funding</b> to pull live India/Bengaluru seed &amp; Series A rounds.</div>`;
    return;
  }
  let html = `<table><thead><tr>
    <th style="min-width:210px;">Startup &amp; Round</th>
    <th style="min-width:340px;">tldr; Cold Email Draft (Editable)</th>
    <th style="min-width:170px;">Status &amp; Follow-up</th>
  </tr></thead><tbody>`;
  shown.forEach((f, idx) => {
    const eid = `fe_${idx}`, bid = `fb_${idx}`, fid = `ffu_${idx}`;
    const kEnc = encAttr(f.company_key);
    html += `<tr>
      <td>
        <strong>${esc(f.company_name)}</strong>
        ${f.is_followup_due ? `<span class="badge b-bad" style="margin-left:5px;">FOLLOW-UP DUE</span>` : ''}
        <div style="margin-top:3px;"><span class="badge b-ok">${esc(f.amount ? f.amount + ' ' : '')}${esc(f.round_label || 'Funding')}</span> <span class="sub">${esc(shortDate(f.published_at))}</span></div>
        <div class="sub" style="margin-top:4px;">${esc((f.one_liner || f.headline || '').slice(0, 140))}</div>
        <div class="row" style="margin-top:5px;gap:5px;">
          <a class="btn small" href="${esc(f.article_url)}" target="_blank" rel="noopener noreferrer">News</a>
          <a class="btn small" href="${esc(f.founder_search_url)}" target="_blank" rel="noopener noreferrer">Find Founders</a>
          <a class="btn small" href="${esc(f.email_search_url)}" target="_blank" rel="noopener noreferrer">Find Email</a>
        </div>
        <input class="contact" style="width:195px;" id="${eid}" value="${esc(f.contact_email || '')}" placeholder="founder@company.com" onblur="saveFunding(decodeURIComponent('${kEnc}'), null, '${eid}', '${bid}', '${fid}')" />
      </td>
      <td>
        <div class="sub" style="margin-bottom:3px;"><b>Subj:</b> ${esc(f.email_subject || '')}</div>
        <textarea id="${bid}" style="width:100%;min-height:92px;" onblur="saveFunding(decodeURIComponent('${kEnc}'), null, '${eid}', '${bid}', '${fid}')">${esc(f.email_body || '')}</textarea>
        <input type="hidden" id="${fid}" value="${esc(f.followup_msg || '')}" />
        <div class="row" style="margin-top:4px;gap:5px;">
          <a class="btn small primary" href="${esc(f.gmail_compose_url)}" target="_blank" rel="noopener noreferrer">Open Gmail Compose</a>
          <button class="btn small" onclick="copyFromEl('${bid}')">Copy Email</button>
          <button class="btn small" onclick="copyMsg('${encAttr(f.followup_msg || '')}', '4-day follow-up')">Copy Follow-up</button>
        </div>
      </td>
      <td>
        <select onchange="saveFunding(decodeURIComponent('${kEnc}'), this.value, '${eid}', '${bid}', '${fid}')">
          <option value="new" ${f.outreach_status==='new'?'selected':''}>New</option>
          <option value="drafted" ${f.outreach_status==='drafted'?'selected':''}>Drafted</option>
          <option value="sent" ${f.outreach_status==='sent'?'selected':''}>Sent (+4d due)</option>
          <option value="followed_up" ${f.outreach_status==='followed_up'?'selected':''}>Followed Up</option>
          <option value="replied" ${f.outreach_status==='replied'?'selected':''}>Replied</option>
          <option value="interview" ${f.outreach_status==='interview'?'selected':''}>Interview</option>
          <option value="skipped" ${f.outreach_status==='skipped'?'selected':''}>Skipped</option>
        </select>
        ${f.followup_due_at ? `<div class="sub" style="margin-top:5px;">Due: ${esc(shortDate(f.followup_due_at))}</div>` : ''}
        <div class="sub" style="margin-top:3px;">${esc(f.source_feed || '')}</div>
      </td>
    </tr>`;
  });
  html += `</tbody></table>`;
  document.getElementById('fundWrap').innerHTML = html;
}

refresh();
setInterval(() => {
  if (STATE?.is_running) loadStatus().then(() => { if (!STATE?.is_running) refresh(); });
  if (ACCEPTED?.is_syncing) loadAccepted();
  if (YC?.is_syncing) loadYc();
  if (FUND?.is_syncing) loadFunding();
}, 3000);
</script>
</body>
</html>
"""


class AutoJobsUIHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 512 * 1024))
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html", "/tailor"):
            body = TAILOR_HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/queue":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/tailor/recent":
            self._send_json({"items": list_recent_tailored(limit=15)})
            return

        if path == "/api/tailor/load":
            qs = urllib.parse.parse_qs(parsed.query)
            prefix = (qs.get("prefix") or [""])[0]
            res = load_saved_tailored(prefix)
            self._send_json(res, status=200 if res.get("status") == "ok" else 404)
            return

        if path == "/api/tailor/pdf":
            qs = urllib.parse.parse_qs(parsed.query)
            name = Path((qs.get("name") or [""])[0]).name
            if not name.lower().endswith(".pdf"):
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            candidate = (TAILORED_DIR / name).resolve()
            try:
                candidate.relative_to(TAILORED_DIR.resolve())
            except ValueError:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            if not candidate.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            payload = candidate.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition", f'inline; filename="{candidate.name}"')
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if path == "/api/status":
            with _RUN_LOCK:
                running = _IS_RUNNING
            self._send_json(
                {
                    "is_running": running,
                    "config": get_config(),
                    "last_run": load_json_safe(AUTO_STATUS_FILE, {}),
                    "schedule": _query_schedule_info(),
                    "log_tail": _read_log_tail(),
                    "last_tailor_msg": _LAST_TAILOR_MSG,
                }
            )
            return

        if path == "/api/jobs":
            qs = urllib.parse.parse_qs(parsed.query)
            view = (qs.get("view") or ["all"])[0]
            query = (qs.get("query") or [""])[0]
            limit = int((qs.get("limit") or ["100"])[0])
            thr = int(get_config()["tailor_threshold"])
            self._send_json(list_pipeline_jobs(DB_PATH, view=view, query=query, limit=limit, threshold=thr))
            return

        if path == "/api/accepted":
            qs = urllib.parse.parse_qs(parsed.query)
            days = int((qs.get("days") or [str(DEFAULT_LOOKBACK_DAYS)])[0])
            st_filter = (qs.get("status") or [""])[0]
            hide_noise = (qs.get("hide_noise") or ["1"])[0] != "0"
            data = list_accepted_connections(DB_PATH, max_days=days, status_filter=st_filter, hide_noise=hide_noise)
            with _SYNC_LOCK:
                data["is_syncing"] = _IS_SYNCING_ACCEPTED
                data["last_sync"] = dict(_LAST_SYNC_RESULT)
            self._send_json(data)
            return

        if path == "/api/funding":
            qs = urllib.parse.parse_qs(parsed.query)
            st_filter = (qs.get("status") or [""])[0]
            q = (qs.get("query") or [""])[0]
            data = list_funding_leads(DB_PATH, status_filter=st_filter, query=q)
            with _FUND_LOCK:
                data["is_syncing"] = _IS_SYNCING_FUND
                data["last_sync"] = dict(_LAST_FUND_RESULT)
            self._send_json(data)
            return

        if path == "/api/interview_prep/list":
            from applypilot.enrichment.interview_prep_pack import list_interview_packs
            self._send_json({"items": list_interview_packs(limit=25)})
            return

        if path == "/api/watchlist":
            prefs = load_search_preferences()
            self._send_json({"items": prefs.get("watchlist_companies") or [], "excluded_companies": prefs.get("excluded_companies") or []})
            return

        if path == "/api/yc":
            qs = urllib.parse.parse_qs(parsed.query)
            st_filter = (qs.get("status") or [""])[0]
            q = (qs.get("query") or [""])[0]
            data = list_yc_companies(DB_PATH, status_filter=st_filter, query=q)
            with _YC_LOCK:
                data["is_syncing"] = _IS_SYNCING_YC
                data["last_sync"] = dict(_LAST_YC_RESULT)
            self._send_json(data)
            return

        m_res = re.match(r"^/api/resume/(\d+)$", path)
        if m_res:
            rowid = int(m_res.group(1))
            conn = get_db_conn(DB_PATH)
            try:
                row = conn.execute("SELECT tailored_resume_path FROM jobs WHERE rowid = ?", (rowid,)).fetchone()
            finally:
                conn.close()
            if not row or not row["tailored_resume_path"]:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            raw_path = Path(str(row["tailored_resume_path"]))
            candidate = (raw_path if raw_path.is_absolute() else (APP_DIR / raw_path)).resolve()
            try:
                candidate.relative_to(APP_DIR.resolve())
            except ValueError:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            if not candidate.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(str(candidate))
            payload = candidate.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime or "application/pdf")
            self.send_header("Content-Disposition", f'inline; filename="{candidate.name}"')
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_json_body()

        if path == "/api/tailor/generate":
            res = generate_tailored_from_input(
                url=str(body.get("url") or ""),
                pasted_jd=str(body.get("pasted_jd") or ""),
                company=str(body.get("company") or ""),
                title=str(body.get("title") or ""),
                use_llm=bool(body.get("use_llm", True)),
            )
            code = 200 if res.get("status") in ("ok", "needs_jd") else 400
            self._send_json(res, status=code)
            return

        if path == "/api/tailor/recompile":
            res = recompile_custom_tex(
                tex_content=str(body.get("tex_content") or ""),
                company=str(body.get("company") or ""),
                title=str(body.get("title") or ""),
                prefix=str(body.get("prefix") or ""),
                auto_tighten=bool(body.get("auto_tighten", False)),
            )
            self._send_json(res, status=200 if res.get("status") == "ok" else 400)
            return

        if path == "/api/jobs/check_link":
            url = str(body.get("url") or "").strip()
            pasted_jd = str(body.get("pasted_jd") or "")
            thr = int(get_config()["tailor_threshold"])
            res = check_job_link(url, pasted_jd=pasted_jd, threshold=thr, auto_tailor=True, use_llm=True, db_path=DB_PATH)
            code = 200 if res.get("status") in ("ok", "needs_jd") else 400
            self._send_json(res, status=code)
            return

        if path == "/api/run":
            ok, msg = _launch_pipeline_bg()
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
            return

        if path == "/api/config":
            cfg = save_config(body)
            self._send_json({"ok": True, "config": cfg})
            return

        m_apply = re.match(r"^/api/jobs/(\d+)/apply$", path)
        if m_apply:
            rowid = int(m_apply.group(1))
            status = str(body.get("status") or "").strip()
            try:
                changed = update_apply_status(rowid, status, db_path=DB_PATH)
                self._send_json({"ok": changed}, status=200 if changed else 404)
            except ValueError as exc:
                self._send_json({"ok": False, "message": str(exc)}, status=400)
            return

        m_ref = re.match(r"^/api/jobs/(\d+)/referral$", path)
        if m_ref:
            rowid = int(m_ref.group(1))
            try:
                changed = update_referral_tracking(
                    rowid,
                    referral_status=body.get("referral_status"),
                    referral_contact=body.get("referral_contact"),
                    referral_notes=body.get("referral_notes"),
                    db_path=DB_PATH,
                )
                self._send_json({"ok": changed}, status=200 if changed else 404)
            except ValueError as exc:
                self._send_json({"ok": False, "message": str(exc)}, status=400)
            return

        m_tailor = re.match(r"^/api/jobs/(\d+)/tailor$", path)
        if m_tailor:
            ok, msg = _launch_single_tailor_bg(int(m_tailor.group(1)))
            self._send_json({"ok": ok, "message": msg})
            return

        if path == "/api/accepted/sync":
            max_days = max(1, min(int(body.get("max_days") or DEFAULT_LOOKBACK_DAYS), 90))
            ok, msg = _launch_accepted_sync_bg(max_days=max_days)
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
            return

        if path == "/api/accepted/update":
            prof_url = str(body.get("profile_url") or "").strip()
            if not prof_url:
                self._send_json({"ok": False, "message": "profile_url required"}, status=400)
                return
            try:
                changed = update_accepted_followup(
                    prof_url,
                    msg_status=body.get("msg_status"),
                    personalized_msg=body.get("personalized_msg"),
                    company=body.get("company"),
                    notes=body.get("notes"),
                    db_path=DB_PATH,
                )
                self._send_json({"ok": changed}, status=200 if changed else 404)
            except ValueError as exc:
                self._send_json({"ok": False, "message": str(exc)}, status=400)
            return

        if path == "/api/interview_prep":
            from applypilot.enrichment.interview_prep_pack import generate_interview_prep_pack
            res = generate_interview_prep_pack(
                company=str(body.get("company") or ""),
                role_title=str(body.get("role_title") or "Backend Software Engineer"),
                industry=str(body.get("industry") or ""),
                jd_text=str(body.get("jd_text") or ""),
                job_rowid=int(body["job_rowid"]) if body.get("job_rowid") else None,
                use_llm=bool(body.get("use_llm", True)),
                db_path=DB_PATH,
            )
            self._send_json(res, status=200 if res.get("status") == "ok" else 400)
            return

        if path == "/api/sheets/sync":
            from applypilot.export.gsheets_sync import sync_to_google_sheets
            res = sync_to_google_sheets(push_remote=bool(body.get("push_remote", False)))
            self._send_json(res, status=200 if res.get("status") == "ok" else 500)
            return

        if path == "/api/yc/sync":
            ok, msg = _launch_yc_sync_bg()
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
            return

        if path == "/api/funding/sync":
            ok, msg = _launch_funding_sync_bg()
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
            return

        if path == "/api/funding/update":
            ckey = str(body.get("company_key") or "").strip()
            if not ckey:
                self._send_json({"ok": False, "message": "company_key required"}, status=400)
                return
            try:
                changed = update_funding_lead(
                    ckey,
                    outreach_status=body.get("outreach_status"),
                    contact_email=body.get("contact_email"),
                    email_body=body.get("email_body"),
                    followup_msg=body.get("followup_msg"),
                    notes=body.get("notes"),
                    db_path=DB_PATH,
                )
                self._send_json({"ok": changed}, status=200 if changed else 404)
            except ValueError as exc:
                self._send_json({"ok": False, "message": str(exc)}, status=400)
            return

        if path == "/api/yc/update":
            slug = str(body.get("slug") or "").strip()
            if not slug:
                self._send_json({"ok": False, "message": "slug required"}, status=400)
                return
            try:
                changed = update_yc_outreach(
                    slug,
                    outreach_status=body.get("outreach_status"),
                    notes=body.get("notes"),
                    db_path=DB_PATH,
                )
                self._send_json({"ok": changed}, status=200 if changed else 404)
            except ValueError as exc:
                self._send_json({"ok": False, "message": str(exc)}, status=400)
            return

        self.send_error(HTTPStatus.NOT_FOUND)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ApplyPilot Single-Screen Queue UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8501)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    url = f"http://{args.host}:{args.port}/"
    try:
        server = ThreadingHTTPServer((args.host, args.port), AutoJobsUIHandler)
    except OSError:
        print(f"ApplyPilot Queue UI is already running at {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return 0

    print(f"ApplyPilot Queue UI running at {url} (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
