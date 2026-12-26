#!/usr/bin/env python3
"""Continuous AdsPower QA orchestrator for the US residential proxy list.

For each proxy line (checked on demand, one at a time):
  1. curl through the proxy -> ip-api.com, enforce strict US residential
     (countryCode == US, proxy/hosting/mobile false, ASN denylist, no
     duplicate exit IPs)
  2. create an AdsPower proxy entry + browser profile (en-US, timezone by IP)
  3. run qa_hover.py, which starts the profile, verifies the browser exit IP
     against the proxy-check IP, then follows the configured Facebook link and
     runs the selected hover units (see --target)
  4. stop + delete the profile and proxy (keep on failure only with
     --keep-on-failure), then move on

Safety
  * single-instance PID lock
  * hard concurrent profile cap 12 (account room is respected)
  * stop after 10 consecutive profile failures
  * stop after 50 consecutive proxy rejections
  * Ctrl-C drains in-flight work and closes active profiles

Maintenance
  python3 qa_runner.py --cleanup   # remove leftover qa-* profiles/proxies

Usage
  python3 qa_runner.py --dry-run
  python3 qa_runner.py --count 1 --concurrency 1
  python3 qa_runner.py --count 3 --concurrency 3
  python3 qa_runner.py                 # continuous until Ctrl-C
"""
from __future__ import annotations

import argparse
import os
import random
import re
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from urllib.parse import urlparse

from ads_api import AdsApi
from fingerprint import DEVICE_CLASSES, fingerprint
from paths import PROXIES, QA_HOVER, REPORTS_DIR, RESULTS_LOG, RUNNER_LOCK
from proxy_check import (Proxy, State, check_proxy, curl_check,
                         parse_proxies, validate_geo)
from runtime import append_jsonl, log, pid_alive, read_json

DEFAULT_API = os.environ.get("ADSPOWER_API_BASE",
                             "http://127.0.0.1:50325")
DEFAULT_KEY = os.environ.get("ADSPOWER_API_KEY", "")

HARD_PROFILE_CAP = 12
CORE_KEYS = ("display-top", "display-mid", "display-bottom", "anchor",
             "auto-hover", "download")
HOVER_TO_REPORT = {
    "display-top": ("display-top",),
    "display-mid": ("display-mid",),
    "display-bottom": ("display-bottom",),
    "anchor": ("anchor",),
    "auto": ("auto-hover", "auto-close"),
    "download": ("download",),
}
DEFAULT_HOVER_KEYS = "display-top,display-mid,display-bottom,anchor,auto,download"


def hover_tokens(raw: str | None) -> set[str]:
    raw = (raw or DEFAULT_HOVER_KEYS).strip()
    return {k.strip() for k in raw.split(",") if k.strip()}


def required_keys(raw: str | None) -> tuple[str, ...]:
    tokens = hover_tokens(raw)
    keys = {reports[0] for token, reports in HOVER_TO_REPORT.items()
            if token in tokens}
    return tuple(k for k in CORE_KEYS if k in keys)


def _load_target(name: str) -> dict:
    try:
        from config import DEFAULT_TARGETS, load_config
        cfg = load_config()
        targets = (cfg.get("qa") or {}).get("targets") or DEFAULT_TARGETS
    except Exception:  # noqa: BLE001
        from config import DEFAULT_TARGETS
        targets = DEFAULT_TARGETS
    tgt = targets.get(name) or DEFAULT_TARGETS.get(name)
    if not tgt:
        raise SystemExit(f"unknown --target {name!r}")
    return dict(tgt)


def apply_target_defaults(args) -> None:
    if args.target:
        tgt = _load_target(args.target)
        for attr, key in (("url", "url"), ("fb_url", "fb_url"),
                          ("site_host", "site_host"),
                          ("link_text", "link_text"),
                          ("hover_keys", "hover_keys")):
            if getattr(args, attr, None) in (None, ""):
                setattr(args, attr, tgt.get(key))
        if args.slow_scroll is None:
            args.slow_scroll = bool(tgt.get("slow_scroll"))
        if args.min_seconds is None:
            args.min_seconds = int(tgt.get("min_seconds") or 0)
        if args.max_seconds is None:
            args.max_seconds = int(tgt.get("max_seconds") or 300)
    if not args.hover_keys:
        args.hover_keys = DEFAULT_HOVER_KEYS
    if args.slow_scroll is None:
        args.slow_scroll = False
    if args.min_seconds is None:
        args.min_seconds = 0
    if args.max_seconds is None:
        args.max_seconds = 300
