"""Simple 5-Step Job Helper UI (http://127.0.0.1:8501).

Built cleanly one step at a time — ZERO clutter:
  Step 1 [LIVE]: Automatic background + manual Job Search across configured sources
  Step 2 [Next]: JD Reader & Fit Rating (/10 — Good Fit / Not a Fit + reason)
  Step 3 [Next]: Auto-Tailor Resume PDF when score >= threshold (7 or 8)
  Step 4 [Next]: Clickable Job Link + Simple Apply Status Tracker
  Step 5 [Next]: Referral Tracking (LinkedIn & others) + Ready Message

Browser safety invariants:
- Native `<a href="..." target="_blank" rel="noopener noreferrer">` only (never `window.open`).
"""

from __future__ import annotations

import argparse
import json
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from applypilot.config import DB_PATH, load_env
from applypilot.multi_agent.simple_search import (
    ALL_SOURCES,
    SOURCE_LABELS,
    get_search_state,
    list_recent_jobs,
    maybe_trigger_auto_search,
    start_search_run,
    update_search_settings,
)

load_env()

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>ApplyPilot — Simple 5-Step Job Helper</title>
<style>
  :root {
    --bg:#0d1117; --card:#161b22; --card2:#11161e; --border:#30363d;
    --text:#e6edf3; --muted:#8b949e; --accent:#58a6ff;
    --green:#3fb950; --amber:#e3b341; --red:#f85149;
  }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.4; }
  header { padding:14px 22px; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; align-items:center; background:var(--card2); gap:12px; flex-wrap:wrap; }
  h1 { margin:0; font-size:18px; }
  h2 { margin:0 0 10px; font-size:15px; display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; }
  .sub { color:var(--muted); font-size:12px; }
  main { max-width:1180px; margin:0 auto; padding:20px; display:grid; gap:16px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px; }
  .steps { display:grid; grid-template-columns:repeat(auto-fit,minmax(175px,1fr)); gap:10px; }
  .step { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:11px 13px; }
  .step.active { border-color:#388bfd; background:rgba(31,111,235,.1); }
  .step .k { font-size:11px; color:var(--muted); font-weight:700; text-transform:uppercase; }
  .step .t { font-size:13.5px; font-weight:600; margin-top:2px; }
  .row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin-top:10px; }
  .btn { border:1px solid var(--border); background:#21262d; color:var(--text); padding:7px 13px; border-radius:7px; cursor:pointer; font-size:12.5px; font-weight:600; text-decoration:none; display:inline-flex; align-items:center; gap:6px; }
  .btn:hover { border-color:var(--accent); }
  .btn.primary { background:#1f6feb; border-color:#388bfd; }
  .btn:disabled { opacity:0.6; cursor:not-allowed; }
  .btn.small { padding:4px 9px; font-size:11.5px; }
  .badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; }
  .b-ok { background:rgba(46,160,67,.2); color:var(--green); }
  .b-running { background:rgba(88,166,255,.2); color:var(--accent); }
  .b-error { background:rgba(248,81,73,.2); color:var(--red); }
  .b-idle,.b-skipped { background:#21262d; color:var(--muted); }
  .b-amber { background:rgba(210,153,34,.18); color:var(--amber); }
  label.chk { font-size:12.5px; color:#c9d1d9; display:inline-flex; align-items:center; gap:5px; cursor:pointer; }
  input[type=text], select { background:#0d1117; color:var(--text); border:1px solid var(--border); border-radius:7px; padding:6px 10px; font-size:12.5px; }
  input[type=text] { min-width:220px; }
  .sources { display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:8px; margin-top:12px; }
  .src-box { background:#0d1117; border:1px solid var(--border); border-radius:8px; padding:9px 11px; }
  .table-wrap { overflow-x:auto; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; }
  th, td { text-align:left; padding:9px 8px; border-bottom:1px solid var(--border); vertical-align:top; }
  th { color:var(--muted); font-size:11px; text-transform:uppercase; font-weight:600; }
  a { color:var(--accent); text-decoration:none; }
  a:hover { text-decoration:underline; }
  .toast { position:fixed; bottom:18px; right:18px; background:#238636; color:#fff; padding:9px 14px; border-radius:8px; font-size:12.5px; font-weight:600; display:none; z-index:99; }
</style>
</head>
<body>
<header>
  <div>
    <h1>ApplyPilot — Simple 5-Step Job Helper</h1>
    <div class="sub" id="statusLine">Loading Step 1 status...</div>
  </div>
  <div class="row" style="margin:0;">
    <button class="btn" onclick="refresh()">Refresh</button>
  </div>
</header>
<main>
  <!-- 5-Step Roadmap (no extra clutter!) -->
  <section class="steps">
    <div class="step active">
      <div class="k">Step 1 &bull; Live</div>
      <div class="t">Job Search</div>
      <div class="sub">Auto on open + manual button</div>
    </div>
    <div class="step">
      <div class="k">Step 2 &bull; Next</div>
      <div class="t">JD Reader &amp; Fit (/10)</div>
      <div class="sub">Read JD, Good/Not fit + reason</div>
    </div>
    <div class="step">
      <div class="k">Step 3 &bull; Next</div>
      <div class="t">Auto-Tailor Resume</div>
      <div class="sub">When score &ge; 7 or 8</div>
    </div>
    <div class="step">
      <div class="k">Step 4 &bull; Next</div>
      <div class="t">Job Link &amp; Apply</div>
      <div class="sub">Click link &amp; track applied</div>
    </div>
    <div class="step">
      <div class="k">Step 5 &bull; Next</div>
      <div class="t">Referrals &amp; Message</div>
      <div class="sub">LinkedIn &amp; referral tracking</div>
    </div>
  </section>

  <!-- STEP 1: Search Card -->
  <section class="card" id="searchCard"></section>

  <!-- Clean Jobs Table -->
  <section class="card">
    <h2>
      <span id="jobsHeading">Found Jobs</span>
      <span class="row" style="margin:0;">
        <input type="text" id="filterQuery" placeholder="Filter title, company, city..." oninput="debouncedLoadJobs()" />
        <select id="filterSource" onchange="loadJobs()">
          <option value="">All sources</option>
          <option value="greenhouse">Greenhouse</option>
          <option value="lever">Lever</option>
          <option value="smartrecruiters">SmartRecruiters</option>
          <option value="ashby">Ashby</option>
          <option value="workday">Workday</option>
          <option value="linkedin">LinkedIn</option>
          <option value="indeed">Indeed</option>
          <option value="kadegree">KaDegree</option>
        </select>
        <label class="chk"><input type="checkbox" id="filterJd" onchange="loadJobs()" /> With JD only</label>
      </span>
    </h2>
    <div class="table-wrap" id="jobsTableWrap"></div>
  </section>
</main>
<div class="toast" id="toast"></div>
<script>
let SEARCH_STATE = null;
let JOBS_DATA = null;
let _debounce = null;

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function toast(msg, isErr=false) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.background = isErr ? '#da3633' : '#238636';
  el.style.display = 'block';
  clearTimeout(window._tt);
  window._tt = setTimeout(() => { el.style.display = 'none'; }, 2800);
}

function shortDate(iso) {
  if (!iso) return '-';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso).slice(0, 10);
  return d.toLocaleString('en-IN', { month:'short', day:'numeric', hour:'2-digit', minute:'2-digit' });
}

async function api(url, opts) {
  const r = await fetch(url, opts);
  const data = await r.json();
  return { ok: r.ok, status: r.status, data };
}

function debouncedLoadJobs() {
  clearTimeout(_debounce);
  _debounce = setTimeout(loadJobs, 220);
}

async function loadSearchStatus() {
  const res = await api('/api/search/status');
  if (res.ok) {
    SEARCH_STATE = res.data;
    renderSearchCard();
  }
}

async function loadJobs() {
  const q = document.getElementById('filterQuery')?.value || '';
  const src = document.getElementById('filterSource')?.value || '';
  const onlyJd = document.getElementById('filterJd')?.checked ? '1' : '0';
  const params = new URLSearchParams({ limit: '80', query: q, source: src, only_with_jd: onlyJd });
  const res = await api('/api/jobs?' + params.toString());
  if (res.ok) {
    JOBS_DATA = res.data;
    renderJobs();
  }
}

async function refresh() {
  await Promise.all([loadSearchStatus(), loadJobs()]);
}

function selectedSources() {
  return Array.from(document.querySelectorAll('input[name="srcChk"]:checked')).map(el => el.value);
}

async function saveSettings() {
  const autoEnabled = Boolean(document.getElementById('chkAuto')?.checked);
  const hours = Number(document.getElementById('selHours')?.value || 8);
  const enabledSources = selectedSources();
  const res = await api('/api/search/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      auto_search_enabled: autoEnabled,
      linkedin_hours: hours,
      enabled_sources: enabledSources,
    }),
  });
  if (res.ok) toast('Search settings saved');
}

async function runSearchNow() {
  const sources = selectedSources();
  const hours = Number(document.getElementById('selHours')?.value || 8);
  const res = await api('/api/search/run', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ sources, linkedin_hours: hours }),
  });
  toast(res.data.message || (res.ok ? 'Search started' : 'Could not start search'), !res.ok);
  await loadSearchStatus();
}

