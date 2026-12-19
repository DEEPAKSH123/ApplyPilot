"""Fault-tolerant two-phase pipeline orchestrator for the multi-agent job pipeline.

Mirrors `D:\\Youtube agents\\pipeline_orchestrator.py`:
- Stale-aware PID lockfile (`pipeline.lock`) preventing overlapping runs
- Step-level retries with exponential backoff
- Rotating structured logs (`logs/<phase>_pipeline.log`)
- Machine-readable run summary (`logs/last_run_status.json`) + DB run history
- Optional Telegram notification via existing env vars (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import requests

from applypilot.config import DB_PATH, load_env
from applypilot.multi_agent.contracts import (
    LAST_RUN_STATUS_FILE,
    MULTI_AGENT_LOGS_DIR,
    PIPELINE_LOCK_FILE,
    atomic_write_json,
    ensure_multi_agent_dirs,
)
from applypilot.multi_agent.lifecycle_db import (
    get_lifecycle_connection,
    record_pipeline_run,
    utc_now_iso,
)

CODE_ROOT = Path(__file__).resolve().parents[2]


def _setup_logger(phase: str) -> logging.Logger:
    ensure_multi_agent_dirs()
    log = logging.getLogger(f"applypilot.multi_agent.orchestrator.{phase}")
    log.setLevel(logging.INFO)
    if not log.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        fh = RotatingFileHandler(
            MULTI_AGENT_LOGS_DIR / f"{phase}_pipeline.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(fh)
        log.addHandler(sh)
    return log


def send_telegram_alert(message: str, logger: logging.Logger | None = None) -> None:
    """Send optional Telegram alert if bot token and chat ID are configured."""
    load_env()
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=10,
        )
    except Exception as exc:
        if logger:
            logger.warning("Failed to send Telegram alert: %s", exc)


def is_pid_running(pid: int) -> bool:
    """Return True if a process with `pid` appears alive on this host."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class PipelineLock:
    """Stale-aware PID lockfile preventing concurrent pipeline runs."""

    def __init__(self, path: Path = PIPELINE_LOCK_FILE, stale_seconds: int = 2 * 3600):
        self.path = path
        self.stale_seconds = stale_seconds

    def __enter__(self) -> "PipelineLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            age = time.time() - self.path.stat().st_mtime
            holder = self.path.read_text(encoding="utf-8", errors="ignore").strip()
            pid = 0
            if "pid=" in holder:
                try:
                    pid = int(holder.split("pid=", 1)[1].split()[0])
                except ValueError:
                    pid = 0
            if age < self.stale_seconds and (pid == 0 or is_pid_running(pid)):
                raise RuntimeError(
                    f"Another pipeline run holds {self.path} ({holder}, age={int(age)}s)."
                )
            self.path.unlink(missing_ok=True)
        self.path.write_text(
            f"pid={os.getpid()} started={datetime.now(timezone.utc).isoformat(timespec='seconds')}",
            encoding="utf-8",
        )
        return self

    def __exit__(self, *_: Any) -> None:
        self.path.unlink(missing_ok=True)