PREFERRED_KERNELS = (157, 156, 155, 154)
QA_NAME_RE = re.compile(r"^qa-(?:in-\d+|hover-win|[0-9a-z]{4,16}-\d{1,4})$")
PROXY_REMARK_PREFIXES = ("qa-runner", "qa-probe")


def fatal_reason(out: str, err: str, rc: int) -> str:
    """Pick the most useful line from qa_hover output for the results log."""
    for text in (out, err):
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        for line in reversed(lines):
            if line.startswith(("[fatal]", "[json-out]")):
                return line[-300:]
        if lines:
            return lines[-1][-300:]
    return f"rc={rc}"


class PidLock:
    def __init__(self, path: str = str(RUNNER_LOCK)):
        self.path = path
        self.acquired = False

    def acquire(self) -> bool:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                pid = int((fh.read() or "0").strip())
            if pid and pid != os.getpid() and pid_alive(pid):
                log(f"another runner is active (pid {pid}); aborting")
                return False
        except Exception:  # noqa: BLE001
            pass
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        self.acquired = True
        return True

    def release(self) -> None:
        if not self.acquired:
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                pid = int((fh.read() or "0").strip())
            if pid == os.getpid():
                os.remove(self.path)
        except Exception:  # noqa: BLE001
            pass


LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "0.0.0.0", "::1", "")


def derive_ws_host(api_base: str) -> str | None:
    host = urlparse(api_base).hostname or ""
    return None if host in LOOPBACK_HOSTS else host


def is_local_api(api_base: str) -> bool:
    return derive_ws_host(api_base) is None


def available_kernels() -> list[int]:
    found: set[int] = set()
    for base in ("~/.config/adspower_global/cwd_global",
                 "~/.cache/adspower_global/cwd_global",
                 "~/.config/adspower/cwd_global"):
        p = os.path.expanduser(base)
        if not os.path.isdir(p):
            continue
        for n in os.listdir(p):
            if n.startswith("chrome_") and n[7:].isdigit():
                found.add(int(n[7:]))
    return sorted(found)


def make_fingerprint(seq: int, kernel: int) -> dict:
    os_name, screen, cores, ram, vendor, renderer = (
        DEVICE_CLASSES[seq % len(DEVICE_CLASSES)])
    fp = fingerprint(os_name, kernel, screen, vendor, renderer, cores, ram,
                     "America/New_York")
    fp["automatic_timezone"] = "1"
    fp.pop("timezone", None)
    fp["language_switch"] = "0"
    fp["language"] = ["en-US", "en"]
    fp["page_language_switch"] = "1"
    fp["page_language"] = "en-US"
    return fp