function renderSearchCard() {
  const s = SEARCH_STATE || {};
  const cfg = s.settings || {};
  const enabled = new Set(cfg.enabled_sources || ['ats', 'linkedin', 'indeed', 'workday']);
  const results = s.source_results || {};
  const sum = JOBS_DATA?.summary || {};

  document.getElementById('statusLine').textContent = s.is_running
    ? `Searching jobs now (${s.trigger || 'manual'} trigger)...`
    : `Step 1 active • Last search: ${shortDate(s.finished_at)} • ${sum.total_jobs ?? '-'} jobs stored (${sum.with_jd ?? '-'} with full JD)`;

  const sourceBoxes = Object.entries(results).map(([key, info]) => {
    const st = info.status || 'idle';
    const err = info.error ? `<div class="sub" style="color:var(--red);margin-top:4px;">${esc(info.error.slice(0, 120))}</div>` : '';
    return `<div class="src-box">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
        <label class="chk">
          <input type="checkbox" name="srcChk" value="${esc(key)}" ${enabled.has(key) ? 'checked' : ''} onchange="saveSettings()" />
          <strong>${esc(info.label || key)}</strong>
        </label>
        <span class="badge b-${esc(st)}">${esc(st)}</span>
      </div>
      <div class="sub" style="margin-top:5px;">Found: <b>${esc(info.found || 0)}</b> &bull; New: <b>${esc(info.new || 0)}</b> &bull; ${esc(info.duration_sec || 0)}s</div>
      ${err}
    </div>`;
  }).join('');

  document.getElementById('searchCard').innerHTML = `
    <h2>
      <span>Step 1 — Automatic &amp; Manual Job Search</span>
      <span class="badge ${s.is_running ? 'b-running' : (s.finished_at ? 'b-ok' : 'b-idle')}">
        ${s.is_running ? 'Searching...' : (s.finished_at ? `+${esc(s.total_new || 0)} new / ${esc(s.total_found || 0)} found` : 'Ready')}
      </span>
    </h2>
    <div class="sub">
      Runs automatically in the background when you open this page (if last search is older than <b>${esc(cfg.auto_search_cooldown_minutes || 60)} min</b>), or click below anytime.
    </div>
    <div class="row">
      <button class="btn primary" ${s.is_running ? 'disabled' : ''} onclick="runSearchNow()">
        ${s.is_running ? 'Searching...' : 'Search Jobs Now'}
      </button>
      <label class="chk">
        <input type="checkbox" id="chkAuto" ${cfg.auto_search_enabled ? 'checked' : ''} onchange="saveSettings()" />
        Auto-search on open
      </label>
      <label class="chk">
        LinkedIn window:
        <select id="selHours" onchange="saveSettings()">
          <option value="4" ${Number(cfg.linkedin_hours)===4?'selected':''}>Last 4h</option>
          <option value="8" ${Number(cfg.linkedin_hours)===8?'selected':''}>Last 8h</option>
          <option value="24" ${Number(cfg.linkedin_hours)===24?'selected':''}>Last 24h</option>
        </select>
      </label>
    </div>
    <div class="sources">${sourceBoxes}</div>
  `;
}

