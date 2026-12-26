#!/usr/bin/env python3
"""FastAPI control plane for the AdsPower QA runner."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ads_api import AdsApi, AdsApiError
from config import (DEFAULT_HUB_URL, ConfigModel, deep_merge, get_config,
                    load_config, model_dump, public_config, resolve_target,
                    set_config)
from jobs import manager
from paths import (JOB_HISTORY, PROXIES, PROXY_CHECKS, QA_MANUAL, QA_RUNNER,
                   REPORTS_DIR, RESULTS_LOG, RUNNER_LOCK, STATE, WEB,
                   WEB_INDEX, ensure_state)
from proxy_check import State as ProxyState, parse_proxies
from runtime import atomic_write

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

_proxy_cache_lock = threading.Lock()
_proxy_cache: dict[str, Any] = {"key": None, "lines": [], "parsed": 0}


class JobRequest(BaseModel):
    mode: str = "run"
    overrides: Optional[dict] = None


class ProxySaveRequest(BaseModel):
    text: str
    append: bool = False


class UnblockRequest(BaseModel):
    user: Optional[str] = None
    ip: Optional[str] = None


class StartProfileRequest(BaseModel):
    profile_id: str


class DeleteProfilesRequest(BaseModel):
    profile_ids: list[str]
    confirm: bool = False


class MoveProfilesRequest(BaseModel):
    user_ids: list[str]
    group_id: str


class GroupCreateRequest(BaseModel):
    group_name: str
    remark: str = ""


class GroupUpdateRequest(BaseModel):
    group_id: str
    group_name: str
    remark: str = ""


class KernelDownloadRequest(BaseModel):
    versions: Optional[list[str]] = None


class DeleteAdsProxiesRequest(BaseModel):
    proxy_ids: list[str]
    confirm: bool = False


def _detail_text(detail: Any) -> str:
    if isinstance(detail, dict):
        return str(detail.get("msg") or detail)
    return str(detail)


def _norm_profile(profile: dict) -> dict:
    return {
        "profile_id": str(profile.get("profile_id")
                          or profile.get("user_id") or ""),
        "name": str(profile.get("name") or ""),
        "group_id": str(profile.get("group_id") or "0"),
        "proxy_id": str(profile.get("proxy_id") or ""),
        "remark": str(profile.get("remark") or ""),
        "raw": profile,
    }


class AdsBridge:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    async def call(self, path: str, method: str = "GET", payload=None,
                   timeout: float = 30, auth: bool = True) -> dict:
        cfg = get_config()
        api = cfg.get("api") or {}
        base = str(api.get("base") or "").strip().rstrip("/")
        key = str(api.get("key") or "").strip()
        if not base:
            raise HTTPException(400, "AdsPower API base is not configured")
        client = AdsApi(base, key)
        async with self._lock:
            try:
                return await asyncio.to_thread(
                    client.request, path, method, payload, timeout, auth)
            except AdsApiError as exc:
                status = exc.status if 400 <= exc.status < 600 else 502
                raise HTTPException(status, {
                    "code": exc.code,
                    "msg": str(exc),
                    "data": exc.data,
                })


ads = AdsBridge()


def require_idle() -> None:
    if manager.is_busy():
        raise HTTPException(
            409, f"a job is {manager.snapshot()['status']}; stop it first")


def validate_job(mode: str, cfg: dict) -> None:
    api = cfg.get("api") or {}
    runner = cfg.get("runner") or {}
    base = str(api.get("base") or "").strip()
    if mode in ("run", "manual", "cleanup", "kernels") and not base:
        raise HTTPException(400, "AdsPower API base is not configured")
    if mode in ("run", "dry_run", "manual"):
        try:
            count = len(parse_proxies(str(PROXIES)))
        except Exception as exc:
            raise HTTPException(400, f"cannot read proxies.txt: {exc}")
        if count == 0:
            raise HTTPException(400,
                                "proxies.txt contains no valid proxy lines")
    if mode == "run":
        if int(runner.get("concurrency", 0)) < 1:
            raise HTTPException(400, "concurrency must be >= 1")
        if int(runner.get("max_seconds", 0)) < 1:
            raise HTTPException(400, "max_seconds must be >= 1")
        if int(runner.get("count", 0)) < 0:
            raise HTTPException(400, "count must be >= 0")
        if int(runner.get("session_min_seconds", 0)) < 30:
            raise HTTPException(400, "session min must be >= 30")
        if (int(runner.get("session_max_seconds", 0))
                < int(runner.get("session_min_seconds", 0))):
            raise HTTPException(
                400, "session max must be >= session min")
        for key in ("read_pause_chance", "ad_stare_chance"):
            value = float(runner.get(key) or 0.0)
            if value < 0 or value > 1:
                raise HTTPException(400, f"{key} must be between 0 and 1")
        for key in ("read_pause_min", "read_pause_max",
                    "ad_stare_min", "ad_stare_max"):
            if float(runner.get(key) or 0.0) < 0:
                raise HTTPException(400, f"{key} must be >= 0")
        if float(runner.get("read_pause_max", 0)) < float(
                runner.get("read_pause_min", 0)):
            raise HTTPException(400, "read pause max must be >= min")
        if float(runner.get("ad_stare_max", 0)) < float(
                runner.get("ad_stare_min", 0)):
            raise HTTPException(400, "ad stare max must be >= min")
    if mode == "manual":
        if int(runner.get("concurrency", 0)) < 1:
            raise HTTPException(400, "concurrency must be >= 1")
        if int(runner.get("manual_detect_seconds", 0)) < 2:
            raise HTTPException(
                400, "manual detect seconds must be >= 2")
        if int(runner.get("manual_min_lifetime", 0)) < 0:
            raise HTTPException(
                400, "manual min lifetime must be >= 0")
        if int(runner.get("manual_grace_seconds", 0)) < 5:
            raise HTTPException(
                400, "manual grace seconds must be >= 5")
    if mode == "kernels" and not str(
            runner.get("kernel_versions") or "").strip():
        raise HTTPException(400, "kernel_versions is empty")


def build_job_argv(mode: str, cfg: dict) -> list[str]:
    api = cfg.get("api") or {}
    runner = cfg.get("runner") or {}
    qa = cfg.get("qa") or {}
    script = QA_MANUAL if mode == "manual" else QA_RUNNER
    argv = [sys.executable, str(script),
            "--api", str(api.get("base") or "").rstrip("/")]
    if api.get("key"):
        argv += ["--api-key", str(api["key"])]
    if api.get("ws_host"):
        argv += ["--ws-host", str(api["ws_host"])]
    argv += ["--proxies", str(PROXIES)]

    if mode == "dry_run":
        argv += ["--dry-run",
                 "--count", str(int(runner.get("count") or 1)),
                 "--proxy-timeout", str(int(runner.get("proxy_timeout", 25)))]
        return argv
    if mode == "cleanup":
        return argv + ["--cleanup"]
    if mode == "kernels":
        return argv + [
            "--download-kernels",
            "--kernel-versions", str(runner.get("kernel_versions") or ""),
            "--kernel-timeout", str(int(runner.get("kernel_timeout", 900))),
        ]
    if mode == "manual":
        tgt = resolve_target(cfg)
        argv += [
            "--target", str(tgt.get("name") or "aboveinsider"),
            "--concurrency", str(int(runner.get("concurrency", 2))),
            "--detect-seconds",
            str(int(runner.get("manual_detect_seconds", 5))),
            "--min-lifetime",
            str(int(runner.get("manual_min_lifetime", 15))),
            "--grace-seconds",
            str(int(runner.get("manual_grace_seconds", 30))),
            "--max-seconds",
            str(int(tgt.get("max_seconds")
                    or runner.get("max_seconds", 300))),
            "--proxy-timeout", str(int(runner.get("proxy_timeout", 25))),
            "--max-profile-failures",
            str(int(runner.get("max_profile_failures", 10))),
            "--max-proxy-rejects",
            str(int(runner.get("max_proxy_rejects", 50))),
            "--entry", str(qa.get("entry") or "hub"),
        ]
        hub_url = str(qa.get("hub_url") or "").strip() or DEFAULT_HUB_URL
        argv += ["--hub-url", hub_url]
        for flag, key in (("--url", "url"), ("--fb-url", "fb_url"),
                          ("--site-host", "site_host"),
                          ("--link-text", "link_text")):
            if tgt.get(key):
                argv += [flag, str(tgt[key])]
        if runner.get("run_id"):
            argv += ["--run-id", str(runner["run_id"])]
        return argv

    tgt = resolve_target(cfg)
    hub_url = str(qa.get("hub_url") or "").strip() or DEFAULT_HUB_URL
    argv += [
        "--target", str(tgt.get("name") or "aboveinsider"),
        "--count", str(int(runner.get("count", 0))),
        "--concurrency", str(int(runner.get("concurrency", 3))),
        "--max-seconds", str(int(tgt.get("max_seconds")
                                or runner.get("max_seconds", 300))),
        "--proxy-timeout", str(int(runner.get("proxy_timeout", 25))),
        "--min-ads", str(int(runner.get("min_ads", 6))),
        "--min-seconds", str(int(tgt.get("min_seconds") or 0)),
        "--fb-retries", str(int(runner.get("fb_retries", 2))),
        "--max-profile-failures",
        str(int(runner.get("max_profile_failures", 10))),
        "--max-proxy-rejects", str(int(runner.get("max_proxy_rejects", 50))),
        "--entry", str(qa.get("entry") or "hub"),
        "--hub-url", hub_url,
        "--hover-keys", str(tgt.get("hover_keys") or ""),
        "--session-min", str(int(runner.get("session_min_seconds", 120))),
        "--session-max", str(int(runner.get("session_max_seconds", 300))),
        "--read-pause-chance",
        str(float(runner.get("read_pause_chance", 0.22))),
        "--read-pause-min", str(float(runner.get("read_pause_min", 3.0))),
        "--read-pause-max", str(float(runner.get("read_pause_max", 12.0))),
        "--ad-stare-chance",
        str(float(runner.get("ad_stare_chance", 0.30))),
        "--ad-stare-min", str(float(runner.get("ad_stare_min", 6.0))),
        "--ad-stare-max", str(float(runner.get("ad_stare_max", 16.0))),
    ]
    if tgt.get("slow_scroll"):
        argv.append("--slow-scroll")
    for flag, key in (("--url", "url"), ("--fb-url", "fb_url"),
                      ("--site-host", "site_host"),
                      ("--link-text", "link_text")):
        if tgt.get(key):
            argv += [flag, str(tgt[key])]
    if runner.get("keep_on_failure"):
        argv.append("--keep-on-failure")
    if runner.get("no_reconcile"):
        argv.append("--no-reconcile")
    if runner.get("run_id"):
        argv += ["--run-id", str(runner["run_id"])]
    for flag, key in (("--hover-min", "hover_min"),
                      ("--hover-max", "hover_max")):
        if qa.get(key) is not None:
            argv += [flag, str(qa[key])]
    if qa.get("allow_no_proxy"):
        argv.append("--allow-no-proxy")
    return argv


def _start_job(mode: str, overrides: Optional[dict] = None) -> dict:
    if mode not in ("run", "dry_run", "manual", "cleanup", "kernels"):
        raise HTTPException(400, f"unknown job mode: {mode}")
    if manager.is_busy():
        raise HTTPException(
            409, f"a job is already {manager.snapshot()['status']}")
    cfg = deep_merge(get_config(), overrides or {})
    try:
        cfg = model_dump(ConfigModel(**cfg))
    except Exception as exc:
        raise HTTPException(400, f"invalid config: {exc}")
    validate_job(mode, cfg)
    argv = build_job_argv(mode, cfg)
    try:
        return manager.start(mode, argv)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    except OSError as exc:
        raise HTTPException(500, f"failed to start job: {exc}")


def _report_path(name: str, suffix: str):
    if not NAME_RE.match(name):
        raise HTTPException(400, "invalid report name")
    path = (REPORTS_DIR / f"{name}{suffix}").resolve()
    if path.parent != REPORTS_DIR.resolve():
        raise HTTPException(400, "invalid report name")
    if not path.is_file():
        raise HTTPException(404, "report not found")
    return path


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_state()
    set_config(load_config())
    manager.reap_orphan()
    print("[server] state ready", flush=True)
    try:
        yield
    finally:
        try:
            manager.stop()
        except Exception:
            pass


app = FastAPI(title="AdsPower QA Control", lifespan=lifespan)
if WEB.is_dir():
    app.mount("/static", StaticFiles(directory=str(WEB)), name="static")


@app.get("/")
def index():
    if WEB_INDEX.is_file():
        return FileResponse(WEB_INDEX, media_type="text/html")
    return HTMLResponse(
        "<h1>UI not found</h1><p>Missing web/index.html</p>",
        status_code=500)


@app.get("/api/config")
def api_get_config():
    return public_config(get_config())


@app.put("/api/config")
def api_put_config(payload: dict):
    incoming = dict(payload or {})
    api_in = incoming.get("api")
    if isinstance(api_in, dict):
        api_in = dict(api_in)
        if not str(api_in.get("key") or "").strip():
            api_in.pop("key", None)
        incoming["api"] = api_in
    merged = deep_merge(get_config(), incoming)
    try:
        cfg = model_dump(ConfigModel(**merged))
    except Exception as exc:
        raise HTTPException(400, f"invalid config: {exc}")
    set_config(cfg)
    return public_config(cfg)


@app.get("/api/status")
async def api_status():
    cfg = get_config()
    health: dict[str, Any] = {"ok": False, "msg": "unchecked"}
    try:
        res = await ads.call("/status", auth=False, timeout=6)
        health = {"ok": res.get("code") == 0,
                  "msg": str(res.get("msg") or ""),
                  "data": res.get("data")}
    except HTTPException as exc:
        health = {"ok": False, "msg": _detail_text(exc.detail)}
    except Exception as exc:
        health = {"ok": False, "msg": f"{type(exc).__name__}: {exc}"}
    proxy_count = 0
    try:
        proxy_count = len(parse_proxies(str(PROXIES)))
    except Exception:
        pass
    lock_pid = None
    try:
        lock_pid = int(RUNNER_LOCK.read_text(encoding="utf-8").strip() or 0)
        lock_pid = lock_pid or None
    except Exception:
        pass
    return {
        "job": manager.snapshot(),
        "ads": health,
        "proxies": {"count": proxy_count},
        "lock_pid": lock_pid,
        "api_base": (cfg.get("api") or {}).get("base"),
        "last_seq": manager.last_seq(),
        "now": time.time(),
    }


@app.post("/api/jobs")
def api_start_job(req: JobRequest):
    return _start_job(req.mode, req.overrides)


@app.post("/api/jobs/stop")
def api_stop_job():
    return manager.stop()


@app.get("/api/jobs/history")
def api_job_history(limit: int = 50):
    limit = max(1, min(limit, 500))
    items: deque[dict] = deque(maxlen=limit)
    try:
        with open(JOB_HISTORY, "r", encoding="utf-8",
                  errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return {"items": list(reversed(items))}


@app.get("/api/logs")
def api_logs(since: int = 0, limit: int = 1000):
    items = manager.logs_since(since)
    return {"items": items[-max(1, min(limit, 5000)):],
            "last_seq": manager.last_seq()}


@app.get("/api/logs/stream")
async def api_logs_stream(request: Request, since: int = 0):
    last_id = request.headers.get("last-event-id", "")
    if since <= 0 and last_id.isdigit():
        since = int(last_id)

    async def gen():
        cursor = max(0, int(since))
        last_ping = time.time()
        yield "retry: 3000\n\n"
        while True:
            if await request.is_disconnected():
                break
            items = manager.logs_since(cursor)
            if items:
                for item in items:
                    cursor = int(item["seq"])
                    yield f"id: {cursor}\ndata: {json.dumps(item)}\n\n"
                last_ping = time.time()
            elif time.time() - last_ping > 15:
                yield ": ping\n\n"
                last_ping = time.time()
            await asyncio.sleep(0.5)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/results")
def api_results(status: Optional[str] = None, limit: int = 200,
                offset: int = 0):
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    items: list[dict] = []
    try:
        with open(RESULTS_LOG, "r", encoding="utf-8",
                  errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if status and str(rec.get("status")) != status:
                    continue
                items.append(rec)
    except FileNotFoundError:
        pass
    items.reverse()
    return {"total": len(items), "items": items[offset:offset + limit]}


@app.get("/api/reports/{name}/log")
def api_report_log(name: str):
    return FileResponse(_report_path(name, ".log"), media_type="text/plain")


@app.get("/api/reports/{name}")
def api_report(name: str):
    return FileResponse(_report_path(name, ".json"),
                        media_type="application/json")


def _proxy_snapshot() -> tuple[list[str], int]:
    """Return (all physical lines, valid unique proxy count), cached by mtime."""
    try:
        st = PROXIES.stat()
        key = (st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return [], 0
    with _proxy_cache_lock:
        if _proxy_cache["key"] == key:
            return _proxy_cache["lines"], _proxy_cache["parsed"]
    try:
        text = PROXIES.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        text = ""
    lines = text.splitlines()
    try:
        parsed = len(parse_proxies(str(PROXIES)))
    except Exception:
        parsed = 0
    with _proxy_cache_lock:
        _proxy_cache.update(key=key, lines=lines, parsed=parsed)
    return lines, parsed


@app.get("/api/proxies")
def api_get_proxies(offset: int = 0, limit: int = 100):
    offset = max(0, offset)
    limit = max(1, min(limit, 500))
    lines, parsed = _proxy_snapshot()
    chunk = lines[offset:offset + limit]
    return {
        "text": "\n".join(chunk),
        "offset": offset,
        "limit": limit,
        "returned": len(chunk),
        "lines": len(lines),
        "parsed": parsed,
        "has_more": offset + len(chunk) < len(lines),
    }


@app.put("/api/proxies")
def api_put_proxies(req: ProxySaveRequest):
    require_idle()
    text = req.text
    if req.append:
        try:
            existing = PROXIES.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            existing = ""
        text = existing.rstrip("\n") + "\n" + text
    lines = [ln for ln in text.splitlines()
             if ln.strip() and not ln.strip().startswith("#")]
    tmp = STATE / f"proxies.{os.getpid()}.tmp"
    tmp.write_text(text, encoding="utf-8")
    try:
        parsed = len(parse_proxies(str(tmp)))
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    if parsed == 0:
        raise HTTPException(400,
                            "no valid proxy lines parsed; file not saved")
    atomic_write(PROXIES, text)
    return {"saved": True, "lines": len(lines), "parsed": parsed,
            "skipped": max(0, len(lines) - parsed)}


@app.get("/api/proxies/state")
def api_proxies_state():
    state = ProxyState()
    return {
        "blocked_ips": state.data.get("blocked_ips", {}),
        "blocked_users": state.data.get("blocked_users", {}),
        "seen_ips": state.data.get("seen_ips", {}),
        "checked": state.data.get("checked", {}),
        "counters": state.data.get("counters", {}),
    }


@app.get("/api/proxies/checks")
def api_proxies_checks(limit: int = 200):
    limit = max(1, min(limit, 2000))
    items: deque[dict] = deque(maxlen=limit)
    try:
        with open(PROXY_CHECKS, "r", encoding="utf-8",
                  errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return {"items": list(reversed(items))}


@app.post("/api/proxies/unblock")
def api_proxies_unblock(req: UnblockRequest):
    require_idle()
    state = ProxyState()
    removed: list[dict] = []
    with state.lock:
        if req.user and req.user in state.data.get("blocked_users", {}):
            state.data["blocked_users"].pop(req.user, None)
            removed.append({"user": req.user})
        if req.ip and req.ip in state.data.get("blocked_ips", {}):
            state.data["blocked_ips"].pop(req.ip, None)
            removed.append({"ip": req.ip})
        if removed:
            state.save()
    if not removed:
        raise HTTPException(404, "no matching blocked entry")
    return {"removed": removed}


@app.get("/api/ads/health")
async def api_ads_health():
    try:
        res = await ads.call("/status", auth=False, timeout=8)
        return {"ok": res.get("code") == 0, "response": res}
    except HTTPException as exc:
        return JSONResponse(status_code=200, content={
            "ok": False, "msg": _detail_text(exc.detail)})


@app.get("/api/ads/profiles")
async def api_ads_profiles(page: int = 1, limit: int = 200):
    page = max(1, page)
    limit = max(1, min(limit, 200))
    res = await ads.call("/api/v2/browser-profile/list", "POST",
                         {"page": page, "limit": limit})
    data = res.get("data") or {}
    return {
        "code": res.get("code"),
        "msg": res.get("msg"),
        "page": page,
        "limit": limit,
        "total": data.get("total") or data.get("count"),
        "items": [_norm_profile(p) for p in (data.get("list") or [])],
    }


@app.get("/api/ads/profiles/active")
async def api_ads_active():
    return await ads.call("/api/v1/browser/local-active")


@app.post("/api/ads/profiles/start")
async def api_ads_start(req: StartProfileRequest):
    require_idle()
    return await ads.call(
        f"/api/v1/browser/start?user_id={req.profile_id}"
        "&cdp_mask=1&headless=0&ip_tab=1&last_opened_tabs=0",
        timeout=120)


@app.post("/api/ads/profiles/stop")
async def api_ads_stop(req: StartProfileRequest):
    return await ads.call(
        f"/api/v1/browser/stop?user_id={req.profile_id}", timeout=60)


@app.post("/api/ads/profiles/delete")
async def api_ads_delete(req: DeleteProfilesRequest):
    require_idle()
    if not req.confirm:
        raise HTTPException(400, "confirm=true is required")
    results: list[dict] = []
    for pid in req.profile_ids:
        try:
            await ads.call(f"/api/v1/browser/stop?user_id={pid}",
                           timeout=30)
        except HTTPException:
            pass
        res: dict = {}
        for _ in range(3):
            res = await ads.call("/api/v2/browser-profile/delete", "POST",
                                 {"profile_id": [pid]})
            if res.get("code") == 0:
                break
            await asyncio.sleep(1.5)
        results.append({"profile_id": pid, "result": res})
    return {"results": results}


@app.post("/api/ads/profiles/move")
async def api_ads_move(req: MoveProfilesRequest):
    require_idle()
    return await ads.call("/api/v1/user/regroup", "POST",
                          {"user_ids": req.user_ids,
                           "group_id": req.group_id})


@app.get("/api/ads/groups")
async def api_ads_groups():
    return await ads.call("/api/v1/group/list?page=1&page_size=2000")


@app.post("/api/ads/groups")
async def api_ads_group_create(req: GroupCreateRequest):
    return await ads.call("/api/v1/group/create", "POST", {
        "group_name": req.group_name, "remark": req.remark})


@app.post("/api/ads/groups/update")
async def api_ads_group_update(req: GroupUpdateRequest):
    return await ads.call("/api/v1/group/update", "POST", {
        "group_id": req.group_id,
        "group_name": req.group_name,
        "remark": req.remark,
    })


@app.get("/api/ads/kernels")
async def api_ads_kernels():
    return await ads.call(
        "/api/v2/browser-profile/kernels?kernel_type=Chrome")


@app.post("/api/ads/kernels/download")
def api_ads_kernels_download(req: KernelDownloadRequest):
    overrides = None
    if req.versions:
        overrides = {"runner": {
            "kernel_versions": ",".join(str(v) for v in req.versions)}}
    return _start_job("kernels", overrides)


@app.get("/api/ads/proxies")
async def api_ads_proxies(page: int = 1, limit: int = 200):
    page = max(1, page)
    limit = max(1, min(limit, 200))
    return await ads.call("/api/v2/proxy-list/list", "POST",
                          {"page": page, "limit": limit})


@app.post("/api/ads/proxies/delete")
async def api_ads_proxies_delete(req: DeleteAdsProxiesRequest):
    require_idle()
    if not req.confirm:
        raise HTTPException(400, "confirm=true is required")
    return await ads.call("/api/v2/proxy-list/delete", "POST",
                          {"proxy_id": req.proxy_ids})


def main() -> None:
    parser = argparse.ArgumentParser(
        description="AdsPower QA control server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8008)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()
    import uvicorn

    if args.reload:
        uvicorn.run("server:app", host=args.host, port=args.port,
                    reload=True)
    else:
        uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