class Runner:
    def __init__(self, args):
        self.args = args
        self.api = AdsApi(args.api, args.api_key)
        self.state = State()
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.active: dict[str, dict] = {}
        # Names whose create_profile call is in flight (created but not yet
        # registered); the cap cleanup must never delete these.
        self.creating: set[str] = set()
        self.profile_fail_streak = 0
        self.proxy_reject_streak = 0
        self.cleanup_fail_streak = 0
        self.leak_streak = 0
        self.seq = 0
        self.run_id = args.run_id or time.strftime("%y%m%d%H%M")
        self.ws_host = args.ws_host or derive_ws_host(args.api)
        self.kernels: list[int] = []
        os.makedirs(REPORTS_DIR, exist_ok=True)

    def load_kernels(self) -> None:
        found = self.api.downloaded_kernels()
        if not found and is_local_api(self.api.base):
            found = available_kernels()
        preferred = [k for k in PREFERRED_KERNELS if k in found]
        self.kernels = preferred or found

    def download_missing_kernels(self, versions: list[int],
                                 timeout: int) -> None:
        have = set(self.api.downloaded_kernels())
        log(f"downloaded Chrome kernels: {sorted(have) or 'none'}")
        for version in versions:
            if version in have:
                log(f"kernel {version} already downloaded")
                continue
            log(f"requesting download of Chrome {version} ...")
            r = self.api.download_kernel(version)
            if r.get("code") != 0:
                log(f"!! download request for {version} failed: {r}")
                continue
            deadline = time.time() + timeout
            ok = False
            while time.time() < deadline:
                time.sleep(10)
                if version in set(self.api.downloaded_kernels()):
                    ok = True
                    break
                log(f"  waiting for Chrome {version} ...")
            if ok:
                log(f"kernel {version} downloaded")
                have.add(version)
            else:
                log(f"!! kernel {version} not downloaded before timeout")

    # ---------------------------------------------------------- counters
    def _bump_profile_fail(self) -> int:
        hit = False
        with self.lock:
            if self.stop_event.is_set():
                return self.profile_fail_streak
            self.profile_fail_streak += 1
            n = self.profile_fail_streak
            if n >= self.args.max_profile_failures:
                self.stop_event.set()
                hit = True
        if hit:
            log(f"!! {n} consecutive profile failures -> stopping")
        return n

    def _reset_profile_fail(self) -> None:
        with self.lock:
            self.profile_fail_streak = 0

    def _bump_proxy_reject(self) -> int:
        hit = False
        with self.lock:
            if self.stop_event.is_set():
                return self.proxy_reject_streak
            self.proxy_reject_streak += 1
            n = self.proxy_reject_streak
            if n >= self.args.max_proxy_rejects:
                self.stop_event.set()
                hit = True
        if hit:
            log(f"!! {n} consecutive proxy rejections -> stopping")
        return n

    def _reset_proxy_reject(self) -> None:
        with self.lock:
            self.proxy_reject_streak = 0

    def _bump_leak(self) -> int:
        hit = False
        with self.lock:
            if self.stop_event.is_set():
                return self.leak_streak
            self.leak_streak += 1
            n = self.leak_streak
            if n >= self.args.max_leaks:
                self.stop_event.set()
                hit = True
        if hit:
            log(f"!! {n} consecutive host-ip leaks -> AdsPower is not "
                f"applying proxies; stopping")
        return n

    def _reset_leak(self) -> None:
        with self.lock:
            self.leak_streak = 0

    def _register(self, pid: str, info: dict) -> None:
        with self.lock:
            self.active[pid] = info

    def _unregister(self, pid: str) -> None:
        with self.lock:
            self.active.pop(pid, None)

    def _next_seq(self) -> int:
        with self.lock:
            self.seq += 1
            return self.seq

    # ---------------------------------------------------------- maintenance
    def reconcile(self) -> dict:
        removed_p, removed_x = [], []
        for p in self.api.list_profiles():
            pid = str(p.get("profile_id") or p.get("user_id") or "")
            name = str(p.get("name") or "")
            if pid and QA_NAME_RE.match(name):
                self.api.stop_profile(pid)
                ok, msg = self.api.delete_profile_confirmed(pid)
                if ok:
                    removed_p.append((pid, name))
                    log(f"reconcile: deleted profile {pid} {name}")
                else:
                    log(f"reconcile: delete FAILED {pid} {name}: {msg}")
        time.sleep(2.0)
        for x in self.api.list_proxies():
            pid = str(x.get("proxy_id") or "")
            remark = str(x.get("remark") or "")
            count = str(x.get("profile_count") or "0")
            if (pid and count in ("0", "")
                    and remark.startswith(PROXY_REMARK_PREFIXES)):
                ok, msg = self.api.delete_proxy_confirmed(pid)
                if ok:
                    removed_x.append(pid)
                    log(f"reconcile: deleted proxy {pid} ({remark[:40]})")
                else:
                    log(f"reconcile: proxy delete FAILED {pid}: {msg}")
        return {"profiles": removed_p, "proxies": removed_x}

    # ---------------------------------------------------------- QA
    def _run_qa(self, pid: str, expect_ip: str, report_path: str,
                log_path: str) -> tuple[int, str]:
        cmd = [sys.executable, str(QA_HOVER),
               "--profile-id", pid,
               "--api", self.args.api, "--api-key", self.args.api_key,
               "--expect-ip", expect_ip,
               "--json-out", report_path,
               "--entry", getattr(self.args, "entry", "hub"),
               "--fb-retries", str(self.args.fb_retries),
               "--max-seconds", str(self.args.max_seconds)]
        for flag, attr in (("--url", "url"), ("--fb-url", "fb_url"),
                           ("--hub-url", "hub_url"),
                           ("--site-host", "site_host"),
                           ("--link-text", "link_text"),
                           ("--hover-keys", "hover_keys"),
                           ("--hover-min", "hover_min"),
                           ("--hover-max", "hover_max"),
                           ("--session-min", "session_min"),
                           ("--session-max", "session_max"),
                           ("--read-pause-chance", "read_pause_chance"),
                           ("--read-pause-min", "read_pause_min"),
                           ("--read-pause-max", "read_pause_max"),
                           ("--ad-stare-chance", "ad_stare_chance"),
                           ("--ad-stare-min", "ad_stare_min"),
                           ("--ad-stare-max", "ad_stare_max")):
            value = getattr(self.args, attr, None)
            if value not in (None, ""):
                cmd += [flag, str(value)]
        if getattr(self.args, "slow_scroll", False):
            cmd += ["--slow-scroll"]
        cmd += ["--min-seconds", str(int(getattr(self.args, "min_seconds", 0)
                                          or 0))]
        if getattr(self.args, "allow_no_proxy", False):
            cmd += ["--allow-no-proxy"]
        if self.ws_host:
            cmd += ["--ws-host", self.ws_host]
        # qa_hover self-terminates at max_seconds + 360 so its finally block
        # can close the browser; leave a generous margin for the hard kill.
        timeout = self.args.max_seconds + 540
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=timeout)
            out, err, rc = r.stdout or "", r.stderr or "", r.returncode
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout or ""
            err = (exc.stderr or "") + "\n[runner] qa_hover timed out"
            rc = -9
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        if isinstance(err, bytes):
            err = err.decode(errors="replace")
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(out)
            fh.write("\n--- stderr ---\n")
            fh.write(err)
        return rc, out, err

    # ---------------------------------------------------------- one proxy
    def process_proxy(self, proxy: Proxy) -> None:
        if self.stop_event.is_set():
            return
        seq = self._next_seq()
        name = f"qa-{self.run_id}-{seq:03d}"
        tag = f"{name} {proxy.host}:{proxy.port}"

        ok, reason, geo = check_proxy(proxy, self.state,
                                      timeout=self.args.proxy_timeout)
        if not ok:
            self._bump_proxy_reject()
            log(f"{tag}: proxy rejected -> {reason}")
            append_jsonl(RESULTS_LOG, {
                "ts": int(time.time()), "name": name, "status": "proxy_reject",
                "user": proxy.user, "host": proxy.host, "port": proxy.port,
                "reason": reason,
            })
            return
        self._reset_proxy_reject()
        expect_ip = geo.get("query")
        log(f"{tag}: proxy OK ip={expect_ip} isp={geo.get('isp')}")

        if self.stop_event.is_set():
            return

        proxy_id, res = self.api.create_proxy(proxy, name)
        if not proxy_id:
            self._bump_profile_fail()
            log(f"{tag}: proxy entry create failed -> {res}")
            append_jsonl(RESULTS_LOG, {
                "ts": int(time.time()), "name": name,
                "status": "proxy_create_fail", "user": proxy.user,
                "reason": str(res)[:200],
            })
            return

        fp = make_fingerprint(seq, self.kernels[seq % len(self.kernels)])
        with self.lock:
            self.creating.add(name)
        try:
            pid, res = self.api.create_profile(name, proxy_id, fp)
            msg = str(res.get("msg") or res)
            if not pid and "limit of 12" in msg:
                log("!! profile cap reached at create; cleaning stale "
                    "qa-* profiles")
                for attempt in range(3):
                    removed = self._cleanup_stale_profiles()
                    if removed:
                        log(f"cap cleanup: removed {removed} stale profile(s)")
                    if attempt < 2:
                        time.sleep(10)
                    pid, res = self.api.create_profile(name, proxy_id, fp)
                    if pid:
                        break
                    msg = str(res.get("msg") or res)
                    if "limit of 12" not in msg:
                        break
                if not pid:
                    log("!! profile cap still full after cleanup; stopping")
                    self.stop_event.set()
            if not pid:
                if "limit of 12" not in msg:
                    self._bump_profile_fail()
                self.api.delete_proxy(proxy_id)
                log(f"{tag}: profile create failed -> {res}")
                append_jsonl(RESULTS_LOG, {
                    "ts": int(time.time()), "name": name,
                    "status": "profile_create_fail", "proxy_id": proxy_id,
                    "reason": msg[:200],
                })
                return
            self._register(pid, {"name": name, "proxy_id": proxy_id,
                                 "proxy": proxy, "expect_ip": expect_ip})
        finally:
            with self.lock:
                self.creating.discard(name)

        report_path = os.path.join(REPORTS_DIR, f"{name}.json")
        log_path = os.path.join(REPORTS_DIR, f"{name}.log")
        log(f"{tag}: profile {pid} created; running QA (ip={expect_ip})")

        status, reason, report = "ok", "", {}
        try:
            rc, out, err = self._run_qa(pid, expect_ip, report_path, log_path)
            report = read_json(report_path)
            bip = report.get("browser_ip") or {}
            observed = bip.get("observed")
            bstatus = bip.get("status")
            host_ip = bip.get("host_ip")
            not_proxied = bstatus == "not_proxied" or rc == 6 or (
                host_ip and observed == host_ip)
            if not_proxied:
                status = "not_proxied"
                reason = (f"browser leaked host ip {observed or host_ip}; "
                          f"profile discarded")
                self._bump_leak()
                log(f"!! {tag}: {reason}")
            elif bstatus == "mismatch" or rc == 3 or (
                    bip.get("match") is False and observed):
                status = "ip_mismatch"
                reason = f"expected={expect_ip} observed={observed}"
                self.state.block(ip=expect_ip, user=proxy.user,
                                 reason="browser-ip-mismatch")
                self._bump_profile_fail()
            elif bstatus == "unreadable" or rc == 4:
                status = "ip_unreadable"
                reason = "could not read browser exit ip"
                self._bump_profile_fail()
            elif rc == 5:
                status = "cdp_unreachable"
                reason = (f"CDP not reachable at {self.ws_host or '127.0.0.1'}; "
                          "expose the debug port or run on the AdsPower host")
                log(f"!! {tag}: {reason}")
                self.stop_event.set()
            elif rc != 0:
                status = "qa_error"
                reason = fatal_reason(out, err, rc)
                self._bump_profile_fail()
            else:
                required = required_keys(getattr(self.args, "hover_keys", None))
                present = [k for k in required if k in report]
                missing = [k for k in required if k not in report]
                need = min(int(self.args.min_ads), len(required))
                if len(present) >= need:
                    self._reset_profile_fail()
                    reason = f"{len(present)}/{len(required)} ads"
                else:
                    status = "qa_incomplete"
                    reason = (f"{len(present)}/{len(required)} ads; "
                              f"missing={','.join(missing)}")
                    self._bump_profile_fail()
            if status in ("ok", "qa_incomplete", "ip_mismatch"):
                self._reset_leak()
            log(f"{tag}: QA {status} ({reason})")
            append_jsonl(RESULTS_LOG, {
                "ts": int(time.time()), "name": name, "status": status,
                "user": proxy.user, "host": proxy.host, "port": proxy.port,
                "profile_id": pid, "proxy_id": proxy_id,
                "expect_ip": expect_ip, "observed_ip": observed,
                "host_ip": host_ip,
                "reason": reason, "rc": rc, "target": self.args.target,
                "site_url": self.args.url,
                "present": [k for k in required_keys(
                    getattr(self.args, "hover_keys", None)) if k in report],
                "report": report_path, "log": log_path,
            })
        finally:
            keep = (status != "ok" and self.args.keep_on_failure)
            if not keep:
                self._drop_profile(pid, proxy_id, tag)
            else:
                log(f"{tag}: kept profile {pid} + proxy {proxy_id} "
                    f"(--keep-on-failure)")
            self._unregister(pid)

    def _drop_profile(self, pid: str, proxy_id: str, tag: str) -> bool:
        """Stop, delete, and release a profile; never abort the run on failure."""
        try:
            self.api.stop_profile(pid)
        except Exception:  # noqa: BLE001
            pass
        ok, msg = self.api.delete_profile_confirmed(pid, tries=6)
        if not ok:
            log(f"!! {tag}: delete retry after stop: {msg}")
            try:
                self.api.stop_profile(pid)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(5)
            ok, msg = self.api.delete_profile_confirmed(pid, tries=4)
        if not ok:
            with self.lock:
                self.cleanup_fail_streak += 1
                n = self.cleanup_fail_streak
            log(f"!! {tag}: profile delete FAILED {pid}: {msg}; "
                f"left for --cleanup (cleanup failures={n})")
            if n >= 3:
                log("!! too many cleanup failures -> stopping")
                self.stop_event.set()
            return False
        with self.lock:
            self.cleanup_fail_streak = 0
        ok_x, xmsg = self.api.delete_proxy_confirmed(proxy_id)
        if ok_x:
            log(f"{tag}: cleaned up profile {pid} + proxy {proxy_id}")
        else:
            log(f"{tag}: profile deleted, proxy delete failed "
                f"{proxy_id}: {xmsg}")
        return True

    def _cleanup_stale_profiles(self) -> int:
        """Delete qa-* profiles that are not part of this run's active set."""
        with self.lock:
            active = set(self.active)
            creating = set(self.creating)
        try:
            profiles = self.api.list_profiles()
        except Exception as exc:  # noqa: BLE001
            log(f"cap cleanup: list_profiles failed: {exc}")
            return 0
        removed = 0
        for p in profiles:
            pid = str(p.get("profile_id") or p.get("user_id") or "")
            name = str(p.get("name") or "")
            if (not pid or pid in active or name in creating
                    or not QA_NAME_RE.match(name)):
                continue
            try:
                self.api.stop_profile(pid)
            except Exception:  # noqa: BLE001
                pass
            ok, _ = self.api.delete_profile_confirmed(pid, tries=3)
            if ok:
                removed += 1
                proxy_id = str(p.get("proxy_id") or "")
                if proxy_id:
                    self.api.delete_proxy_confirmed(proxy_id)
                log(f"cap cleanup: deleted stale profile {pid} {name}")
        return removed

    # ---------------------------------------------------------- scheduler
    def run(self, proxies: list[Proxy]) -> None:
        self.load_kernels()
        room = HARD_PROFILE_CAP - len(self.api.list_profiles())
        if room <= 0:
            log(f"!! account profile cap reached "
                f"({HARD_PROFILE_CAP}); run --cleanup and retry")
            return
        workers = max(1, min(self.args.concurrency, room, HARD_PROFILE_CAP))
        if workers >= HARD_PROFILE_CAP and getattr(
                self.args, "keep_on_failure", False):
            log("!! --keep-on-failure at the 12-profile cap would wedge the "
                "run; disabling it")
            self.args.keep_on_failure = False
        log(f"{len(proxies)} proxies, workers={workers}, run={self.run_id}, "
            f"kernels={','.join(str(k) for k in self.kernels) or '(none)'}")
        if not self.kernels:
            log("!! no downloaded Chrome kernels; cannot create profiles")
            return

        remaining = [p for p in proxies
                     if not self.state.blocked_reason(p)]
        log(f"{len(remaining)} proxies after blocked-user filter")

        it = iter(remaining)
        executor = ThreadPoolExecutor(max_workers=workers)
        futures: dict = {}
        warmup_interval = max(0.0, float(getattr(
            self.args, "warmup_interval", 10.0)))
        refill_interval = max(0.0, float(getattr(
            self.args, "refill_interval", 8.0)))
        launched = 0
        next_launch_at = 0.0

        def launch_gate() -> bool:
            """Space out launches so 12 profiles never start in a burst."""
            nonlocal next_launch_at
            wait = next_launch_at - time.time()
            if wait > 0:
                log(f"launch gate: waiting {wait:.1f}s "
                    f"(launched {launched}/{workers})")
                while wait > 0 and not self.stop_event.is_set():
                    time.sleep(min(wait, 0.25))
                    wait = next_launch_at - time.time()
                if self.stop_event.is_set():
                    return False
            interval = (warmup_interval if launched < workers
                        else (refill_interval if workers > 1 else 0.0))
            next_launch_at = (max(time.time(), next_launch_at)
                              + interval * random.uniform(0.8, 1.2))
            return True

        def submit_next() -> bool:
            nonlocal launched
            while not self.stop_event.is_set():
                try:
                    p = next(it)
                except StopIteration:
                    return False
                if not launch_gate():
                    return False
                futures[executor.submit(self.process_proxy, p)] = p
                launched += 1
                return True
            return False

        try:
            for _ in range(workers):
                if not submit_next():
                    break
            while futures:
                done, _ = wait(futures, return_when=FIRST_COMPLETED)
                for f in done:
                    p = futures.pop(f)
                    try:
                        f.result()
                    except Exception as exc:  # noqa: BLE001
                        self._bump_profile_fail()
                        log(f"worker error {p.label}: "
                            f"{type(exc).__name__}: {exc}")
                        log(traceback.format_exc().rstrip())
                if self.stop_event.is_set():
                    continue
                while len(futures) < workers and submit_next():
                    pass
        except KeyboardInterrupt:
            log("Ctrl-C: stopping new work; draining in-flight jobs")
            self.stop_event.set()
            wait(list(futures.keys()), timeout=180)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
            self.cleanup_active()

    def cleanup_active(self) -> None:
        with self.lock:
            items = list(self.active.items())
        if not items:
            return
        log(f"cleaning up {len(items)} active profile(s)")
        for pid, info in items:
            try:
                self.api.stop_profile(pid)
            except Exception:  # noqa: BLE001
                pass
            ok, msg = self.api.delete_profile_confirmed(pid, tries=6)
            if ok:
                self.api.delete_proxy_confirmed(info["proxy_id"])
                log(f"  cleaned {pid} + proxy {info['proxy_id']}")
            else:
                log(f"  FAILED to clean {pid}: {msg} (run --cleanup later)")