function renderJobs() {
  const sum = JOBS_DATA?.summary || {};
  const jobs = JOBS_DATA?.jobs || [];
  document.getElementById('jobsHeading').textContent = `Found Jobs (${jobs.length} shown of ${sum.total_jobs || 0} • ${sum.with_jd || 0} with JD)`;

  if (!jobs.length) {
    document.getElementById('jobsTableWrap').innerHTML = `<div class="sub" style="padding:12px 0;">No jobs match this filter. Click <b>Search Jobs Now</b> to fetch fresh openings.</div>`;
    return;
  }

  let html = `<table><thead><tr>
    <th>Role &amp; Company</th>
    <th>Source / Found</th>
    <th>JD Text</th>
    <th>Fit /10 <span class="sub">(Step 2)</span></th>
    <th>Resume <span class="sub">(Step 3)</span></th>
    <th>Apply <span class="sub">(Step 4)</span></th>
    <th>Referral <span class="sub">(Step 5)</span></th>
  </tr></thead><tbody>`;

  for (const j of jobs) {
    const jdBadge = j.has_jd
      ? `<span class="badge b-ok">Ready</span><div class="sub">${Math.round(j.jd_len / 100) / 10}k chars</div>`
      : `<span class="badge b-amber">Missing</span>`;
    const fitCell = (j.fit_score && j.fit_score > 0)
      ? `<b>${esc(j.fit_score)}/10</b>`
      : `<span class="sub">—</span>`;
    const resCell = j.has_tailored_resume
      ? `<span class="badge b-ok">Saved</span>`
      : `<span class="sub">—</span>`;
    const appCell = (j.apply_status || '').toLowerCase() === 'applied'
      ? `<span class="badge b-ok">Applied</span>`
      : `<a class="btn small" href="${esc(j.url)}" target="_blank" rel="noopener noreferrer">Open Job</a>`;
    const refCell = j.referral_status
      ? `<span class="badge b-running">${esc(j.referral_status)}</span>`
      : `<span class="sub">—</span>`;

    html += `<tr>
      <td>
        <a href="${esc(j.url)}" target="_blank" rel="noopener noreferrer"><strong>${esc(j.title)}</strong></a>
        <div class="sub">${esc(j.company || 'Unknown')} &bull; ${esc(j.location || '-')} ${j.num_applicants != null ? `&bull; ${esc(j.num_applicants)} applicants` : ''}</div>
      </td>
      <td>
        <div>${esc(j.strategy || '-')}</div>
        <div class="sub">${esc(shortDate(j.discovered_at))}</div>
      </td>
      <td>${jdBadge}</td>
      <td>${fitCell}</td>
      <td>${resCell}</td>
      <td>${appCell}</td>
      <td>${refCell}</td>
    </tr>`;
  }
  html += `</tbody></table>`;
  document.getElementById('jobsTableWrap').innerHTML = html;
  renderSearchCard();
}

