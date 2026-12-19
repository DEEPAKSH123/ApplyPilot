"""Simple Multi-Agent Job Auto-Apply Control Tower UI (http://127.0.0.1:8501).

Directly mirrors `D:\\Youtube agents\\dashboard.py` — clean, fast, zero-framework,
showing ONLY the 4 essential things:
1. Prepare Pipeline Status (Analytics -> Scout -> Crafter+Critic -> Outreach Optimizer)
2. Apply Pipeline Status (HITL-Gated Prefill & Review Mode — auto_submit=False)
3. Job Approval & Auto-Apply Queue (Approve / Reject / Open / PDF / Prefill / Mark Applied)
4. What Agent 1, Agent 2, Agent 3, Critic (4), and Outreach Agents (5a/5b) reasoned & chose

Browser safety invariants:
- Native HTML `<a href="..." target="_blank" rel="noopener noreferrer">` only (never `window.open`).
- Clipboard copies use native `navigator.clipboard.writeText(...)`.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from applypilot.config import APP_DIR, DB_PATH, load_env
from applypilot.multi_agent.agent_applier import run_applier_agent
from applypilot.multi_agent.contracts import (
    APPLICATION_PACKS_FILE,
    APPLY_RESULTS_FILE,
    MULTI_AGENT_LOGS_DIR,
    OPTIMIZED_OUTREACH_FILE,
    OUTREACH_FEEDBACK_FILE,
    SCOUTED_CANDIDATES_FILE,
    STRATEGY_PROFILE_FILE,
    load_json_safe,
)
from applypilot.multi_agent.lifecycle_db import (
    get_lifecycle_connection,
    get_pipeline_counts,
    get_recent_runs,
    list_lifecycle_items,
    mark_lifecycle_applied,
    set_hitl_status,
)

load_env()

IST_TZ = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")
CODE_ROOT = Path(__file__).resolve().parents[2]

_JOB_LOCK = threading.Lock()
_CURRENT_JOB: dict[str, Any] | None = None


def _no_window_flag() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _parse_phase_log(phase: str) -> dict[str, Any]:
    log_path = MULTI_AGENT_LOGS_DIR / f"{phase}_pipeline.log"
    if not log_path.is_file():
        return {"phase": phase, "status": "not_run", "last_time": "-", "steps": [], "tail": ""}

    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    start_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        if f"=== Pipeline phase '{phase}' starting" in lines[i]:
            start_idx = i
            break
    recent = lines[start_idx:] if start_idx >= 0 else lines[-80:]

    status = "running" if start_idx >= 0 else "unknown"
    last_time = "-"
    steps: list[dict[str, str]] = []
    for line in recent:
        m_ts = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s", line)
        if m_ts:
            last_time = m_ts.group(1)
        m_ok = re.search(r"STEP OK \[([^\]]+)\] in ([\d.]+s)", line)
        if m_ok:
            steps.append({"step": m_ok.group(1), "status": "ok", "info": m_ok.group(2)})
        m_fail = re.search(r"STEP FAILED \[([^\]]+)\] rc=(\d+)", line)
        if m_fail:
            steps.append({"step": m_fail.group(1), "status": "failed", "info": f"rc={m_fail.group(2)}"})
        if f"=== Pipeline phase '{phase}' completed successfully ===" in line:
            status = "ok"
        elif "STEP FAILED" in line or "Orchestrator aborted" in line:
            status = "failed"

    return {
        "phase": phase,
        "status": status,
        "last_time": last_time,
        "steps": steps,
        "tail": "\n".join(recent[-45:]),
    }


def _launch_background_phase(
    phase: str,
    *,
    limit: int = 5,
    live_discover: bool = False,
    tailor_pdf: bool = False,
    no_llm: bool = False,
) -> tuple[bool, str]:
    global _CURRENT_JOB
    if phase not in ("prepare", "apply"):
        return False, f"Unknown phase: {phase}"

    cmd = [sys.executable, "-m", "applypilot.multi_agent.orchestrator", phase, "--limit", str(max(1, min(limit, 20)))]
    if phase == "prepare":
        if live_discover:
            cmd.append("--discover")
        if tailor_pdf:
            cmd.append("--tailor-pdf")
        if no_llm:
            cmd.append("--no-llm")

    with _JOB_LOCK:
        if _CURRENT_JOB and _CURRENT_JOB.get("status") == "running":
            return False, f"'{_CURRENT_JOB['action']}' is already running."
        _CURRENT_JOB = {
            "action": phase,
            "status": "running",
            "started_at": datetime.now(IST_TZ).strftime("%Y-%m-%d %H:%M:%S IST"),
            "output_tail": "",
        }

    def _runner() -> None:
        global _CURRENT_JOB
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(CODE_ROOT) + (os.pathsep + existing_pp if existing_pp else "")
        env["PYTHONUTF8"] = "1"
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(CODE_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_no_window_flag(),
            )
            tail = "\n".join((proc.stdout or "").splitlines()[-45:])
            with _JOB_LOCK:
                if _CURRENT_JOB:
                    _CURRENT_JOB["status"] = "ok" if proc.returncode == 0 else "failed"
                    _CURRENT_JOB["output_tail"] = tail
        except Exception as exc:
            with _JOB_LOCK:
                if _CURRENT_JOB:
                    _CURRENT_JOB["status"] = "failed"
                    _CURRENT_JOB["output_tail"] = str(exc)

    threading.Thread(target=_runner, daemon=True).start()
    return True, f"Started {phase} pipeline"


def _launch_single_prefill(rowid: int) -> tuple[bool, str]:
    """Run Agent 6 in Review Mode (`auto_submit=False`) for a single approved job."""
    global _CURRENT_JOB
    conn = get_lifecycle_connection(DB_PATH)
    try:
        row = conn.execute(
            "SELECT job_rowid, title, company, hitl_status, is_referral_community FROM agent_job_lifecycle WHERE job_rowid = ?",
            (rowid,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return False, f"Job #{rowid} not found in lifecycle queue."
    if row["hitl_status"] != "approved":
        return False, "Approve this job first before running Prefill."

    with _JOB_LOCK:
        if _CURRENT_JOB and _CURRENT_JOB.get("status") == "running":
            return False, f"'{_CURRENT_JOB['action']}' is already running."
        _CURRENT_JOB = {
            "action": f"prefill #{rowid}",
            "status": "running",
            "started_at": datetime.now(IST_TZ).strftime("%Y-%m-%d %H:%M:%S IST"),
            "output_tail": f"Opening {row['title']} @ {row['company']} in Review Mode (auto_submit=False)...",
        }

    def _runner() -> None:
        global _CURRENT_JOB
        try:
            res = run_applier_agent(limit=1, require_approval=True, target_rowid=rowid)
            item_res = (res.get("results") or [{}])[0]
            ok = item_res.get("status") in ("prefilled", "needs_review")
            with _JOB_LOCK:
                if _CURRENT_JOB:
                    _CURRENT_JOB["status"] = "ok" if ok else "failed"
                    _CURRENT_JOB["output_tail"] = json.dumps(res, indent=2)
        except Exception as exc:
            with _JOB_LOCK:
                if _CURRENT_JOB:
                    _CURRENT_JOB["status"] = "failed"
                    _CURRENT_JOB["output_tail"] = str(exc)

    threading.Thread(target=_runner, daemon=True).start()
    return True, f"Launching prefill (Review Mode) for #{rowid}"


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>ApplyPilot — Multi-Agent Auto-Apply</title>
<style>
  :root {
    --bg:#0d1117; --card:#161b22; --card2:#11161e; --border:#30363d;
    --text:#e6edf3; --muted:#8b949e; --accent:#58a6ff;
    --green:#3fb950; --amber:#e3b341; --red:#f85149; --violet:#bc8cff;
  }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.4; }
  header { padding:14px 22px; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; align-items:center; background:var(--card2); position:sticky; top:0; z-index:10; gap:12px; flex-wrap:wrap; }
  h1 { margin:0; font-size:18px; letter-spacing:-0.01em; }
  h2 { margin:0 0 10px; font-size:15px; display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; }
  .sub { color:var(--muted); font-size:12px; }
  main { max-width:1240px; margin:0 auto; padding:20px; display:grid; gap:18px; }
  .grid2 { display:grid; grid-template-columns:repeat(auto-fit,minmax(360px,1fr)); gap:16px; }
  .stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(130px,1fr)); gap:10px; }
  .stat { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:12px 14px; }
  .stat .num { font-size:22px; font-weight:700; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px; }
  .btn { border:1px solid var(--border); background:#21262d; color:var(--text); padding:6px 11px; border-radius:7px; cursor:pointer; font-size:12px; font-weight:600; text-decoration:none; display:inline-flex; align-items:center; gap:5px; }
  .btn:hover { border-color:var(--accent); }
  .btn.primary { background:#1f6feb; border-color:#388bfd; }
  .btn.approve { background:rgba(46,160,67,.18); border-color:rgba(63,185,80,.45); color:#56d364; }
  .btn.danger { background:rgba(248,81,73,.14); border-color:rgba(248,81,73,.4); color:#ff7b72; }
  .btn.small { padding:4px 8px; font-size:11px; }
  .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:10px; }
  .badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:0.02em; }
  .b-ok,.b-PASS,.b-passed,.b-approved,.b-applied,.b-prefilled { background:rgba(46,160,67,.2); color:var(--green); }
  .b-failed,.b-rejected,.b-SWAP_JOB,.b-flag { background:rgba(248,81,73,.2); color:var(--red); }
  .b-running,.b-not_run,.b-unknown,.b-pending,.b-needs_review,.b-REWRITE_PACK,.b-shortlisted,.b-crafted,.b-optimized { background:rgba(210,153,34,.18); color:var(--amber); }
  .b-info { background:rgba(88,166,255,.15); color:var(--accent); }
  .b-purple { background:rgba(188,140,255,.16); color:var(--violet); }
  .chip { display:inline-block; padding:2px 7px; border-radius:6px; font-size:11px; background:#21262d; border:1px solid var(--border); color:#c9d1d9; margin:2px 4px 2px 0; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; }
  th, td { text-align:left; padding:9px 8px; border-bottom:1px solid var(--border); vertical-align:top; }
  th { color:var(--muted); font-weight:600; font-size:11.5px; text-transform:uppercase; }
  .table-wrap { overflow-x:auto; }
  pre { background:#0d1117; border:1px solid var(--border); border-radius:8px; padding:10px; font-size:11.5px; max-height:240px; overflow:auto; white-space:pre-wrap; margin:8px 0 0; }
  a { color:var(--accent); text-decoration:none; }
  a:hover { text-decoration:underline; }
  input[type=number], select { background:#0d1117; color:var(--text); border:1px solid var(--border); border-radius:6px; padding:4px 7px; font-size:12px; width:64px; }
  label.chk { font-size:12px; color:var(--muted); display:inline-flex; align-items:center; gap:4px; cursor:pointer; }
  .safety { background:rgba(88,166,255,.08); border:1px solid rgba(88,166,255,.28); color:#a5d6ff; border-radius:8px; padding:8px 11px; font-size:12px; margin-top:8px; }
  .diff-box { background:#0d1117; border:1px solid var(--border); border-radius:8px; padding:9px 11px; margin-top:8px; font-size:12px; }
  .bar-row { display:flex; align-items:center; gap:8px; font-size:11.5px; margin:3px 0; }
  .bar-track { flex:1; background:#21262d; height:6px; border-radius:4px; overflow:hidden; }
  .bar-fill { height:100%; background:var(--accent); }
  .toast { position:fixed; bottom:18px; right:18px; background:#238636; color:#fff; padding:9px 14px; border-radius:8px; font-size:12.5px; font-weight:600; display:none; z-index:99; }
</style>
</head>
<body>
<header>
  <div>
    <h1>ApplyPilot — Multi-Agent Auto-Apply</h1>
    <div class="sub" id="jobBanner">Loading multi-agent pipeline state...</div>
  </div>
  <div class="row" style="margin-top:0;">
    <a class="btn" href="http://localhost:8765" target="_blank" rel="noopener noreferrer">Full Dashboard (:8765)</a>
    <button class="btn" onclick="refresh()">Refresh</button>
  </div>
</header>
<main id="app"></main>
<div class="toast" id="toast"></div>
<script>
let DATA = null;
let OPEN_LOG = '';
let FILTER = 'all';

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function toast(msg, isErr=false) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.background = isErr ? '#da3633' : '#238636';
  el.style.display = 'block';
  clearTimeout(window._t);
  window._t = setTimeout(() => { el.style.display = 'none'; }, 2600);
}

function encAttr(s) {
  return encodeURIComponent(String(s ?? '')).replace(/'/g, '%27');
}

async function copyText(text, label) {
  try {
    await navigator.clipboard.writeText(text || '');
    toast(`Copied ${label}`);
  } catch (e) {
    toast('Clipboard blocked — copy manually from card', true);
  }
}

async function api(url, opts) {
  const r = await fetch(url, opts);
  const data = await r.json();
  return { ok: r.ok, status: r.status, data };
}

async function refresh() {
  const res = await api('/api/state');
  if (res.ok) {
    DATA = res.data;
    render();
  }
}

async function runPhase(phase) {
  const limit = Number(document.getElementById('packLimit')?.value || 5);
  const liveDiscover = Boolean(document.getElementById('chkDiscover')?.checked);
  const tailorPdf = Boolean(document.getElementById('chkTailorPdf')?.checked);
  const msg = phase === 'apply'
    ? 'Launch Apply Phase (Prefill & Review Mode, auto_submit=False) for APPROVED jobs only?'
    : `Run Prepare Phase (Analytics → Scout → Crafter+Critic → Outreach) for top ${limit} jobs?`;
  if (!confirm(msg)) return;
  const res = await api('/api/run', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ phase, limit, discover: liveDiscover, tailor_pdf: tailorPdf }),
  });
  toast(res.data.message || (res.ok ? 'Started' : 'Failed'), !res.ok);
  await refresh();
}

async function setHitl(rowid, status) {
  const res = await api(`/api/items/${rowid}/hitl`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ hitl_status: status }),
  });
  toast(res.ok ? `#${rowid} marked ${status}` : (res.data.message || 'Error'), !res.ok);
  await refresh();
}

async function prefillSingle(rowid) {
  const res = await api(`/api/items/${rowid}/prefill`, { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
  toast(res.data.message || 'Launching prefill...', !res.ok);
  await refresh();
}

async function markApplied(rowid) {
  if (!confirm(`Confirm you submitted job #${rowid} and want to mark it Applied?`)) return;
  const res = await api(`/api/items/${rowid}/mark_applied`, { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
  toast(res.ok ? `#${rowid} marked Applied` : (res.data.message || 'Error'), !res.ok);
  await refresh();
}

function toggleLog(phase) {
  OPEN_LOG = (OPEN_LOG === phase) ? '' : phase;
  render();
}

function setFilter(f) {
  FILTER = f;
  render();
}

function renderSteps(info) {
  return (info.steps || []).map(s =>
    `<span class="badge b-${esc(s.status)}" style="margin:2px 6px 2px 0;">${esc(s.step)}: ${esc(s.status)} (${esc(s.info)})</span>`
  ).join('') || '<span class="sub">No step logs yet</span>';
}

function scoreBar(label, val, maxVal) {
  const pct = Math.max(0, Math.min(100, ((Number(val) || 0) / maxVal) * 100));
  return `<div class="bar-row"><span style="width:128px;color:var(--muted);">${esc(label)}</span><div class="bar-track"><div class="bar-fill" style="width:${pct.toFixed(0)}%;"></div></div><span style="width:42px;text-align:right;">${esc(val)}/${maxVal}</span></div>`;
}

function render() {
  const job = DATA.running_job;
  const counts = DATA.counts || {};
  const banner = document.getElementById('jobBanner');
  banner.textContent = (job && job.status === 'running')
    ? `Running ${job.action} (started ${job.started_at})...`
    : `YouTube-style 6-Agent Architecture • HITL Approval Gate ON • Prefill & Review Mode (auto_submit=False)`;

  const prep = DATA.prepare || {};
  const app = DATA.apply || {};
  const items = DATA.lifecycle_items || [];
  const packs = DATA.application_packs || [];
  const optList = DATA.optimized_outreach || [];
  const optById = Object.fromEntries(optList.map(o => [o.rowid, o]));
  const profile = DATA.strategy_profile || {};
  const scouted = DATA.scouted_candidates || [];

  const filteredItems = items.filter(it => {
    if (FILTER === 'approved') return it.hitl_status === 'approved' && it.state !== 'applied';
    if (FILTER === 'pending') return it.hitl_status === 'pending';
    if (FILTER === 'applied') return it.state === 'applied';
    return true;
  });

  let html = '';

  // Compact KPI row
  html += `<div class="stats">
    <div class="stat"><div class="sub">Shortlisted</div><div class="num">${esc(counts.total || 0)}</div></div>
    <div class="stat"><div class="sub">Packs Ready</div><div class="num">${esc((counts.crafted || 0) + (counts.optimized || 0))}</div></div>
    <div class="stat"><div class="sub">Pending HITL</div><div class="num" style="color:var(--amber);">${esc(counts.pending_hitl || 0)}</div></div>
    <div class="stat"><div class="sub">Approved Queue</div><div class="num" style="color:var(--green);">${esc(counts.approved_ready_to_apply || 0)}</div></div>
    <div class="stat"><div class="sub">Prefilled</div><div class="num" style="color:var(--accent);">${esc(counts.prefilled || 0)}</div></div>
    <div class="stat"><div class="sub">Applied</div><div class="num" style="color:var(--violet);">${esc(counts.applied || 0)}</div></div>
  </div>`;

  // 1 & 2: Two-Phase Pipeline Cards
  html += `<div class="grid2">
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>1. Prepare Pipeline (Agents 1 → 2 → 3+4 → 5a/5b)</strong>
        <span class="badge b-${esc(prep.status)}">${esc(prep.status)}</span>
      </div>
      <div class="sub" style="margin-top:6px;">Last Run: <b>${esc(prep.last_time)}</b> &bull; Flow: Analytics → Scout → Crafter/Critic → Outreach Optimizer</div>
      <div style="margin-top:10px;">${renderSteps(prep)}</div>
      <div class="row">
        <label class="sub">Packs:</label>
        <input type="number" id="packLimit" min="1" max="15" value="5" />
        <label class="chk"><input type="checkbox" id="chkDiscover" /> Live scrape</label>
        <label class="chk"><input type="checkbox" id="chkTailorPdf" /> JIT PDF</label>
        <button class="btn primary" onclick="runPhase('prepare')">Run Prepare</button>
        <button class="btn" onclick="toggleLog('prepare')">${OPEN_LOG === 'prepare' ? 'Hide Log' : 'View Log'}</button>
      </div>
      ${OPEN_LOG === 'prepare' ? `<pre>${esc(prep.tail || '(empty)')}</pre>` : ''}
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>2. Apply Pipeline (Agent 6 — HITL-Gated Executor)</strong>
        <span class="badge b-${esc(app.status)}">${esc(app.status)}</span>
      </div>
      <div class="sub" style="margin-top:6px;">Last Run: <b>${esc(app.last_time)}</b> &bull; Ready in Approved Queue: <b>${esc(counts.approved_ready_to_apply || 0)}</b></div>
      <div class="safety">Human-in-the-Loop Safe Mode: only <b>APPROVED</b> jobs launch, in Playwright <b>Review Mode</b> (<code>auto_submit=False</code>) — fields &amp; resume prefill, then pause for your Submit click.</div>
      <div style="margin-top:10px;">${renderSteps(app)}</div>
      <div class="row">
        <button class="btn approve" onclick="runPhase('apply')">Run Apply (Approved Only)</button>
        <button class="btn" onclick="toggleLog('apply')">${OPEN_LOG === 'apply' ? 'Hide Log' : 'View Log'}</button>
      </div>
      ${OPEN_LOG === 'apply' ? `<pre>${esc(app.tail || '(empty)')}</pre>` : ''}
    </div>
  </div>`;

  if (job && job.output_tail) {
    html += `<div class="card"><strong>Latest Interactive Run (${esc(job.action)} — <span class="badge b-${esc(job.status)}">${esc(job.status)}</span>)</strong><pre>${esc(job.output_tail)}</pre></div>`;
  }

  // 3: HITL Approval & Auto-Apply Queue
  html += `<section class="card">
    <h2>
      <span>3. Job Approval &amp; Auto-Apply Queue (${filteredItems.length})</span>
      <span class="row" style="margin:0;">
        <button class="btn small ${FILTER==='all'?'primary':''}" onclick="setFilter('all')">All</button>
        <button class="btn small ${FILTER==='pending'?'primary':''}" onclick="setFilter('pending')">Pending</button>
        <button class="btn small ${FILTER==='approved'?'primary':''}" onclick="setFilter('approved')">Approved</button>
        <button class="btn small ${FILTER==='applied'?'primary':''}" onclick="setFilter('applied')">Applied</button>
      </span>
    </h2>`;
  if (!filteredItems.length) {
    html += `<div class="sub">No jobs in this filter yet. Click <b>Run Prepare</b> to scout, craft, critique, and optimize your first batch.</div>`;
  } else {
    html += `<div class="table-wrap"><table><thead><tr>
      <th>Role &amp; Company</th><th>Profile / State</th><th>Scout / Critic</th><th>HITL</th><th>Actions</th>
    </tr></thead><tbody>`;
    for (const it of filteredItems) {
      const targetUrl = it.application_url || it.job_url || '';
      const hasUrl = targetUrl.startsWith('http://') || targetUrl.startsWith('https://');
      const factBadge = it.factual_accuracy_ok === 0
        ? `<span class="badge b-flag">Fact Flag</span>`
        : (it.factual_accuracy_ok === 1 ? `<span class="badge b-ok">Grounded</span>` : '');
      const commTag = it.is_referral_community ? `<span class="badge b-purple">Referral/Comm</span>` : '';
      const errNote = it.error_message ? `<div class="sub" style="color:var(--amber);margin-top:3px;">${esc(it.error_message)}</div>` : '';

      html += `<tr>
        <td>
          <strong>${esc(it.title)}</strong><br>
          <span class="sub">${esc(it.company)} &bull; ${esc(it.location)}</span> ${commTag}
          ${it.num_applicants != null ? `<div class="sub">${esc(it.num_applicants)} applicants</div>` : ''}
          ${errNote}
        </td>
        <td>
          <span class="badge b-info">${esc(it.matched_profile || '-')}</span><br>
          <span class="badge b-${esc(it.state)}" style="margin-top:4px;">${esc(it.state)}</span>
        </td>
        <td>
          <div>Scout: <b>${it.scout_score != null ? esc(it.scout_score) : '-'}</b></div>
          <div>Critic: <b>${it.critic_score != null ? esc(it.critic_score) + '/10' : '-'}</b> ${factBadge}</div>
        </td>
        <td><span class="badge b-${esc(it.hitl_status)}">${esc(it.hitl_status)}</span></td>
        <td>
          <div class="row" style="margin:0;gap:5px;">
            ${hasUrl ? `<a class="btn small" href="${esc(targetUrl)}" target="_blank" rel="noopener noreferrer">Open Job</a>` : ''}
            ${it.resume_path ? `<a class="btn small" href="/api/file/${esc(it.job_rowid)}" target="_blank" rel="noopener noreferrer">PDF</a>` : ''}
            ${it.hitl_status !== 'approved' && it.state !== 'applied' ? `<button class="btn small approve" onclick="setHitl(${it.job_rowid}, 'approved')">Approve</button>` : ''}
            ${it.hitl_status === 'approved' && it.state !== 'applied' ? `<button class="btn small primary" onclick="prefillSingle(${it.job_rowid})">Prefill</button>` : ''}
            ${it.state !== 'applied' ? `<button class="btn small" onclick="markApplied(${it.job_rowid})">Mark Applied</button>` : ''}
            ${it.optimized_linkedin_dm ? `<button class="btn small" onclick="copyText(decodeURIComponent('${encAttr(it.optimized_linkedin_dm)}'), 'DM')">Copy DM</button>` : ''}
            ${it.state !== 'applied' ? `<button class="btn small danger" onclick="setHitl(${it.job_rowid}, 'rejected')">Reject</button>` : ''}
          </div>
        </td>
      </tr>`;
    }
    html += `</tbody></table></div>`;
  }
  html += `</section>`;

  // 4a: Agent 3 + Agent 4 (Critic) + Agent 5 (Outreach Critic -> Optimizer)
  html += `<section class="card">
    <h2>4. Why Today's Application Packs Were Chosen &amp; Critiqued (${packs.length})</h2>`;
  if (!packs.length) {
    html += `<div class="sub">No crafted application packs yet. Run <b>Prepare</b> to generate packs with Critic scoring &amp; Outreach optimization.</div>`;
  } else {
    html += `<div class="grid2">`;
    for (const p of packs) {
      const d = p.draft || {};
      const c = p.critic || {};
      const s = c.scores || {};
      const opt = optById[p.rowid];
      const flags = [...(c.hallucination_flags || []), ...(c.hard_check_failures || [])];
      html += `<div class="card" style="background:var(--card2);">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
          <div>
            <strong>${esc(d.title)}</strong>
            <div class="sub">${esc(d.company)} &bull; ${esc(d.location)} &bull; Attempt ${esc(p.history_attempts || 1)}</div>
          </div>
          <span class="badge b-${esc(c.decision || p.status)}">${esc(c.total_score ?? '-')}/10 ${esc(c.decision || '')}</span>
        </div>
        <div class="sub" style="margin-top:8px;"><b>Why chosen:</b> ${esc(d.why_chosen || '-')}</div>
        <div style="margin-top:8px;">
          ${scoreBar('Role Fit', s.role_fit, 2.5)}
          ${scoreBar('Experience Align', s.experience_alignment, 2.5)}
          ${scoreBar('Tech Stack Match', s.tech_stack_match, 2.0)}
          ${scoreBar('Pitch Specificity', s.pitch_specificity, 1.5)}
          ${scoreBar('Grounding/Clarity', s.grounding_and_clarity, 1.5)}
        </div>
        ${flags.length ? `<div class="sub" style="color:var(--red);margin-top:6px;"><b>Fact / Hard-Check Flags:</b> ${esc(flags.join(' | '))}</div>` : `<div class="sub" style="color:var(--green);margin-top:6px;">✓ Fact-check clean (grounded in Meesho/RVCE resume)</div>`}
        ${(c.weaknesses || []).length ? `<div class="sub" style="margin-top:5px;"><b>Critic Notes:</b> ${esc(c.weaknesses.slice(0,2).join(' • '))}</div>` : ''}
        <div class="diff-box">
          <div class="sub"><b>Optimized Pitch:</b></div>
          <div style="margin-top:3px;">${esc(d.pitch_summary || '-')}</div>
          ${opt ? `
            <div class="sub" style="margin-top:8px;"><b>Outreach Critic (before):</b> ${esc(opt.critic_overall_score_before)}/10 &rarr; <b>Optimized Subject:</b> ${esc(opt.optimized?.subject || '-')}</div>
            <div class="sub" style="margin-top:3px;"><b>LinkedIn DM (${esc((opt.optimized?.linkedin_dm || '').length)} chars):</b> ${esc(opt.optimized?.linkedin_dm || '-')}</div>
          ` : ''}
          <div class="row" style="margin-top:8px;">
            <button class="btn small" onclick="copyText(decodeURIComponent('${encAttr(opt?.optimized?.subject || d.draft_subject || '')}'), 'Subject')">Copy Subject</button>
            <button class="btn small" onclick="copyText(decodeURIComponent('${encAttr(opt?.optimized?.email_body || d.draft_email_body || '')}'), 'Email Body')">Copy Email</button>
            <button class="btn small" onclick="copyText(decodeURIComponent('${encAttr(opt?.optimized?.linkedin_dm || d.linkedin_dm_draft || '')}'), 'LinkedIn DM')">Copy DM</button>
          </div>
        </div>
      </div>`;
    }
    html += `</div>`;
  }
  html += `</section>`;

  // 4b & 4c: Agent 1 Analytics & Learnings + Agent 2 Scouted Outliers
  const wins = profile.winning_patterns || [];
  const avoids = profile.avoid_patterns || [];
  const sources = (profile.source_breakdown || []).slice(0, 6);
  html += `<div class="grid2">
    <section class="card">
      <h2>Agent 1 — Funnel Analytics &amp; Learnings</h2>
      <div class="sub">Updated: <b>${esc(profile.updated_at || '-')}</b></div>
      <div class="sub" style="margin-top:6px;">
        Applied: <b>${esc(profile.total_applied ?? '-')}</b> |
        Responses: <b>${esc(profile.total_responses ?? '-')}</b> |
        Rate: <b>${esc(profile.response_rate_pct ?? '-')}%</b> |
        Active OAs: <b>${esc(profile.active_oas ?? 0)}</b> |
        Avg Reply: <b>${profile.avg_turnaround_days != null ? esc(profile.avg_turnaround_days) + 'd' : '-'}</b>
      </div>
      ${sources.length ? `<table style="margin-top:8px;"><thead><tr><th>Source</th><th>Jobs</th><th>Applied</th><th>Resp</th><th>Rate</th></tr></thead><tbody>
        ${sources.map(s => `<tr><td>${esc(s.source)}</td><td>${esc(s.total_jobs)}</td><td>${esc(s.applied)}</td><td>${esc(s.responses)}</td><td>${esc(s.response_rate_pct)}%</td></tr>`).join('')}
      </tbody></table>` : ''}
      ${wins.length ? `<div style="margin-top:10px;"><strong style="color:var(--green);font-size:12px;">What Works:</strong>${wins.map(w => `<div class="sub">• ${esc(w)}</div>`).join('')}</div>` : ''}
      ${avoids.length ? `<div style="margin-top:8px;"><strong style="color:var(--red);font-size:12px;">Avoid:</strong>${avoids.map(a => `<div class="sub">• ${esc(a)}</div>`).join('')}</div>` : ''}
      ${profile.strategy_takeaways ? `<pre>${esc(profile.strategy_takeaways)}</pre>` : ''}
    </section>

    <section class="card">
      <h2>Agent 2 — Scouted Outliers Found (${scouted.length})</h2>
      ${!scouted.length ? `<div class="sub">No scouted jobs yet.</div>` : `
      <div class="table-wrap"><table><thead><tr><th>Role &amp; Company</th><th>Stack</th><th>Scout</th></tr></thead><tbody>
        ${scouted.slice(0, 10).map(j => `<tr>
          <td>
            <a href="${esc(j.application_url || j.url)}" target="_blank" rel="noopener noreferrer"><strong>${esc(j.title)}</strong></a>
            <div class="sub">${esc(j.company)} &bull; ${esc(j.location)}${j.num_applicants != null ? ` &bull; ${esc(j.num_applicants)} app` : ''}</div>
          </td>
          <td>${(j.matched_skills || []).slice(0, 3).map(sk => `<span class="chip">${esc(sk)}</span>`).join('')}</td>
          <td><b>${esc(j.scout_score)}</b><div class="sub">fit ${esc(j.fit_score)}</div></td>
        </tr>`).join('')}
      </tbody></table></div>`}
    </section>
  </div>`;

  document.getElementById('app').innerHTML = html;
}

refresh();
setInterval(() => { if (DATA?.running_job?.status === 'running') refresh(); }, 3000);
</script>
</body>
</html>
"""