def dry_run(args, proxies: list[Proxy]) -> None:
    n = args.count or 1
    log(f"dry-run: checking {n} prox{'y' if n == 1 else 'ies'} (no changes)")
    for p in proxies[:n]:
        geo = curl_check(p, timeout=args.proxy_timeout)
        ok, reason = validate_geo(geo)
        verdict = "OK" if ok else "REJECT"
        print(f"  {p.label}\n    {verdict}: {reason} "
              f"ip={geo.get('query')} isp={geo.get('isp')} "
              f"as={geo.get('as')}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxies", default=str(PROXIES))
    ap.add_argument("--api", default=DEFAULT_API)
    ap.add_argument("--api-key", default=DEFAULT_KEY)
    ap.add_argument("--count", type=int, default=0,
                    help="max proxies this run (0 = all)")
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--max-seconds", type=int, default=None)
    ap.add_argument("--proxy-timeout", type=int, default=25)
    ap.add_argument("--min-ads", type=int, default=6)
    ap.add_argument("--fb-retries", type=int, default=2)
    ap.add_argument("--target", default=None,
                    help="target preset: aboveinsider | charmblessings")
    ap.add_argument("--entry", choices=("hub", "facebook", "direct"),
                    default="hub", help="qa_hover entry mode")
    ap.add_argument("--hub-url", default=None,
                    help="qa_hover hub entry URL")
    ap.add_argument("--url", default=None, help="qa_hover target URL")
    ap.add_argument("--fb-url", default=None,
                    help="qa_hover Facebook entry URL")
    ap.add_argument("--site-host", default=None,
                    help="qa_hover Website link host")
    ap.add_argument("--link-text", default=None,
                    help="expected Facebook link text (optional)")
    ap.add_argument("--hover-keys", default=None,
                    help="comma list of ad units to hover")
    ap.add_argument("--slow-scroll", action="store_const", const=True,
                    default=None, help="slow human scroll")
    ap.add_argument("--min-seconds", type=int, default=None,
                    help="keep scrolling at least this long")
    ap.add_argument("--hover-min", type=float, default=None)
    ap.add_argument("--hover-max", type=float, default=None)
    ap.add_argument("--session-min", type=int, default=None)
    ap.add_argument("--session-max", type=int, default=None)
    ap.add_argument("--read-pause-chance", type=float, default=None)
    ap.add_argument("--read-pause-min", type=float, default=None)
    ap.add_argument("--read-pause-max", type=float, default=None)
    ap.add_argument("--ad-stare-chance", type=float, default=None)
    ap.add_argument("--ad-stare-min", type=float, default=None)
    ap.add_argument("--ad-stare-max", type=float, default=None)
    ap.add_argument("--allow-no-proxy", action="store_true")
    ap.add_argument("--max-profile-failures", type=int, default=10)
    ap.add_argument("--max-leaks", type=int, default=3,
                    help="stop after this many consecutive host-ip leaks")
    ap.add_argument("--max-proxy-rejects", type=int, default=50)
    ap.add_argument("--warmup-interval", type=float, default=10.0,
                    help="seconds between the first launches while ramping "
                         "up to --concurrency (0 disables)")
    ap.add_argument("--refill-interval", type=float, default=8.0,
                    help="seconds between replacement launches once full "
                         "concurrency is reached (0 disables)")
    ap.add_argument("--keep-on-failure", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--cleanup", action="store_true",
                    help="delete leftover qa-* profiles/proxies and exit")
    ap.add_argument("--no-reconcile", action="store_true",
                    help="skip automatic leftover cleanup at startup")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--ws-host", default=None,
                    help="rewrite loopback CDP ws host (default: --api host)")
    ap.add_argument("--download-kernels", action="store_true",
                    help="download missing Chrome kernels and exit")
    ap.add_argument("--kernel-versions", default="157,156,155,154",
                    help="comma-separated Chrome versions for "
                         "--download-kernels")
    ap.add_argument("--kernel-timeout", type=int, default=900,
                    help="seconds to wait per kernel download")
    args = ap.parse_args()
    apply_target_defaults(args)

    proxies = parse_proxies(args.proxies)
    if not proxies and not args.download_kernels:
        raise SystemExit(f"no proxies parsed from {args.proxies}")
    if args.count and args.count > 0:
        proxies = proxies[:args.count]

    if args.dry_run:
        dry_run(args, proxies)
        return

    runner = Runner(args)
    if not runner.api.health():
        raise SystemExit(f"AdsPower API not reachable at {args.api}")

    lock = PidLock()
    if not lock.acquire():
        raise SystemExit(1)
    try:
        if args.download_kernels:
            versions = [int(v) for v in args.kernel_versions.split(",")
                        if v.strip()]
            runner.download_missing_kernels(versions, args.kernel_timeout)
            return
        if args.cleanup:
            summary = runner.reconcile()
            log(f"cleanup done: {len(summary['profiles'])} profiles, "
                f"{len(summary['proxies'])} proxies removed")
            return
        if not args.no_reconcile:
            runner.reconcile()
        runner.run(proxies)
    finally:
        lock.release()


if __name__ == "__main__":
    main()
