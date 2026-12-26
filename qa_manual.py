#!/usr/bin/env python3
"""Manual-QA supervisor: keep N prepared profiles open for a human.

Each slot runs this loop:
  pick a fresh unused proxy -> check it (strict India residential)
  -> create AdsPower proxy entry + profile -> open hub (no click)
  -> leave the browser open -> wait until the human closes it
  -> delete profile + proxy -> refill the slot with a new one

Profiles are detected as closed by polling AdsPower
``GET /api/v1/browser/local-active`` (one call per detection cycle).
A profile counts as closed after two consecutive absent polls, once it has
been visible at least ``--min-lifetime`` seconds. If a profile is never seen
active within ``--grace-seconds`` it is treated as an open failure.

On Ctrl-C / SIGTERM the supervisor stops watching but leaves every open
profile running. Proxies are never reused within a run; when the list runs
out the supervisor stops and leaves the remaining profiles open.

Usage
  python3 qa_manual.py --concurrency 2
  python3 qa_manual.py --concurrency 3 --detect-seconds 5 \
      --target aboveinsider
"""
from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

from ads_api import AdsApi
from paths import (PROXIES, QA_HOVER, REPORTS_DIR, RESULTS_LOG)
from proxy_check import Proxy, State, check_proxy, parse_proxies
from qa_runner import (HARD_PROFILE_CAP, PREFERRED_KERNELS, PidLock,
                       available_kernels, derive_ws_host, is_local_api,
                       make_fingerprint)
from runtime import append_jsonl, log

DEFAULT_API = os.environ.get("ADSPOWER_API_BASE",
                             "http://127.0.0.1:50325")
DEFAULT_KEY = os.environ.get("ADSPOWER_API_KEY", "")
FB_URL = "https://www.facebook.com/people/Mr-hehe/61594304791316/"
DEFAULT_URL = "https://insurance.aboveinsider.com/get-free-insurance/"
SITE_HOST = "insurance.aboveinsider.com"
RUN_ID_RE = re.compile(r"[^0-9a-z]")


@dataclass
class Slot:
    index: int
    event: threading.Event = field(default_factory=threading.Event)
    status: str = "idle"
    name: str = ""
    target: str = ""
    profile_id: str = ""
    proxy_id: str = ""
    proxy: Proxy | None = None
    expect_ip: str = ""
    opened_at: float = 0.0
    seen_active: bool = False
    misses: int = 0
    reason: str = ""


def clean_run_id(value: str) -> str:
    rid = RUN_ID_RE.sub("", str(value or "").lower())[:16]
    if len(rid) < 4:
        rid = time.strftime("%y%m%d%H%M%S")
    return rid