class MultiAgentUIHandler(BaseHTTPRequestHandler):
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
        raw = self.rfile.read(min(length, 1024 * 1024))
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/state":
            conn = get_lifecycle_connection(DB_PATH)
            try:
                counts = get_pipeline_counts(conn)
                items = list_lifecycle_items(conn, limit=50, include_rejected=False)
                recent_runs = get_recent_runs(conn, limit=8)
            finally:
                conn.close()

            with _JOB_LOCK:
                job_copy = dict(_CURRENT_JOB) if _CURRENT_JOB else None

            self._send_json(
                {
                    "prepare": _parse_phase_log("prepare"),
                    "apply": _parse_phase_log("apply"),
                    "running_job": job_copy,
                    "counts": counts,
                    "lifecycle_items": items,
                    "recent_runs": recent_runs,
                    "strategy_profile": load_json_safe(STRATEGY_PROFILE_FILE, {}),
                    "scouted_candidates": load_json_safe(SCOUTED_CANDIDATES_FILE, []),
                    "application_packs": load_json_safe(APPLICATION_PACKS_FILE, []),
                    "outreach_feedback": load_json_safe(OUTREACH_FEEDBACK_FILE, []),
                    "optimized_outreach": load_json_safe(OPTIMIZED_OUTREACH_FILE, []),
                    "apply_results": load_json_safe(APPLY_RESULTS_FILE, {}),
                }
            )
            return

        m_file = re.match(r"^/api/file/(\d+)$", path)
        if m_file:
            rowid = int(m_file.group(1))
            conn = get_lifecycle_connection(DB_PATH)
            try:
                row = conn.execute(
                    "SELECT resume_path FROM agent_job_lifecycle WHERE job_rowid = ?",
                    (rowid,),
                ).fetchone()
            finally:
                conn.close()
            if not row or not row["resume_path"]:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            candidate = Path(str(row["resume_path"])).resolve()
            allowed_root = APP_DIR.resolve()
            try:
                candidate.relative_to(allowed_root)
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

        if path == "/api/run":
            ok, msg = _launch_background_phase(
                str(body.get("phase") or ""),
                limit=int(body.get("limit") or 5),
                live_discover=bool(body.get("discover")),
                tailor_pdf=bool(body.get("tailor_pdf")),
                no_llm=bool(body.get("no_llm")),
            )
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
            return

        m_hitl = re.match(r"^/api/items/(\d+)/hitl$", path)
        if m_hitl:
            rowid = int(m_hitl.group(1))
            status = str(body.get("hitl_status") or "").strip()
            if status not in ("pending", "approved", "rejected"):
                self._send_json({"ok": False, "message": "Invalid hitl_status"}, status=400)
                return
            conn = get_lifecycle_connection(DB_PATH)
            try:
                changed = set_hitl_status(conn, rowid, status)
            finally:
                conn.close()
            self._send_json({"ok": changed, "rowid": rowid, "hitl_status": status}, status=200 if changed else 404)
            return

        m_prefill = re.match(r"^/api/items/(\d+)/prefill$", path)
        if m_prefill:
            rowid = int(m_prefill.group(1))
            ok, msg = _launch_single_prefill(rowid)
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
            return

        m_applied = re.match(r"^/api/items/(\d+)/mark_applied$", path)
        if m_applied:
            rowid = int(m_applied.group(1))
            conn = get_lifecycle_connection(DB_PATH)
            try:
                changed = mark_lifecycle_applied(conn, rowid)
            finally:
                conn.close()
            self._send_json({"ok": changed, "rowid": rowid}, status=200 if changed else 404)
            return

        self.send_error(HTTPStatus.NOT_FOUND)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ApplyPilot Multi-Agent Auto-Apply Control Tower UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8501)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    url = f"http://{args.host}:{args.port}/"
    try:
        server = ThreadingHTTPServer((args.host, args.port), MultiAgentUIHandler)
    except OSError:
        print(f"Multi-Agent Auto-Apply UI is already running at {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return 0

    print(f"Multi-Agent Auto-Apply UI running at {url} (Ctrl+C to stop)")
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
