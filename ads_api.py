from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import TYPE_CHECKING

from api_throttle import api_throttle

if TYPE_CHECKING:
    from proxy_check import Proxy


class AdsApiError(Exception):
    def __init__(self, message: str, *, status: int = 502, code: int = -1,
                 data=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.data = data


class AdsApi:
    def __init__(self, base: str, key: str = ""):
        self.base = str(base or "").rstrip("/")
        self.key = str(key or "")

    def request(self, path: str, method: str = "GET", payload=None,
                timeout: float = 90, auth: bool = True) -> dict:
        if not self.base:
            raise AdsApiError("AdsPower API base is not configured",
                              status=400)
        api_throttle()
        headers = {"Accept": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                status = int(getattr(resp, "status", 200))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            status = int(exc.code)
            parsed = {}
            try:
                parsed = json.loads(raw)
            except ValueError:
                pass
            msg = (parsed.get("msg") if isinstance(parsed, dict) else None)
            msg = msg or f"HTTP {status}: {raw[:200]}"
            raise AdsApiError(str(msg), status=status,
                              code=int((parsed or {}).get("code", -1)),
                              data=(parsed or {}).get("data"))
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise AdsApiError(f"{type(exc).__name__}: {exc}", status=502)
        try:
            result = json.loads(raw)
        except ValueError:
            raise AdsApiError(
                f"AdsPower returned non-JSON ({status}): {raw[:200]}",
                status=502)
        if not isinstance(result, dict):
            raise AdsApiError("AdsPower returned an unexpected payload",
                              status=502)
        return result

    def call(self, path: str, method: str = "GET", payload=None,
             timeout: float = 90, auth: bool = True) -> dict:
        try:
            return self.request(path, method, payload, timeout, auth)
        except AdsApiError as exc:
            return {"code": -1, "msg": str(exc)}

    def retry(self, path: str, method: str = "GET", payload=None,
              tries: int = 4, timeout: float = 90,
              auth: bool = True) -> dict:
        last = None
        for i in range(tries):
            try:
                res = self.request(path, method, payload, timeout, auth)
                if res.get("code") == 0:
                    return res
                last = res
                msg = str(res.get("msg", ""))
                if "AggregateError" not in msg and "Too many" not in msg:
                    return res
            except AdsApiError as exc:
                last = {"code": -1, "msg": str(exc)}
                if exc.status not in (429, 500, 502, 503, 504):
                    return last
            if i + 1 < tries:
                time.sleep(2 + i * 2)
        return last or {"code": -1, "msg": "retry exhausted"}

    def health(self) -> bool:
        for i in range(3):
            if self.call("/status", timeout=8, auth=False).get("code") == 0:
                return True
            time.sleep(1.5 * (i + 1))
        return False

    def list_profiles(self, page: int = 1, limit: int = 200) -> list:
        r = self.retry("/api/v2/browser-profile/list", "POST",
                       {"page": page, "limit": limit})
        return (r.get("data") or {}).get("list") or []

    def list_proxies(self, page: int = 1, limit: int = 200) -> list:
        r = self.retry("/api/v2/proxy-list/list", "POST",
                       {"page": page, "limit": limit})
        return (r.get("data") or {}).get("list") or []

    def find_proxies_by_user(self, user: str) -> list:
        return [p for p in self.list_proxies()
                if str(p.get("user") or "") == user]

    def create_proxy(self, proxy: "Proxy", name: str):
        r = self.retry("/api/v2/proxy-list/create", "POST", [{
            "type": "http", "host": proxy.host, "port": proxy.port,
            "user": proxy.user, "password": proxy.password,
            "proxy_soft": "other", "global_config": "0",
            "proxy_name": name, "remark": f"qa-runner {proxy.user}",
        }])
        if r.get("code") == 0:
            try:
                return r["data"]["proxy_id"][0], r
            except (KeyError, IndexError, TypeError):
                pass
        matches = self.find_proxies_by_user(proxy.user)
        if matches:
            keep = str(matches[0].get("proxy_id"))
            for extra in matches[1:]:
                self.delete_proxy(str(extra.get("proxy_id")))
            return keep, {"code": 0, "msg": "reused existing proxy",
                          "data": matches[0]}
        return None, r

    def create_profile(self, name: str, proxy_id: str, fp: dict):
        r = self.retry("/api/v2/browser-profile/create", "POST", {
            "name": name, "group_id": "0", "proxyid": proxy_id,
            "fingerprint_config": fp, "remark": "qa-runner us residential",
        })
        if r.get("code") != 0:
            return None, r
        data = r.get("data") or {}
        pid = data.get("profile_id") or data.get("id")
        return pid, r

    def profile_proxy_config(self, pid: str) -> dict | None:
        for item in self.list_profiles():
            if item.get("profile_id") == pid:
                return item.get("user_proxy_config") or {}
        return None

    def start_profile(self, pid: str, timeout: float = 120) -> dict:
        return self.retry(
            f"/api/v1/browser/start?user_id={pid}"
            "&cdp_mask=1&headless=0&ip_tab=1&last_opened_tabs=0",
            timeout=timeout)

    def stop_profile(self, pid: str) -> dict:
        return self.retry(f"/api/v1/browser/stop?user_id={pid}",
                          tries=1, timeout=30)

    def delete_profile(self, pid: str) -> dict:
        return self.retry("/api/v2/browser-profile/delete", "POST",
                          {"profile_id": [pid]})

    def delete_profile_confirmed(self, pid: str,
                                 tries: int = 4) -> tuple[bool, str]:
        last = None
        for i in range(tries):
            r = self.delete_profile(pid)
            last = r
            if r.get("code") == 0:
                time.sleep(0.5)
                ids = {str(p.get("profile_id") or p.get("user_id"))
                       for p in self.list_profiles()}
                if pid not in ids:
                    return True, "ok"
                self.stop_profile(pid)
            else:
                msg = str(r.get("msg", ""))
                if ("running" in msg.lower() or "used" in msg.lower()
                        or "AggregateError" in msg):
                    self.stop_profile(pid)
            time.sleep(2 + i * 2)
        return False, str(last)

    def delete_proxy(self, proxy_id: str) -> dict:
        return self.retry("/api/v2/proxy-list/delete", "POST",
                          {"proxy_id": [proxy_id]})

    def delete_proxy_confirmed(self, proxy_id: str,
                               tries: int = 4) -> tuple[bool, str]:
        last = None
        for i in range(tries):
            r = self.delete_proxy(proxy_id)
            last = r
            if r.get("code") == 0:
                return True, "ok"
            time.sleep(2 + i * 2)
        return False, str(last)

    def list_kernels(self, kernel_type: str = "Chrome") -> list[dict]:
        r = self.retry(
            f"/api/v2/browser-profile/kernels?kernel_type={kernel_type}")
        return (r.get("data") or {}).get("list") or []

    def downloaded_kernels(self) -> list[int]:
        return sorted({
            int(x["kernel"]) for x in self.list_kernels("Chrome")
            if x.get("is_downloaded")
        })

    def download_kernel(self, version: int) -> dict:
        return self.retry("/api/v2/browser-profile/download-kernel", "POST",
                          {"kernel_type": "Chrome",
                           "kernel_version": str(version)})
