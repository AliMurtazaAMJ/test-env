from __future__ import annotations

import json
import threading
from typing import Literal, Optional

from pydantic import BaseModel, Field

from paths import CONFIG
from runtime import atomic_write, read_json


class ApiCfg(BaseModel):
    base: str = "http://127.0.0.1:50325"
    key: str = ""
    ws_host: Optional[str] = None


class RunnerCfg(BaseModel):
    count: int = 0
    concurrency: int = 3
    max_seconds: int = 300
    proxy_timeout: int = 25
    min_ads: int = 6
    fb_retries: int = 2
    max_profile_failures: int = 10
    max_proxy_rejects: int = 50
    keep_on_failure: bool = False
    no_reconcile: bool = False
    manual_detect_seconds: int = 5
    manual_min_lifetime: int = 15
    manual_grace_seconds: int = 30
    session_min_seconds: int = 120
    session_max_seconds: int = 300
    read_pause_chance: float = 0.22
    read_pause_min: float = 3.0
    read_pause_max: float = 12.0
    ad_stare_chance: float = 0.30
    ad_stare_min: float = 6.0
    ad_stare_max: float = 16.0
    run_id: str = ""
    kernel_versions: str = "157,156,155,154"
    kernel_timeout: int = 900


ALL_HOVER_KEYS = ("display-top", "display-mid", "display-bottom",
                   "anchor", "auto", "download")
DEFAULT_HOVER_KEYS = ",".join(ALL_HOVER_KEYS)
DEFAULT_HUB_URL = "https://sites.google.com/view/mymonetag/home"

DEFAULT_TARGETS = {
    "aboveinsider": {
        "fb_url": "https://www.facebook.com/people/Mr-hehe/61594304791316/",
        "url": "https://insurance.aboveinsider.com/get-free-insurance/",
        "site_host": "insurance.aboveinsider.com",
        "link_text": None,
        "hover_keys": DEFAULT_HOVER_KEYS,
        "slow_scroll": False,
        "min_seconds": 0,
        "max_seconds": 300,
    },
    "charmblessings": {
        "fb_url": "https://www.facebook.com/charmblessings",
        "url": "https://charmblessings.com/happy-birthday-wishes/",
        "site_host": "charmblessings.com",
        "link_text": None,
        "hover_keys": "anchor",
        "slow_scroll": True,
        "min_seconds": 180,
        "max_seconds": 300,
    },
}


class TargetCfg(BaseModel):
    fb_url: str = ""
    url: str = ""
    site_host: str = ""
    link_text: Optional[str] = None
    hover_keys: str = DEFAULT_HOVER_KEYS
    slow_scroll: bool = False
    min_seconds: int = 0
    max_seconds: int = 300


class QaCfg(BaseModel):
    target: str = "aboveinsider"
    targets: dict[str, TargetCfg] = Field(
        default_factory=lambda: {k: TargetCfg(**v)
                                 for k, v in DEFAULT_TARGETS.items()})
    entry: Literal["hub", "facebook", "direct"] = "hub"
    hub_url: str = DEFAULT_HUB_URL
    url: Optional[str] = None
    fb_url: Optional[str] = None
    site_host: Optional[str] = None
    link_text: Optional[str] = None
    hover_keys: Optional[str] = None
    slow_scroll: Optional[bool] = None
    min_seconds: Optional[int] = None
    max_seconds: Optional[int] = None
    hover_min: Optional[float] = None
    hover_max: Optional[float] = None
    allow_no_proxy: bool = False


class UiCfg(BaseModel):
    refresh_seconds: int = 5


class ConfigModel(BaseModel):
    api: ApiCfg = Field(default_factory=ApiCfg)
    runner: RunnerCfg = Field(default_factory=RunnerCfg)
    qa: QaCfg = Field(default_factory=QaCfg)
    ui: UiCfg = Field(default_factory=UiCfg)


def model_dump(model: BaseModel) -> dict:
    return model.model_dump() if hasattr(model, "model_dump") else model.dict()


def resolve_target(cfg: dict) -> dict:
    qa = cfg.get("qa") or {}
    targets = qa.get("targets") or DEFAULT_TARGETS
    name = str(qa.get("target") or "aboveinsider")
    raw = targets.get(name) or DEFAULT_TARGETS.get(name) \
        or DEFAULT_TARGETS["aboveinsider"]
    tgt = dict(raw)
    for key in ("url", "fb_url", "site_host", "link_text", "hover_keys",
                "slow_scroll", "min_seconds", "max_seconds"):
        value = qa.get(key)
        if value not in (None, ""):
            tgt[key] = value
    tgt["name"] = name
    return tgt


DEFAULT_CONFIG = model_dump(ConfigModel())

_config_lock = threading.RLock()
_config: dict = {}


def deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config() -> dict:
    raw = read_json(CONFIG)
    try:
        return model_dump(ConfigModel(**deep_merge(DEFAULT_CONFIG, raw)))
    except Exception as exc:
        print(f"[server] invalid config ({exc}); using defaults", flush=True)
        return model_dump(ConfigModel())


def save_config(cfg: dict) -> None:
    atomic_write(CONFIG, cfg)


def get_config() -> dict:
    with _config_lock:
        return json.loads(json.dumps(_config))


def set_config(cfg: dict) -> None:
    global _config
    with _config_lock:
        _config = cfg
        save_config(cfg)


def public_config(cfg: dict) -> dict:
    out = json.loads(json.dumps(cfg))
    api = out.setdefault("api", {})
    key = str(api.pop("key", "") or "")
    api["key_set"] = bool(key)
    api["key_hint"] = ("..." + key[-4:]) if key else ""
    return out