class ManualRunner:
    def __init__(self, args: argparse.Namespace,
                 proxies: list[Proxy]) -> None:
        self.args = args
        self.api = AdsApi(args.api, args.api_key)
        self.state = State()
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.proxy_lock = threading.Lock()
        self.counter_lock = threading.Lock()
        self.proxy_idx = 0
        self.proxies = [p for p in proxies if not self.state.blocked_reason(p)]
        self.run_id = clean_run_id(args.run_id or "")
        self.ws_host = args.ws_host or derive_ws_host(args.api)
        self.kernels: list[int] = []
        self.slots = [Slot(i) for i in range(max(1, args.concurrency))]
        self.seq = 0
        self.profile_fail_streak = 0
        self.proxy_reject_streak = 0
        self._last_warn = 0.0

    # -- helpers ---------------------------------------------------------
    def load_kernels(self) -> None:
        found = self.api.downloaded_kernels()
        if not found and is_local_api(self.api.base):
            found = available_kernels()
        preferred = [k for k in PREFERRED_KERNELS if k in found]
        self.kernels = preferred or found

    def _next_seq(self) -> int:
        with self.lock:
            self.seq += 1
            return self.seq

    def _next_proxy(self) -> Proxy | None:
        with self.proxy_lock:
            while self.proxy_idx < len(self.proxies):
                proxy = self.proxies[self.proxy_idx]
                self.proxy_idx += 1
                return proxy
        return None

    def _record(self, **fields) -> None:
        rec = {"ts": int(time.time())}
        if self.args.target:
            rec["target"] = str(self.args.target)
        rec.update(fields)
        append_jsonl(RESULTS_LOG, rec)

    def _warn(self, msg: str) -> None:
        now = time.time()
        if now - self._last_warn >= 60:
            self._last_warn = now
            log(msg)

    def _bump_profile_fail(self) -> int:
        with self.counter_lock:
            self.profile_fail_streak += 1
            n = self.profile_fail_streak
        limit = max(1, int(self.args.max_profile_failures))
        log(f"profile failure streak {n}/{limit}")
        if n >= limit:
            log("too many consecutive profile failures; stopping")
            self.stop_event.set()
        return n

    def _bump_proxy_reject(self) -> int:
        with self.counter_lock:
            self.proxy_reject_streak += 1
            n = self.proxy_reject_streak
        limit = max(1, int(self.args.max_proxy_rejects))
        log(f"proxy reject streak {n}/{limit}")
        if n >= limit:
            log("too many consecutive proxy rejections; stopping")
            self.stop_event.set()
        return n

    # -- detection -------------------------------------------------------
    def _active_ids(self) -> set[str] | None:
        res = self.api.call("/api/v1/browser/local-active", timeout=15)
        if res.get("code") != 0:
            self._warn(f"local-active unavailable: {res.get('msg')}")
            return None
        data = res.get("data") or {}
        out: set[str] = set()
        for item in data.get("list") or []:
            pid = str(item.get("user_id") or item.get("profile_id") or "")
            if pid:
                out.add(pid)
        return out

    def _tick(self, ids: set[str], now: float) -> None:
        with self.lock:
            targets = [s for s in self.slots
                       if s.status == "awaiting" and s.profile_id]
        for slot in targets:
            with self.lock:
                if slot.status != "awaiting":
                    continue
                if slot.profile_id in ids:
                    slot.seen_active = True
                    slot.misses = 0
                    continue
                slot.misses += 1
                age = now - (slot.opened_at or now)
                if (not slot.seen_active
                        and age >= int(self.args.grace_seconds)):
                    slot.status = "closing"
                    slot.reason = "open_failed"
                    slot.event.set()
                    log(f"{slot.name}: never seen active within "
                        f"{self.args.grace_seconds}s; recycling")
                elif (slot.seen_active and slot.misses >= 2
                      and age >= int(self.args.min_lifetime)):
                    slot.status = "closing"
                    slot.reason = "closed"
                    slot.event.set()
                    log(f"{slot.name}: closed by user; recycling")

    def _profile_active(self, pid: str) -> bool | None:
        res = self.api.call(
            f"/api/v1/browser/active?user_id={pid}", timeout=10)
        if res.get("code") != 0:
            return None
        status = str((res.get("data") or {}).get("status") or "")
        return status.lower() == "active"

    def _monitor(self) -> None:
        interval = max(2, int(self.args.detect_seconds))
        while not self.stop_event.is_set():
            try:
                ids = self._active_ids()
                if ids is not None:
                    now = time.time()
                    with self.lock:
                        unsure = [
                            s for s in self.slots
                            if (s.status == "awaiting" and s.profile_id
                                and not s.seen_active
                                and s.profile_id not in ids
                                and now - (s.opened_at or now)
                                >= int(self.args.grace_seconds))]
                    for slot in unsure:
                        if self._profile_active(slot.profile_id):
                            ids.add(slot.profile_id)
                    self._tick(ids, now)
            except Exception as exc:  # noqa: BLE001
                self._warn(f"monitor error: {type(exc).__name__}: {exc}")
            self.stop_event.wait(interval)

    # -- profile lifecycle ----------------------------------------------
    def _run_prepare(self, pid: str, expect_ip: str,
                     name: str) -> tuple[int, str]:
        report_path = os.path.join(str(REPORTS_DIR), f"{name}.json")
        log_path = os.path.join(str(REPORTS_DIR), f"{name}.log")
        cmd = [
            sys.executable, str(QA_HOVER), "--profile-id", pid,
            "--api", self.args.api, "--api-key", self.args.api_key,
            "--expect-ip", expect_ip, "--prepare-only", "--no-close",
            "--entry", self.args.entry, "--json-out", report_path,
            "--max-seconds", str(int(self.args.max_seconds)),
        ]
        if self.ws_host:
            cmd += ["--ws-host", self.ws_host]
        for flag, value in (("--url", self.args.url),
                            ("--fb-url", self.args.fb_url),
                            ("--hub-url", self.args.hub_url),
                            ("--site-host", self.args.site_host),
                            ("--link-text", self.args.link_text)):
            if value:
                cmd += [flag, str(value)]
        timeout = max(120, int(self.args.prepare_timeout),
                      int(self.args.max_seconds) + 120)
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout,
                stdin=subprocess.DEVNULL)
            out, err, rc = proc.stdout or "", proc.stderr or "", proc.returncode
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout or ""
            err = (exc.stderr or "") + "\n[manual] prepare timed out"
            rc = -9
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        try:
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write(out)
                fh.write("\n--- stderr ---\n")
                fh.write(err)
        except OSError:
            pass
        return rc, err

    def _cleanup(self, slot: Slot, status: str, reason: str,
                 record: bool = True) -> None:
        with self.lock:
            pid = slot.profile_id
            proxy_id = slot.proxy_id
            name = slot.name
            slot.status = "closing"
        if pid:
            try:
                self.api.stop_profile(pid)
            except Exception:  # noqa: BLE001
                pass
            ok, msg = self.api.delete_profile_confirmed(pid)
            if not ok:
                log(f"!! {name}: profile delete FAILED {pid}: {msg}; "
                    "stopping")
                self.stop_event.set()
                return
            if proxy_id:
                xok, xmsg = self.api.delete_proxy_confirmed(proxy_id)
                if not xok:
                    log(f"{name}: proxy delete failed {proxy_id}: {xmsg}")
        elif proxy_id:
            self.api.delete_proxy_confirmed(proxy_id)
        if record:
            self._record(status=status, name=name, profile_id=pid,
                         proxy_id=proxy_id, reason=reason)
        with self.lock:
            slot.status = "idle"
            slot.name = ""
            slot.target = ""
            slot.profile_id = ""
            slot.proxy_id = ""
            slot.proxy = None
            slot.expect_ip = ""
            slot.opened_at = 0.0
            slot.seen_active = False
            slot.misses = 0
            slot.reason = ""
            slot.event.clear()

    def _provision(self, slot: Slot) -> bool:
        proxy = self._next_proxy()
        if proxy is None:
            log("no unused proxies left; stopping")
            self.stop_event.set()
            return False
        ok, reason, geo = check_proxy(
            proxy, self.state, timeout=int(self.args.proxy_timeout))
        if not ok:
            self._bump_proxy_reject()
            log(f"proxy rejected -> {reason}")
            self._record(status="manual_proxy_reject", user=proxy.user,
                         host=proxy.host, port=proxy.port, reason=reason)
            return False
        with self.counter_lock:
            self.proxy_reject_streak = 0
        expect_ip = str(geo.get("query") or "")
        seq = self._next_seq()
        name = f"qa-{self.run_id}-{seq:03d}"
        proxy_id, res = self.api.create_proxy(proxy, name)
        if not proxy_id:
            self._bump_profile_fail()
            msg = str(res.get("msg") or res)[:200]
            log(f"proxy entry create failed -> {msg}")
            self._record(status="manual_create_fail", name=name,
                         user=proxy.user, reason=msg)
            return False
        fp = make_fingerprint(seq, self.kernels[seq % len(self.kernels)])
        pid, res = self.api.create_profile(name, proxy_id, fp)
        if not pid:
            msg = str(res.get("msg") or res)[:200]
            if "limit of 12" in msg:
                log("profile cap reached; stopping (run cleanup)")
                self.stop_event.set()
            else:
                self._bump_profile_fail()
            try:
                self.api.delete_proxy_confirmed(proxy_id)
            except Exception:  # noqa: BLE001
                pass
            self._record(status="manual_create_fail", name=name,
                         reason=msg)
            return False
        with self.lock:
            slot.name = name
            slot.target = str(self.args.target or "")
            slot.profile_id = pid
            slot.proxy_id = proxy_id
            slot.proxy = proxy
            slot.expect_ip = expect_ip
            slot.status = "provisioning"
            slot.seen_active = False
            slot.misses = 0
            slot.reason = ""
            slot.event.clear()
        log(f"{name}: profile {pid} created (ip={expect_ip}); "
            "opening Facebook")
        rc, err = self._run_prepare(pid, expect_ip, name)
        if rc != 0:
            if rc == 3:
                reason = f"ip mismatch expected={expect_ip}"
                self.state.block(ip=expect_ip, user=proxy.user,
                                 reason="browser-ip-mismatch")
            elif rc == 4:
                reason = "browser ip unreadable"
            elif rc == 5:
                reason = f"CDP unreachable at {self.ws_host or '127.0.0.1'}"
                log(f"!! {reason}")
                self.stop_event.set()
            else:
                tail = (err or "").strip().splitlines()
                reason = tail[-1][:200] if tail else f"rc={rc}"
            self._bump_profile_fail()
            self._record(status="manual_open_fail", name=name,
                         profile_id=pid, proxy_id=proxy_id,
                         expect_ip=expect_ip, rc=rc, reason=reason)
            self._cleanup(slot, "manual_open_fail", reason, record=False)
            return False
        with self.counter_lock:
            self.profile_fail_streak = 0
        with self.lock:
            slot.status = "awaiting"
            slot.opened_at = time.time()
            slot.seen_active = False
            slot.misses = 0
            slot.reason = ""
            slot.event.clear()
        self._record(status="manual_opened", name=name, profile_id=pid,
                     proxy_id=proxy_id, user=proxy.user, host=proxy.host,
                     port=proxy.port, expect_ip=expect_ip)
        log(f"{name}: ready - Facebook open, waiting for manual QA")
        return True

    def _worker(self, slot: Slot) -> None:
        try:
            self._worker_loop(slot)
        except Exception as exc:  # noqa: BLE001
            log(f"slot {slot.index + 1} crashed: "
                f"{type(exc).__name__}: {exc}")
            self.stop_event.set()

    def _worker_loop(self, slot: Slot) -> None:
        while not self.stop_event.is_set():
            if not self._provision(slot):
                if self.stop_event.is_set():
                    break
                self.stop_event.wait(1.0)
                continue
            while not self.stop_event.is_set():
                if slot.event.wait(timeout=2.0):
                    break
            if self.stop_event.is_set():
                return
            reason = slot.reason or "closed"
            if reason == "closed":
                log(f"{slot.name}: closed; removing profile")
                self._cleanup(slot, "manual_closed", reason)
            else:
                log(f"{slot.name}: {reason}; removing profile")
                self._cleanup(slot, "manual_open_fail", reason)

    # -- orchestration ---------------------------------------------------
    def _open_slots(self) -> list[Slot]:
        with self.lock:
            return [s for s in self.slots
                    if s.profile_id and s.status in ("awaiting",
                                                     "provisioning")]

    def run(self) -> None:
        self.load_kernels()
        if not self.kernels:
            log("no downloaded Chrome kernels; cannot create profiles")
            return
        existing = len(self.api.list_profiles())
        room = HARD_PROFILE_CAP - existing
        if room <= 0:
            log(f"profile cap reached ({existing}/{HARD_PROFILE_CAP}); "
                "run cleanup first")
            return
        count = max(1, min(int(self.args.concurrency), room))
        if count != int(self.args.concurrency):
            log(f"concurrency clamped to {count} (room={room})")
        self.slots = [Slot(i) for i in range(count)]
        if not self.proxies:
            log("no usable proxies after block filter")
            return
        log(f"manual mode: target={self.args.target or '-'}, "
            f"{count} slot(s), {len(self.proxies)} proxies, "
            f"detect={self.args.detect_seconds}s, "
            f"min_life={self.args.min_lifetime}s, "
            f"grace={self.args.grace_seconds}s")
        monitor = threading.Thread(target=self._monitor,
                                   name="manual-monitor", daemon=True)
        monitor.start()
        workers = []
        for slot in self.slots:
            thread = threading.Thread(target=self._worker, args=(slot,),
                                      name=f"slot-{slot.index + 1}",
                                      daemon=True)
            thread.start()
            workers.append(thread)
        try:
            while not self.stop_event.is_set():
                if not any(t.is_alive() for t in workers):
                    log("all slots finished")
                    break
                self.stop_event.wait(1.0)
        except KeyboardInterrupt:
            log("Ctrl-C: leaving open profiles running; stopping")
            self.stop_event.set()
        finally:
            self.stop_event.set()
            self._report_open()

    def _report_open(self) -> None:
        open_slots = self._open_slots()
        if not open_slots:
            log("no profiles left open")
            return
        for slot in open_slots:
            log(f"left open: {slot.profile_id} {slot.name} "
                f"(ip={slot.expect_ip})")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Keep N prepared profiles open for manual QA")
    ap.add_argument("--proxies", default=str(PROXIES))
    ap.add_argument("--api", default=DEFAULT_API)
    ap.add_argument("--api-key", default=DEFAULT_KEY)
    ap.add_argument("--ws-host", default=None)
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--detect-seconds", type=int, default=5)
    ap.add_argument("--min-lifetime", type=int, default=15)
    ap.add_argument("--grace-seconds", type=int, default=30)
    ap.add_argument("--proxy-timeout", type=int, default=25)
    ap.add_argument("--prepare-timeout", type=int, default=300)
    ap.add_argument("--max-profile-failures", type=int, default=10)
    ap.add_argument("--max-proxy-rejects", type=int, default=50)
    ap.add_argument("--entry", choices=("hub", "facebook", "direct"),
                    default="hub")
    ap.add_argument("--target", default=None)
    ap.add_argument("--max-seconds", type=int, default=300)
    ap.add_argument("--hub-url", default=None)
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--fb-url", default=FB_URL)
    ap.add_argument("--site-host", default=SITE_HOST)
    ap.add_argument("--link-text", default=None)
    ap.add_argument("--run-id", default=None)
    return ap


def install_signals(runner: ManualRunner) -> None:
    def handler(_signum, _frame) -> None:
        log("signal received: stopping (open profiles stay open)")
        runner.stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def main() -> None:
    args = build_parser().parse_args()
    proxies = parse_proxies(args.proxies)
    if not proxies:
        raise SystemExit(f"no proxies parsed from {args.proxies}")
    runner = ManualRunner(args, proxies)
    if not runner.api.health():
        raise SystemExit(f"AdsPower API not reachable at {args.api}")
    lock = PidLock()
    if not lock.acquire():
        raise SystemExit(1)
    install_signals(runner)
    try:
        runner.run()
    finally:
        lock.release()


if __name__ == "__main__":
    main()