def run_step(
    name: str,
    cmd: list[str],
    logger: logging.Logger,
    *,
    retries: int = 2,
    base_delay: float = 4.0,
) -> dict[str, Any]:
    """Execute a decoupled agent step subprocess with retries & exponential backoff."""
    started = time.monotonic()
    last_rc = 1
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(CODE_ROOT) + (os.pathsep + existing_pp if existing_pp else "")
    env["PYTHONUTF8"] = "1"

    for attempt in range(1, retries + 1):
        logger.info("STEP START [%s] (attempt %d/%d): %s", name, attempt, retries, " ".join(cmd))
        proc = subprocess.run(
            cmd,
            cwd=str(CODE_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )
        last_rc = proc.returncode
        if proc.stdout:
            for line in proc.stdout.splitlines():
                logger.info("[%s] %s", name, line)
        if last_rc == 0:
            elapsed = round(time.monotonic() - started, 2)
            logger.info("STEP OK [%s] in %.2fs", name, elapsed)
            return {"step": name, "status": "ok", "attempts": attempt, "duration_sec": elapsed}
        if attempt < retries:
            delay = min(base_delay * (2 ** (attempt - 1)), 30.0)
            logger.warning(
                "STEP FAIL [%s] rc=%d on attempt %d/%d; retrying in %.1fs...",
                name, last_rc, attempt, retries, delay,
            )
            time.sleep(delay)

    elapsed = round(time.monotonic() - started, 2)
    logger.error("STEP FAILED [%s] rc=%d after %d attempt(s) (%.2fs)", name, last_rc, retries, elapsed)
    return {"step": name, "status": "failed", "returncode": last_rc, "attempts": retries, "duration_sec": elapsed}


def build_steps(
    phase: str,
    *,
    limit: int = 5,
    scout_limit: int = 15,
    live_discover: bool = False,
    tailor_pdf: bool = False,
    no_llm: bool = False,
    require_approval: bool = True,
) -> list[tuple[str, list[str]]]:
    py = sys.executable
    if phase == "prepare":
        analytics_cmd = [py, "-m", "applypilot.multi_agent.agent_analytics"]
        scout_cmd = [py, "-m", "applypilot.multi_agent.agent_scout", "--limit", str(max(scout_limit, limit * 2))]
        crafter_cmd = [py, "-m", "applypilot.multi_agent.agent_crafter", "--limit", str(limit)]
        outreach_cmd = [py, "-m", "applypilot.multi_agent.agent_outreach_optimizer"]
        if live_discover:
            scout_cmd.append("--discover")
        if tailor_pdf:
            crafter_cmd.append("--tailor-pdf")
        if no_llm:
            analytics_cmd.append("--no-llm")
            crafter_cmd.append("--no-llm")
            outreach_cmd.append("--no-llm")
        return [
            ("analytics", analytics_cmd),
            ("scout", scout_cmd),
            ("craft_and_critique", crafter_cmd),
            ("outreach_optimize", outreach_cmd),
        ]
    if phase == "apply":
        applier_cmd = [py, "-m", "applypilot.multi_agent.agent_applier", "--limit", str(limit)]
        if require_approval:
            applier_cmd.append("--require-approval")
        return [("prefill_apply", applier_cmd)]
    raise ValueError(f"Unknown phase: {phase}")


def write_status_summary(phase: str, ok: bool, step_results: list[dict[str, Any]]) -> dict[str, Any]:
    ensure_multi_agent_dirs()
    summary = {
        "phase": phase,
        "status": "ok" if ok else "failed",
        "finished_at": utc_now_iso(),
        "steps": step_results,
    }
    atomic_write_json(LAST_RUN_STATUS_FILE, summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ApplyPilot Multi-Agent Orchestrator")
    parser.add_argument("phase", choices=("prepare", "apply"))
    parser.add_argument("--limit", type=int, default=5, help="Packs to craft or jobs to prefill")
    parser.add_argument("--scout-limit", type=int, default=15)
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--discover", action="store_true", help="Run live incognito discovery during scout")
    parser.add_argument("--tailor-pdf", action="store_true", help="Run JIT PDF resume tailoring for new packs")
    parser.add_argument("--no-llm", action="store_true", help="Use deterministic fallbacks instead of Gemini")
    parser.add_argument("--notify", action="store_true", help="Send Telegram summary when done")
    args = parser.parse_args(argv)

    logger = _setup_logger(args.phase)
    steps = build_steps(
        args.phase,
        limit=args.limit,
        scout_limit=args.scout_limit,
        live_discover=args.discover,
        tailor_pdf=args.tailor_pdf,
        no_llm=args.no_llm,
        require_approval=True,
    )
    results: list[dict[str, Any]] = []
    started_at = utc_now_iso()

    try:
        with PipelineLock():
            logger.info("=== Pipeline phase '%s' starting (%d steps) ===", args.phase, len(steps))
            for name, cmd in steps:
                res = run_step(name, cmd, logger, retries=max(1, args.retries))
                results.append(res)
                if res["status"] != "ok":
                    write_status_summary(args.phase, False, results)
                    conn = get_lifecycle_connection(DB_PATH)
                    try:
                        record_pipeline_run(
                            conn, args.phase, "failed", started_at, utc_now_iso(), results,
                            error_message=f"Failed at step '{name}' (rc={res.get('returncode')})",
                        )
                    finally:
                        conn.close()
                    if args.notify:
                        send_telegram_alert(
                            f"[ApplyPilot Multi-Agent] {args.phase.upper()} FAILED at step `{name}`.",
                            logger,
                        )
                    return 1

            write_status_summary(args.phase, True, results)
            conn = get_lifecycle_connection(DB_PATH)
            try:
                record_pipeline_run(conn, args.phase, "ok", started_at, utc_now_iso(), results)
            finally:
                conn.close()
            logger.info("=== Pipeline phase '%s' completed successfully ===", args.phase)
            if args.notify:
                send_telegram_alert(
                    f"[ApplyPilot Multi-Agent] {args.phase.upper()} OK ({len(results)} step(s)). Review UI: http://127.0.0.1:8501",
                    logger,
                )
            return 0
    except RuntimeError as exc:
        logger.error("Orchestrator aborted: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
