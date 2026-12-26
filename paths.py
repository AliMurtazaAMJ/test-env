from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
WEB = ROOT / "web"
WEB_INDEX = WEB / "index.html"
PROXIES = ROOT / "proxies.txt"
QA_RUNNER = ROOT / "qa_runner.py"
QA_HOVER = ROOT / "qa_hover.py"
QA_MANUAL = ROOT / "qa_manual.py"

CONFIG = STATE / "web_config.json"
JOB = STATE / "web_job.json"
JOB_LOG = STATE / "web_job.log"
JOB_HISTORY = STATE / "web_jobs.jsonl"
RESULTS_LOG = STATE / "qa_results.jsonl"
REPORTS_DIR = STATE / "qa_reports"
RUNNER_LOCK = STATE / "runner.lock"
PROXY_STATE = STATE / "proxy_state.json"
PROXY_CHECKS = STATE / "proxy_checks.jsonl"
THROTTLE = STATE / "api_throttle"
THROTTLE_LOCK = STATE / "api_throttle.lock"


def ensure_state() -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
