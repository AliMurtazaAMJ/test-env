#!/usr/bin/env python3
"""Proxy list parsing, checking, and persistent state for the AdsPower QA runner.

Parses one username:password@host:port line per proxy from proxies.txt (an
optional http(s)/socks scheme and trailing path are stripped), checks
one proxy at a time through ip-api.com (strict US residential), and tracks
blocked IPs / usernames plus every check in an append-only JSONL.  No bulk
prefetch: callers check on demand.

Public API
  parse_proxy_line(line)     -> Proxy | None
  parse_proxies(path)        -> list[Proxy]
  curl_check(proxy)          -> geo dict from ip-api
  validate_geo(geo)          -> (ok, reason)
  State(path)                -> persistent blocked/seen/checked state
  check_proxy(proxy, state)  -> (ok, reason, geo) and records the result
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote, unquote

from paths import PROXIES, PROXY_CHECKS, PROXY_STATE, STATE
from runtime import append_jsonl, atomic_write

PROXIES_FILE = str(PROXIES)
STATE_DIR = str(STATE)
STATE_FILE = str(PROXY_STATE)
CHECKS_LOG = str(PROXY_CHECKS)

TARGET_COUNTRY = "US"
DENY_ASN = ("AS400463", "AS154500")
IPAPI_FIELDS = ("status,message,countryCode,regionName,city,isp,as,"
                "mobile,proxy,hosting,query")
IPAPI_URL = f"http://ip-api.com/json/?fields={IPAPI_FIELDS}"


@dataclass(frozen=True)
class Proxy:
    user: str
    password: str
    host: str
    port: str
    raw: str = ""

    @property
    def key(self) -> str:
        return self.user

    @property
    def curl_proxy(self) -> str:
        user = quote(self.user, safe="")
        password = quote(self.password, safe="")
        return f"http://{user}:{password}@{self.host}:{self.port}"

    @property
    def label(self) -> str:
        return f"{self.host}:{self.port}/{self.user}"


SCHEME_RE = re.compile(r"^(?:https?|socks5h?|socks4)://", re.IGNORECASE)


def parse_proxy_line(line: str) -> Proxy | None:
    raw = line.strip()
    if not raw or raw.startswith("#"):
        return None
    url_form = bool(SCHEME_RE.match(raw))
    body = raw
    if url_form:
        body = SCHEME_RE.sub("", body, count=1)
        for sep_ch in "/?#":
            body = body.split(sep_ch, 1)[0]
    userinfo, sep, hostport = body.rpartition("@")
    if not sep:
        return None
    user, sep, password = userinfo.partition(":")
    if not sep or not user or not password:
        return None
    if url_form:
        user = unquote(user)
        password = unquote(password)
    host, sep, port = hostport.rpartition(":")
    if not sep or not host or not port.isdigit():
        return None
    if not 1 <= int(port) <= 65535:
        return None
    return Proxy(user, password, host, port, raw=raw)


def parse_proxies(path: str = PROXIES_FILE) -> list[Proxy]:
    out: list[Proxy] = []
    seen: set[str] = set()
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            p = parse_proxy_line(line)
            if not p or p.key in seen:
                continue
            seen.add(p.key)
            out.append(p)
    return out


CURL = shutil.which("curl") or "curl"


def curl_check(proxy: Proxy, timeout: int = 25) -> dict:
    cmd = [CURL, "-sS", "-m", str(timeout),
           "-x", proxy.curl_proxy, IPAPI_URL]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout + 8)
    except Exception as exc:  # noqa: BLE001
        return {"status": "fail", "message": f"{type(exc).__name__}: {exc}"}
    if r.returncode != 0:
        return {"status": "fail",
                "message": (r.stderr or "").strip()[:200] or "curl failed"}
    txt = (r.stdout or "").strip()
    try:
        return json.loads(txt)
    except Exception:  # noqa: BLE001
        return {"status": "fail", "message": f"bad json: {txt[:120]}"}


def validate_geo(geo: dict | None) -> tuple[bool, str]:
    if not geo or geo.get("status") != "success":
        msg = (geo or {}).get("message", "no-status")
        return False, f"ipapi:{str(msg)[:80]}"
    if geo.get("countryCode") != TARGET_COUNTRY:
        return False, f"country={geo.get('countryCode')}"
    if geo.get("proxy"):
        return False, "proxy=true"
    if geo.get("hosting"):
        return False, "hosting=true"
    if geo.get("mobile"):
        return False, "mobile=true"
    asn = str(geo.get("as") or "").split(" ")[0]
    if asn in DENY_ASN:
        return False, f"asn-deny={asn}"
    if not geo.get("query"):
        return False, "no-ip"
    return True, "ok"


class State:
    """Thread-safe persistent proxy state."""

    def __init__(self, path: str = STATE_FILE):
        self.path = path
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.data = self._load()

    def _load(self) -> dict:
        base = {
            "blocked_ips": {},
            "blocked_users": {},
            "seen_ips": {},
            "checked": {},
            "counters": {"proxy_reject_streak": 0,
                         "profile_fail_streak": 0},
        }
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:  # noqa: BLE001
            return base
        for k, v in base.items():
            d.setdefault(k, v)
        for k, v in base["counters"].items():
            d["counters"].setdefault(k, v)
        return d

    def save(self) -> None:
        atomic_write(self.path, self.data, indent=1, sort_keys=True)

    def blocked_reason(self, proxy: Proxy) -> str | None:
        reason = self.data["blocked_users"].get(proxy.user)
        return f"user-blocked:{reason}" if reason else None

    def ip_blocked(self, ip: str) -> str | None:
        return self.data["blocked_ips"].get(ip)

    def ip_owner(self, ip: str) -> str | None:
        return self.data["seen_ips"].get(ip)

    def block(self, *, ip: str | None = None, user: str | None = None,
              reason: str = "") -> None:
        with self.lock:
            if ip:
                self.data["blocked_ips"][ip] = reason
            if user:
                self.data["blocked_users"][user] = reason
            self.save()

    def record(self, proxy: Proxy, geo: dict | None, ok: bool,
               reason: str) -> dict:
        geo = geo or {}
        ip = geo.get("query")
        rec = {
            "ts": int(time.time()),
            "user": proxy.user,
            "host": proxy.host,
            "port": proxy.port,
            "ok": bool(ok),
            "reason": reason,
            "ip": ip,
            "country": geo.get("countryCode"),
            "isp": geo.get("isp"),
            "as": geo.get("as"),
        }
        with self.lock:
            self.data["checked"][proxy.user] = {
                "ts": rec["ts"], "ok": rec["ok"], "reason": reason, "ip": ip,
            }
            if ok and ip and ip not in self.data["seen_ips"]:
                self.data["seen_ips"][ip] = proxy.user
            self.save()
        append_jsonl(CHECKS_LOG, rec)
        return rec


def check_proxy(proxy: Proxy, state: State,
                timeout: int = 25) -> tuple[bool, str, dict]:
    """Check one proxy on demand, enforce policy, and persist the result."""
    reason = state.blocked_reason(proxy)
    if reason:
        return False, reason, {}
    geo = curl_check(proxy, timeout=timeout)
    ok, reason = validate_geo(geo)
    if ok:
        ip = geo.get("query")
        blocked = state.ip_blocked(ip)
        if blocked:
            ok, reason = False, f"ip-blocked:{blocked}"
        else:
            owner = state.ip_owner(ip)
            if owner and owner != proxy.user:
                ok, reason = False, f"duplicate-ip:{owner}"
    state.record(proxy, geo, ok, reason)
    return ok, reason, geo