async function init() {
  await refresh();
  // Step 1 requirement: trigger automatic background search on open if cooldown elapsed
  await api('/api/search/auto_check', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
  await loadSearchStatus();
}

init();
setInterval(() => {
  if (SEARCH_STATE?.is_running) {
    loadSearchStatus().then(() => {
      if (!SEARCH_STATE?.is_running) loadJobs();
    });
  }
}, 2500);
</script>
</body>
</html>
"""


class SimpleJobHelperHandler(BaseHTTPRequestHandler):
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

        if path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/search/status":
            self._send_json(get_search_state())
            return

        if path == "/api/jobs":
            qs = urllib.parse.parse_qs(parsed.query)
            limit = int((qs.get("limit") or ["80"])[0])
            source = (qs.get("source") or [""])[0]
            query = (qs.get("query") or [""])[0]
            only_with_jd = (qs.get("only_with_jd") or ["0"])[0] == "1"
            self._send_json(
                list_recent_jobs(
                    DB_PATH,
                    limit=limit,
                    source=source,
                    query=query,
                    only_with_jd=only_with_jd,
                )
            )
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_json_body()

        if path == "/api/search/auto_check":
            self._send_json(maybe_trigger_auto_search())
            return

        if path == "/api/search/settings":
            updated = update_search_settings(
                auto_search_enabled=body.get("auto_search_enabled"),
                auto_search_cooldown_minutes=body.get("auto_search_cooldown_minutes"),
                linkedin_hours=body.get("linkedin_hours"),
                enabled_sources=body.get("enabled_sources"),
            )
            self._send_json({"ok": True, "settings": updated})
            return

        if path == "/api/search/run":
            ok, msg = start_search_run(
                trigger="manual",
                sources=body.get("sources"),
                linkedin_hours=body.get("linkedin_hours"),
            )
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
            return

        self.send_error(HTTPStatus.NOT_FOUND)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ApplyPilot Simple 5-Step Job Helper UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8501)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    url = f"http://{args.host}:{args.port}/"
    try:
        server = ThreadingHTTPServer((args.host, args.port), SimpleJobHelperHandler)
    except OSError:
        print(f"Simple 5-Step Job Helper UI is already running at {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return 0

    print(f"Simple 5-Step Job Helper UI running at {url} (Ctrl+C to stop)")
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
