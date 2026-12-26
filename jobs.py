from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections import deque
from typing import Any, Optional

from paths import JOB, JOB_HISTORY, JOB_LOG, ROOT
from runtime import append_jsonl, atomic_write, kill_tree, pid_alive, read_json

BUSY_STATES = ("running", "stopping", "orphaned")


def _redact(argv: list[str]) -> list[str]:
    out: list[str] = []
    hide = False
    for item in argv:
        if hide:
            out.append("***")
            hide = False
        elif item == "--api-key":
            out.append(item)
            hide = True
        else:
            out.append(item)
    return out


class JobManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self.proc: Optional[subprocess.Popen] = None
        self.status = "idle"
        self.mode: Optional[str] = None
        self.pid: Optional[int] = None
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.exit_code: Optional[int] = None
        self._error: Optional[str] = None
        self._last: Optional[dict] = None
        self._logs: deque[dict] = deque(maxlen=5000)
        self._seq = 0
        self._reader: Optional[threading.Thread] = None

    def is_busy(self) -> bool:
        with self._lock:
            return self.status in BUSY_STATES

    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def logs_since(self, since: int) -> list[dict]:
        with self._lock:
            return [item for item in self._logs if item["seq"] > since]

    def snapshot(self) -> dict:
        with self._lock:
            now = time.time()
            start = self.started_at
            return {
                "status": self.status,
                "mode": self.mode,
                "pid": self.pid,
                "started_at": start,
                "finished_at": self.finished_at,
                "exit_code": self.exit_code,
                "elapsed": ((self.finished_at or now) - start) if start else 0,
                "log_lines": len(self._logs),
                "last": self._last,
                "error": self._error,
            }

    def _append(self, line: str) -> None:
        line = str(line).rstrip("\r\n")
        with self._lock:
            self._seq += 1
            item = {"seq": self._seq, "ts": time.time(), "line": line}
            self._logs.append(item)
        with self._io_lock:
            try:
                with open(JOB_LOG, "a", encoding="utf-8",
                          errors="replace") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

    def start(self, mode: str, argv: list[str]) -> dict:
        with self._lock:
            if self.status in BUSY_STATES:
                raise RuntimeError(f"a job is already {self.status}")
            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs["start_new_session"] = True
            with self._io_lock:
                try:
                    JOB_LOG.write_text("", encoding="utf-8")
                except OSError:
                    pass
            try:
                proc = subprocess.Popen(
                    argv, cwd=str(ROOT), stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    text=True, encoding="utf-8", errors="replace",
                    bufsize=1, env=env, **kwargs)
            except OSError as exc:
                self.status = "idle"
                self._error = str(exc)
                raise
            self.proc = proc
            self.status = "running"
            self.mode = mode
            self.pid = proc.pid
            self.started_at = time.time()
            self.finished_at = None
            self.exit_code = None
            self._error = None
            self._last = None
            self._logs.clear()
            self._append(f"=== starting {mode} (pid {proc.pid}) ===")
            self._append("$ " + " ".join(_redact(argv)))
            self._save_job()
            self._reader = threading.Thread(
                target=self._read, args=(proc,), name="job-reader",
                daemon=True)
            self._reader.start()
            return self.snapshot()

    def _read(self, proc: subprocess.Popen) -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    self._append(line)
        except Exception as exc:
            self._append(f"=== log reader error: "
                         f"{type(exc).__name__}: {exc} ===")
        finally:
            try:
                rc = proc.wait()
            except Exception:
                rc = proc.returncode
            with self._lock:
                self.exit_code = rc
                self.finished_at = time.time()
                self.status = "idle" if rc == 0 else "failed"
                self.proc = None
                self._last = {
                    "mode": self.mode,
                    "pid": self.pid,
                    "exit_code": rc,
                    "started_at": self.started_at,
                    "finished_at": self.finished_at,
                    "duration": ((self.finished_at - self.started_at)
                                 if self.started_at else 0),
                }
                self._append(f"=== finished rc={rc} ===")
                self._save_job()
                self._history()

    def stop(self) -> dict:
        with self._lock:
            if self.status == "orphaned":
                pid = self.pid
                proc = None
                self.status = "stopping"
            elif (self.status in ("running", "stopping")
                  and self.proc is not None):
                pid = self.proc.pid
                proc = self.proc
                self.status = "stopping"
            else:
                return self.snapshot()
            self._save_job()
        self._append(f"=== stopping pid {pid} ===")
        kill_tree(int(pid or 0))
        if proc is not None:
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                if os.name != "nt":
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except Exception:
                        pass
                try:
                    proc.kill()
                except Exception:
                    pass
        with self._lock:
            if self.status == "stopping" and self.proc is None:
                self.status = "idle"
                self.finished_at = time.time()
                self._last = {
                    "mode": self.mode,
                    "pid": pid,
                    "exit_code": None,
                    "started_at": self.started_at,
                    "finished_at": self.finished_at,
                    "duration": ((self.finished_at - self.started_at)
                                 if self.started_at else 0),
                }
                self.pid = None
                self._save_job()
        return self.snapshot()

    def reap_orphan(self) -> None:
        data = read_json(JOB)
        pid = int(data.get("pid") or 0)
        state = str(data.get("state") or "")
        if state in ("running", "stopping") and pid and pid_alive(pid):
            with self._lock:
                self.status = "orphaned"
                self.pid = pid
                self.mode = data.get("mode")
                self.started_at = data.get("started_at")
                self._last = data
                self._append(f"=== orphaned job detected (pid {pid}); "
                             "stop it before starting a new one ===")
        elif state in ("running", "stopping"):
            data["state"] = "interrupted"
            atomic_write(JOB, data)

    def _save_job(self) -> None:
        atomic_write(JOB, {
            "state": self.status,
            "mode": self.mode,
            "pid": self.pid,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "error": self._error,
        })

    def _history(self) -> None:
        rec = {
            "ts": time.time(),
            "mode": self.mode,
            "pid": self.pid,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }
        append_jsonl(JOB_HISTORY, rec)


manager = JobManager()
