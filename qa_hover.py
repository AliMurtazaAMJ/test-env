#!/usr/bin/env python3
"""QA ad-hover driver for the configured landing page.

Drives a real, trusted pointer through CDP (Playwright attached to AdsPower's
`ws.puppeteer`).  No page-JS event injection, no CSS tricks, and the OS cursor
is never moved: CDP injects WebInputEvents at the browser input pipeline, so the
page sees isTrusted mouse/pointer events while the physical cursor stays put.

Behaviour
  * entry: opens the hub page (or Facebook), then clicks the link whose
    decoded path matches --url exactly (default); if the link is not on the
    page yet, it scrolls, then refreshes and retries. --entry direct loads
    --url instead.
  * refuses to launch a profile that has no proxy unless --allow-no-proxy
  * --hover-keys limits which units are touched (default all six); with only
    `anchor` the display/auto/download flows are skipped entirely
  * --slow-scroll + --min-seconds keep scrolling slowly until the session
    budget is spent (e.g. 180-300s)
  * every hover targets the ad container's *visible-area center* and wanders
    only inside a 30px radius around it (mean-reverting tremor, not a perfect
    circle), for 6-8s
  * display slots (top/mid/bottom): hover each once when filled + >=50% visible
  * top anchor: hover once on first visibility
  * auto rewarded ad: wait 5s after it opens, hover it, then wait for the reward
    grant and human-click the ad's own #dismiss-button to clear the overlay
  * download rewarded: human-click #reward-watch-btn, wait for its ad, wait 5s,
    then hover it
  * every hover detects whether an ad-network URL resolved (request finished),
    then waits 1-2s
  * scrolls top->bottom with human wheel deltas, jitter and micro-pauses
  * console report only
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import unquote, urlparse

from playwright.async_api import async_playwright

from ads_api import AdsApi

DEFAULT_URL = "https://insurance.aboveinsider.com/get-free-insurance/"
DEFAULT_API = os.environ.get("ADSPOWER_API_BASE",
                             "http://127.0.0.1:50325")
DEFAULT_KEY = os.environ.get("ADSPOWER_API_KEY", "")

DISPLAY_SLOTS = [
    ("display-top", "#div-gpt-ad-display_ad_top", "display_ad_top"),
    ("display-mid", "#div-gpt-ad-display_ad_mid", "display_ad_mid"),
    ("display-bottom", "#div-gpt-ad-display_ad_bottom", "display_ad_bottom"),
]
ANCHOR_SEL = '[id*="Bottom_Anchor_Ad"]'
ANCHOR_HINT = "Bottom_Anchor_Ad"
AUTO_SEL = '[id*="in_article_video_test"]'
AUTO_HINT = "in_article_video_test"
DOWNLOAD_SEL = '[id*="test_ads_by_AMJ"]'
DOWNLOAD_HINT = "test_ads_by_AMJ"

HOVER_MIN = 8.0
HOVER_MAX = 14.0
HOVER_RADIUS = 30.0
REWARD_OPEN_WAIT = 5.0
RESOLVE_TIMEOUT = 2.5
POST_RESOLVE_MIN = 1.0
POST_RESOLVE_MAX = 2.0

AD_HOSTS = ("doubleclick.net", "googlesyndication.com", "googleadservices.com",
            "2mdn.net", "googletagservices.com", "adservice.google.com")
AD_PATHS = ("/pagead/", "/interaction", "/gen_204", "/pcs/activeview", "/bg/")

FB_URL = "https://www.facebook.com/people/Mr-hehe/61594304791316/"
HUB_URL = "https://sites.google.com/view/mymonetag/home"
SITE_HOST = "insurance.aboveinsider.com"

# ---------------------------------------------------------------- JS snippets
FB_VIS_JS = """
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 8 && r.height > 8 && r.bottom > 0 && r.top < innerHeight
      && r.right > 0 && r.left < innerWidth
      && s.visibility !== 'hidden' && s.display !== 'none'
      && parseFloat(s.opacity || '1') > 0.05;
  };
"""

MODAL_JS = """
() => {
""" + FB_VIS_JS + """
  const vw = innerWidth, vh = innerHeight;
  const pws = [...document.querySelectorAll('input[type="password"]')].filter(vis);
  let best = null;
  for (const pw of pws) {
    let el = pw;
    for (let i = 0; i < 12 && el; i++) {
      const r = el.getBoundingClientRect();
      if (r.width > 300 && r.height > 250
          && r.width < vw * 0.95 && r.height < vh * 0.95) {
        const area = r.width * r.height;
        if (!best || area > best.area) {
          best = {kind:'login', x:r.x, y:r.y, w:r.width, h:r.height, area};
        }
      }
      el = el.parentElement;
    }
  }
  if (best) return best;
  const nodes = [...document.querySelectorAll('div,section,aside')].filter(vis);
  for (const e of nodes) {
    const t = (e.innerText || '').toLowerCase();
    if (t.includes('cookie') && (t.includes('allow') || t.includes('accept')
        || t.includes('decline') || t.includes('essential'))) {
      const r = e.getBoundingClientRect();
      if (r.width > 200 && r.height > 40) {
        return {kind:'cookie', x:r.x, y:r.y, w:r.width, h:r.height,
                text:t.slice(0,160)};
      }
    }
  }
  return null;
}
"""

CLOSE_JS = """
(rect) => {
""" + FB_VIS_JS + """
  const cands = [];
  document.querySelectorAll('[role="button"],[aria-label]').forEach(el => {
    if (!vis(el)) return;
    const r = el.getBoundingClientRect();
    if (r.width > 70 || r.height > 70) return;
    const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
    const tl = Math.hypot(cx - rect.x, cy - rect.y);
    const tr = Math.hypot(cx - (rect.x + rect.w), cy - rect.y);
    const top = Math.min(tl, tr);
    if (top > 90) return;
    cands.push({top, x:cx, y:cy,
      label:(el.getAttribute('aria-label')||el.innerText||'').trim().slice(0,40)});
  });
  cands.sort((a,b) => a.top - b.top);
  return cands[0] || null;
}
"""

FIND_LINK_JS = """
(opts) => {
""" + FB_VIS_JS + """
  const host = String((opts && opts.host) || '').toLowerCase();
  const path = (opts && opts.path) || '';
  const want = String((opts && opts.text) || '').toLowerCase().trim();
  const norm = (p) => {
    p = (p || '').replace(/\\/+$/, '');
    try { p = decodeURIComponent(p); } catch (e) {}
    return p || '/';
  };
  const dec = (u) => {
    try {
      const x = new URL(u, location.href);
      if (/(^|\\.)facebook\\.com$/.test(x.hostname) && x.pathname.includes('/l.php')) {
        const t = x.searchParams.get('u');
        if (t) return decodeURIComponent(t);
      }
      if (/(^|\\.)google\\.com$/.test(x.hostname) && x.pathname === '/url') {
        const t = x.searchParams.get('q') || x.searchParams.get('url');
        if (t) return decodeURIComponent(t);
      }
      return x.href;
    } catch (e) { return u; }
  };
  const out = [];
  const wp = norm(path);
  document.querySelectorAll('a[href]').forEach(a => {
    const raw = a.href || '';
    const real = dec(raw);
    const txt = (a.innerText || a.textContent || '').trim();
    let score = 0, pathScore = 0, hostOk = false;
    try {
      const u = new URL(real);
      hostOk = !!host && (u.hostname === host
                          || u.hostname.endsWith('.' + host));
      if (hostOk) score = 3;
      if (hostOk && path) {
        const up = norm(u.pathname);
        if (up === wp) pathScore = 5;
        else if (up.startsWith(wp + '/')) pathScore = 4;
      }
    } catch (e) {}
    if (want) {
      const tl = txt.toLowerCase();
      if (tl === want || tl.includes(want)) pathScore = Math.max(pathScore, 4);
      else if (hostOk && txt.toLowerCase().includes(host))
        pathScore = Math.max(pathScore, 2);
    }
    score = Math.max(score, pathScore);
    if (!score && !path) {
      if (txt.toLowerCase().includes(host)) score = 2;
      if (txt.toLowerCase() === 'website') score = 1;
    }
    if (score > 0) {
      const r = a.getBoundingClientRect();
      out.push({score, href:real, raw, text:txt.slice(0,100),
        target:a.getAttribute('target')||'',
        visible:vis(a),
        inView: r.bottom>0 && r.top<innerHeight && r.right>0 && r.left<innerWidth,
        x:r.x+r.width/2, y:r.y+r.height/2, w:r.width, h:r.height});
    }
  });
  out.sort((a,b) => (b.score-a.score) || (b.inView-a.inView) || (b.visible-a.visible));
  return out;
}
"""

CONTINUE_JS = """
() => {
""" + FB_VIS_JS + """
  const cands = [...document.querySelectorAll('button,a,[role="button"]')].filter(vis);
  for (const el of cands) {
    const t = (el.innerText||'').trim().toLowerCase();
    if (/^(continue|proceed|leave facebook|go to website|continue to site|visit site)$/.test(t)) {
      const r = el.getBoundingClientRect();
      return {x:r.x+r.width/2, y:r.y+r.height/2, label:t};
    }
  }
  return null;
}
"""

MARKER_JS = """
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  const vw = window.innerWidth, vh = window.innerHeight;
  const ix = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0));
  const iy = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
  const area = Math.max(1, r.width * r.height);
  return {
    status: el.getAttribute('data-ad-status'),
    size: el.getAttribute('data-ad-size'),
    disabled: !!el.disabled,
    x: r.x, y: r.y, w: r.width, h: r.height,
    ratio: (ix * iy) / area,
    visible: r.width > 0 && r.height > 0
  };
}
"""

RECT_JS = """
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  const vw = window.innerWidth, vh = window.innerHeight;
  const ix = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0));
  const iy = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
  const area = Math.max(1, r.width * r.height);
  return {x:r.x, y:r.y, w:r.width, h:r.height, ratio:(ix*iy)/area,
          visible:r.width>0 && r.height>0};
}
"""

READ_BLOCK_JS = """
() => {
  const vw = innerWidth, vh = innerHeight;
  const out = [];
  const nodes = document.querySelectorAll(
    'article p, article li, main p, main li, p, li, h2, h3');
  for (const el of nodes) {
    const text = (el.innerText || el.textContent || '').trim();
    if (text.length < 80) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 120 || r.height < 20) continue;
    const ix = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0));
    const iy = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
    const ratio = (ix * iy) / Math.max(1, r.width * r.height);
    if (ratio < 0.4) continue;
    out.push({x:r.left + r.width / 2, y:r.top + r.height / 2,
              ratio:ratio, len:text.length});
  }
  out.sort((a, b) => (b.ratio - a.ratio) || (b.len - a.len));
  return out.slice(0, 8);
}
"""

AD_BOX_JS = """
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  let box = el;
  const f = el.querySelector('iframe[id^="google_ads_iframe"], iframe[name^="google_ads_iframe"]');
  if (f) {
    const fr = f.getBoundingClientRect();
    if (fr.width > 1 && fr.height > 1) box = f;
  }
  const r = box.getBoundingClientRect();
  const vw = window.innerWidth, vh = window.innerHeight;
  const l = Math.max(0, r.left), t = Math.max(0, r.top);
  const rr = Math.min(vw, r.right), bb = Math.min(vh, r.bottom);
  const w = Math.max(0, rr - l), h = Math.max(0, bb - t);
  return {
    status: el.getAttribute('data-ad-status'),
    size: el.getAttribute('data-ad-size'),
    x:r.x, y:r.y, w:r.width, h:r.height,
    vx:l, vy:t, vw:w, vh:h, cx:l + w/2, cy:t + h/2,
    ratio:(w*h)/Math.max(1, r.width*r.height),
    visible:r.width>0 && r.height>0
  };
}
"""

IFRAME_RECT_JS = """
(sub) => {
  const f = Array.from(document.querySelectorAll('iframe')).find(el =>
    ((el.name || '') + ' ' + (el.id || '')).includes(sub));
  if (!f) return null;
  const r = f.getBoundingClientRect();
  const vw = window.innerWidth, vh = window.innerHeight;
  const ix = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0));
  const iy = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
  const area = Math.max(1, r.width * r.height);
  return {x:r.x, y:r.y, w:r.width, h:r.height, ratio:(ix*iy)/area,
          visible:r.width>0 && r.height>0, name:(f.name||'').slice(0,80),
          id:(f.id||'').slice(0,80)};
}
"""

CLOSE_STATE_JS = """
() => {
  const m = document.getElementById('auto-reward-modal');
  const b = document.getElementById('auto-reward-close');
  if (!m || !b) return null;
  const r = b.getBoundingClientRect();
  return {
    modalHidden: !!m.hidden,
    visible: b.getAttribute('data-visible'),
    obscured: b.getAttribute('data-obscured'),
    disabled: !!b.disabled,
    x: r.x, y: r.y, w: r.width, h: r.height
  };
}
"""

AUTO_STATE_JS = """
() => {
  const ins = document.querySelector('ins[id*="in_article_video_test"]');
  const r = ins ? ins.getBoundingClientRect() : null;
  const b = document.body;
  return {
    ins: r ? {x:r.x, y:r.y, w:r.width, h:r.height} : null,
    modal: b ? b.dataset.autoRewardModal : null,
    reward: b ? b.dataset.autoRewardReward : null,
    closeVisible: b ? b.dataset.autoRewardCloseVisible : null,
    closeObscured: b ? b.dataset.autoRewardCloseObscured : null,
    lastAction: b ? b.dataset.autoRewardLastAction : null,
    vw: window.innerWidth, vh: window.innerHeight
  };
}
"""

HIT_CLOSE_JS = """
(x, y) => {
  const e = document.elementFromPoint(x, y);
  if (!e) return false;
  return !!(e.id === 'auto-reward-close' || e.closest('#auto-reward-close'));
}
"""

SCROLL_JS = """
() => {
  const s = document.scrollingElement || document.documentElement;
  return {y: window.scrollY, h: s.scrollHeight, vh: window.innerHeight,
          vw: window.innerWidth};
}
"""

PAGE_STATE_JS = """
() => {
  const b = document.body;
  const markers = Array.from(document.querySelectorAll('[data-ad-status]'))
    .map(e => e.getAttribute('data-ad-status'));
  return {page: b ? b.getAttribute('data-page-state') : null, markers};
}
"""

MOUSE_PROBE_JS = """
() => {
  window.__qa_mouse = [];
  const h = (e) => {
    let ce = [];
    try { ce = e.getCoalescedEvents ? e.getCoalescedEvents() : []; } catch (_) {}
    let sc = null;
    try { sc = e.sourceCapabilities ? e.sourceCapabilities.firesTouchEvents : null; } catch (_) {}
    window.__qa_mouse.push({
      type: e.type, isTrusted: e.isTrusted,
      movementX: e.movementX, movementY: e.movementY,
      screenX: e.screenX, screenY: e.screenY,
      clientX: e.clientX, clientY: e.clientY,
      pointerType: e.pointerType || null, coalesced: ce.length, sourceCaps: sc
    });
    if (window.__qa_mouse.length > 80) window.__qa_mouse.shift();
  };
  window.__qa_h = h;
  document.addEventListener('mousemove', h, true);
  document.addEventListener('pointermove', h, true);
}
"""

MOUSE_PROBE_REMOVE_JS = """
() => {
  if (window.__qa_h) {
    document.removeEventListener('mousemove', window.__qa_h, true);
    document.removeEventListener('pointermove', window.__qa_h, true);
    delete window.__qa_h;
  }
  const out = window.__qa_mouse || [];
  delete window.__qa_mouse;
  return out;
}
"""


# ------------------------------------------------------------------- net log
class NetLog:
    def __init__(self, page):
        self.events = []
        self._n = 0
        page.on("request", self._on_req)
        page.on("response", self._on_resp)
        page.on("requestfinished", self._on_done)
        page.on("requestfailed", self._on_fail)

    def _on_req(self, req):
        try:
            fr = req.frame
            furl = fr.url if fr else ""
            fname = fr.name if fr else ""
        except Exception:  # noqa: BLE001
            furl = fname = ""
        self._n += 1
        self.events.append({
            "id": self._n, "req": req, "t": time.monotonic(),
            "url": req.url, "method": req.method,
            "type": req.resource_type,
            "frame_url": furl, "frame_name": fname,
            "status": None, "finished": False, "failed": False,
        })

    def _find(self, req):
        for e in reversed(self.events):
            if e["req"] is req:
                return e
        for e in reversed(self.events):
            if e["url"] == req.url and e["status"] is None:
                return e
        return None

    def _on_resp(self, resp):
        e = self._find(resp.request)
        if e:
            try:
                e["status"] = resp.status
            except Exception:  # noqa: BLE001
                pass

    def _on_done(self, req):
        e = self._find(req)
        if e:
            e["finished"] = True

    def _on_fail(self, req):
        e = self._find(req)
        if e:
            e["failed"] = True

    def mark(self):
        return time.monotonic()

    def candidates(self, t0, frame_hint=None):
        out = []
        for e in self.events:
            if e["t"] < t0:
                continue
            u = e["url"].lower()
            if not (any(h in u for h in AD_HOSTS)
                    or any(p in u for p in AD_PATHS)):
                continue
            pref = 0
            if frame_hint:
                fh = frame_hint.lower()
                in_frame = (fh in (e["frame_url"] or "").lower()
                            or fh in (e["frame_name"] or "").lower())
                pref = 0 if in_frame else 1
            out.append((pref, e))
        out.sort(key=lambda x: (x[0], x[1]["t"]))
        return [e for _, e in out]

    async def wait_resolution(self, t0, frame_hint=None,
                              timeout=RESOLVE_TIMEOUT):
        end = time.monotonic() + timeout
        found = None
        while time.monotonic() < end:
            c = self.candidates(t0, frame_hint)
            if c:
                found = c[0]
                break
            await asyncio.sleep(0.15)
        if not found:
            return None
        end2 = time.monotonic() + 3.0
        while time.monotonic() < end2:
            if (found["finished"] or found["failed"]
                    or found["status"] is not None):
                break
            await asyncio.sleep(0.1)
        return found


# ------------------------------------------------------------------ API calls
def profile_proxy_config(api: AdsApi, pid: str):
    for item in api.list_profiles():
        if item.get("profile_id") == pid:
            return item.get("user_proxy_config") or {}
    return None


def assert_proxy_or_die(api: AdsApi, pid: str):
    cfg = profile_proxy_config(api, pid)
    if cfg is None:
        raise SystemExit(f"profile {pid} not found; refusing to start")
    soft = str(cfg.get("proxy_soft") or "").lower()
    ptype = str(cfg.get("proxy_type") or "").lower()
    host = str(cfg.get("proxy_host") or "").strip()
    if soft == "no_proxy" or ptype == "no_proxy" or not host:
        raise SystemExit(f"profile {pid} has NO proxy configured; refusing to open")
    return cfg


# --------------------------------------------------------------- human input
class Human:
    def __init__(self, page, rng: random.Random):
        self.page = page
        self.rng = rng
        self.x = None
        self.y = None
        self.started = False

    async def _raw(self, x, y):
        await self.page.mouse.move(x, y)
        self.x, self.y = x, y

    async def ensure(self):
        if self.started:
            return
        try:
            dims = await self.page.evaluate("()=>[innerWidth,innerHeight]")
            vw, vh = int(dims[0]), int(dims[1])
        except Exception:  # noqa: BLE001
            vw, vh = 1920, 961
        vw, vh = max(vw, 64), max(vh, 64)
        side = self.rng.choice(("left", "right", "top", "bottom"))
        if side == "left":
            x, y = self.rng.uniform(1, 3), self.rng.uniform(0.2 * vh, 0.8 * vh)
        elif side == "right":
            x, y = vw - self.rng.uniform(1, 3), self.rng.uniform(0.2 * vh, 0.8 * vh)
        elif side == "top":
            x, y = self.rng.uniform(0.2 * vw, 0.8 * vw), self.rng.uniform(1, 3)
        else:
            x, y = self.rng.uniform(0.2 * vw, 0.8 * vw), vh - self.rng.uniform(1, 3)
        await self._raw(x, y)
        self.started = True

    async def move(self, tx, ty, steps=None):
        await self.ensure()
        x0, y0 = self.x, self.y
        dx, dy = tx - x0, ty - y0
        dist = math.hypot(dx, dy)
        if dist < 1.0:
            await self._raw(tx, ty)
            return
        free = steps is None
        n = steps or max(14, min(64, int(dist / self.rng.uniform(9, 15))))
        duration = None
        if free:
            duration = max(0.25, min(1.15, dist / self.rng.uniform(650, 1250)))
        gx, gy = tx, ty
        if free and dist > 220 and self.rng.random() < 0.35:
            ux, uy = dx / dist, dy / dist
            over = self.rng.uniform(6, 22)
            gx, gy = tx + ux * over, ty + uy * over
        ddx, ddy = gx - x0, gy - y0
        ddist = max(1e-6, math.hypot(ddx, ddy))
        px, py = -ddy / ddist, ddx / ddist
        o1 = self.rng.uniform(-0.18, 0.18) * ddist
        o2 = self.rng.uniform(-0.18, 0.18) * ddist
        c1x, c1y = x0 + ddx * 0.30 + px * o1, y0 + ddy * 0.30 + py * o1
        c2x, c2y = x0 + ddx * 0.70 + px * o2, y0 + ddy * 0.70 + py * o2
        for i in range(1, n + 1):
            t = i / n
            te = t * t * (3 - 2 * t)
            bx = ((1 - te) ** 3 * x0 + 3 * (1 - te) ** 2 * te * c1x
                  + 3 * (1 - te) * te ** 2 * c2x + te ** 3 * gx)
            by = ((1 - te) ** 3 * y0 + 3 * (1 - te) ** 2 * te * c1y
                  + 3 * (1 - te) * te ** 2 * c2y + te ** 3 * gy)
            j = (1 - t) * self.rng.uniform(-1.6, 1.6)
            await self._raw(bx + j, by + j * 0.6)
            if duration is not None:
                dt = duration / n * self.rng.uniform(0.72, 1.28)
            else:
                dt = self.rng.uniform(0.008, 0.022)
            if self.rng.random() < 0.06:
                dt += self.rng.uniform(0.03, 0.09)
            await asyncio.sleep(dt)
        if (gx, gy) != (tx, ty):
            await asyncio.sleep(self.rng.uniform(0.05, 0.14))
            await self.move(tx, ty, steps=self.rng.randint(3, 6))
            return
        for _ in range(self.rng.randint(2, 4)):
            await self._raw(tx + self.rng.uniform(-0.6, 0.6),
                            ty + self.rng.uniform(-0.6, 0.6))
            await asyncio.sleep(self.rng.uniform(0.01, 0.03))
        await self._raw(tx, ty)

    async def dwell(self, seconds):
        await self.ensure()
        ax, ay = self.x, self.y
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            await asyncio.sleep(self.rng.uniform(0.25, 0.7))
            await self._raw(ax + self.rng.uniform(-2.0, 2.0),
                            ay + self.rng.uniform(-2.0, 2.0))
        await self._raw(ax, ay)

    async def drift(self, seconds=0.4):
        await self.ensure()
        ax, ay = self.x, self.y
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            await self._raw(ax + self.rng.uniform(-2.5, 2.5),
                            ay + self.rng.uniform(-2.5, 2.5))
            await asyncio.sleep(self.rng.uniform(0.1, 0.28))
        await self._raw(ax, ay)

    async def click(self):
        ax, ay = self.x, self.y
        await self._raw(ax + self.rng.uniform(-1.2, 1.2),
                        ay + self.rng.uniform(-1.2, 1.2))
        await asyncio.sleep(self.rng.uniform(0.05, 0.14))
        await self.page.mouse.down()
        await asyncio.sleep(self.rng.uniform(0.06, 0.16))
        await self.page.mouse.up()
        await asyncio.sleep(self.rng.uniform(0.03, 0.09))
        await self._raw(ax, ay)

    async def scroll(self, dy):
        remaining = dy
        while abs(remaining) > 1:
            step = (remaining if abs(remaining) <= 120
                    else (1 if remaining > 0 else -1) * self.rng.randint(80, 120))
            await self.page.mouse.wheel(0, step)
            remaining -= step
            await asyncio.sleep(self.rng.uniform(0.02, 0.08))


# ------------------------------------------------------------------- helpers
def clamp_point(x, y, vw, vh, margin=4):
    return (min(max(x, margin), vw - margin),
            min(max(y, margin), vh - margin))


def pick_dwell(rng, lo, hi):
    return rng.triangular(lo, hi, (lo + hi) / 2)


async def wait_page_ready(page, timeout=35):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            st = await page.evaluate(PAGE_STATE_JS)
        except Exception:  # noqa: BLE001
            st = None
        if st and st.get("page") not in (None, "loading"):
            if st.get("markers") and any(m != "loading" for m in st["markers"]):
                return True
        await asyncio.sleep(0.5)
    return False


async def hover_circle(page, human, rng, box, seconds, report, key,
                       net=None, frame_hint=None, debug=False, log=None):
    cx, cy = box["cx"], box["cy"]
    vx, vy, vw, vh = box["vx"], box["vy"], box["vw"], box["vh"]
    if vw < 8 or vh < 8:
        return None
    ox = rng.uniform(-6, 6)
    oy = rng.uniform(-6, 6)
    ccx = min(max(cx + ox, vx + 2), vx + vw - 2)
    ccy = min(max(cy + oy, vy + 2), vy + vh - 2)
    await human.move(ccx, ccy)
    off = math.hypot(ccx - cx, ccy - cy)
    radius = min(HOVER_RADIUS - 2.0 - off,
                 max(4.0, min(vw, vh) / 2 - 2.0))
    t0 = net.mark() if net else None
    end = time.monotonic() + seconds
    px, py = ccx, ccy
    theta = rng.uniform(1.2, 2.6)
    sigma = rng.uniform(8.0, 16.0)
    bias_a = rng.uniform(0, 2 * math.pi)
    bias_m = rng.uniform(0.08, 0.30)
    next_bias = time.monotonic() + rng.uniform(1.5, 3.5)
    maxr = 0.0
    last = time.monotonic()
    next_pause = time.monotonic() + rng.uniform(1.2, 2.6)
    while time.monotonic() < end:
        now = time.monotonic()
        dt = max(0.02, min(0.25, now - last))
        last = now
        if now >= next_bias:
            bias_a = rng.uniform(0, 2 * math.pi)
            bias_m = rng.uniform(0.08, 0.30)
            next_bias = now + rng.uniform(1.5, 3.5)
        bx = bias_m * radius * math.cos(bias_a)
        by = bias_m * radius * math.sin(bias_a)
        px += (bx - theta * (px - ccx)) * dt + sigma * math.sqrt(dt) * rng.gauss(0, 1)
        py += (by - theta * (py - ccy)) * dt + sigma * math.sqrt(dt) * rng.gauss(0, 1)
        dx, dy = px - ccx, py - ccy
        d = math.hypot(dx, dy)
        if d > radius:
            px, py = ccx + dx * radius / d, ccy + dy * radius / d
        px = min(max(px, vx + 2), vx + vw - 2)
        py = min(max(py, vy + 2), vy + vh - 2)
        await human.move(px, py, steps=rng.randint(3, 8))
        maxr = max(maxr, math.hypot(px - cx, py - cy))
        await asyncio.sleep(rng.uniform(0.04, 0.09))
        if time.monotonic() >= next_pause:
            await asyncio.sleep(rng.uniform(0.2, 0.8))
            next_pause = time.monotonic() + rng.uniform(1.2, 2.8)

    resolved = None
    url = None
    status = None
    post = 0.0
    if net and t0 is not None:
        found = await net.wait_resolution(t0, frame_hint, timeout=RESOLVE_TIMEOUT)
        if found:
            url = found["url"]
            status = found["status"]
            resolved = not found["failed"]
        else:
            resolved = False
        post = rng.uniform(POST_RESOLVE_MIN, POST_RESOLVE_MAX)
        await asyncio.sleep(post)
    if debug and net and t0 is not None and log:
        for e in net.events:
            if e["t"] >= t0:
                log(f"  net {e['type']:>8} {str(e['status']):>4} "
                    f"{e['url'][:120]}")
    report[key] = {
        "hovered": True,
        "mode": "hover",
        "center": [round(ccx, 1), round(ccy, 1)],
        "radius_max": round(maxr, 1),
        "dwell": round(seconds, 2),
        "resolved": resolved,
        "url": (url[:180] if url else None),
        "status": status,
        "post_wait": round(post, 2),
        "at": time.strftime("%H:%M:%S"),
    }
    return resolved


async def reading_pause(page, human, rng, seconds, log=None):
    """Stop and look at visible page text like a person reading."""
    try:
        blocks = await page.evaluate(READ_BLOCK_JS)
    except Exception:  # noqa: BLE001
        blocks = None
    if not blocks:
        return False
    block = rng.choice(blocks[:4])
    await human.move(block["x"], block["y"])
    remain = max(0.5, float(seconds))
    while remain > 0:
        chunk = min(remain, rng.uniform(1.2, 3.2))
        await human.dwell(chunk)
        remain -= chunk
        if remain > 2 and rng.random() < 0.35:
            dy = rng.choice((-1, 1)) * rng.randint(10, 40)
            await human.scroll(dy)
            await human.dwell(rng.uniform(0.6, 1.4))
            remain -= 1.0
    if log:
        log(f"reading pause {seconds:.1f}s (text block {block['len']} chars)")
    return True


async def bring_into_view(page, human, rng, sel, box, vw, vh):
    """Gently scroll a nearby ad toward the middle third of the viewport."""
    if not box or box.get("ratio", 0) >= 0.5:
        return box
    try:
        centre = box["y"] + box["h"] / 2
    except Exception:  # noqa: BLE001
        return box
    if centre < -2 * vh or centre > 3 * vh:
        return box
    for _ in range(3):
        try:
            delta = centre - vh * 0.45
        except Exception:  # noqa: BLE001
            break
        step = int(max(-0.8 * vh, min(0.8 * vh, delta)))
        if abs(step) < 40:
            break
        await human.scroll(step)
        await asyncio.sleep(rng.uniform(0.4, 1.0))
        box = await page.evaluate(AD_BOX_JS, sel)
        if not box or box.get("ratio", 0) >= 0.5:
            break
        centre = box["y"] + box["h"] / 2
    return box


async def stare_at_ad(page, human, rng, box, seconds, report, key, log=None):
    """Hold the pointer inside an ad and watch it with almost no movement."""
    if not box or box["vw"] < 8 or box["vh"] < 8:
        return
    vx, vy, vw, vh = box["vx"], box["vy"], box["vw"], box["vh"]
    points = [
        (box["cx"], box["cy"]),
        (vx + vw * rng.uniform(0.35, 0.65),
         vy + vh * rng.uniform(0.35, 0.65)),
        (vx + vw * rng.uniform(0.30, 0.70),
         vy + vh * rng.uniform(0.30, 0.70)),
    ]
    px, py = points[0]
    await human.move(px, py)
    end = time.monotonic() + max(0.5, float(seconds))
    while time.monotonic() < end:
        chunk = min(end - time.monotonic(), rng.uniform(1.5, 3.5))
        if chunk > 0:
            await human.dwell(chunk)
        if (time.monotonic() < end - 1.0 and rng.random() < 0.35):
            px, py = rng.choice(points[1:])
            await human.move(px, py)
    report[key] = {
        "viewed": True,
        "hovered": False,
        "mode": "view",
        "center": [round(px, 1), round(py, 1)],
        "dwell": round(seconds, 2),
        "ratio": round(box.get("ratio", 0), 2),
        "at": time.strftime("%H:%M:%S"),
    }
    if log:
        log(f"{key}: viewed (stared {seconds:.1f}s)")


async def find_close_point(page, st, vw, vh):
    fracs = (0.15, 0.3, 0.5, 0.7, 0.85)
    for fy in fracs:
        for fx in fracs:
            x = st["x"] + st["w"] * fx
            y = st["y"] + st["h"] * fy
            if 0 <= x < vw and 0 <= y < vh:
                try:
                    if await page.evaluate(HIT_CLOSE_JS, x, y):
                        return x, y
                except Exception:  # noqa: BLE001
                    pass
    return None


async def frame_offset(frame):
    ox = oy = 0.0
    f = frame
    while f.parent_frame is not None:
        try:
            el = await f.frame_element()
            bb = await el.bounding_box()
        except Exception:  # noqa: BLE001
            bb = None
        if bb:
            ox += bb["x"]
            oy += bb["y"]
        f = f.parent_frame
    return ox, oy


async def find_ad_dismiss(page):
    js = """
    () => {
      const e = document.getElementById('dismiss-button')
        || document.getElementById('dismiss-button-element')
        || document.querySelector('[aria-label="Close ad"]');
      if (!e) return null;
      const r = e.getBoundingClientRect();
      if (r.width < 4 || r.height < 4) return null;
      return [r.x + r.width / 2, r.y + r.height / 2];
    }
    """
    for frame in page.frames:
        try:
            res = await frame.evaluate(js)
        except Exception:  # noqa: BLE001
            continue
        if res:
            ox, oy = await frame_offset(frame)
            return ox + res[0], oy + res[1]
    return None


def auto_active(st):
    if not st:
        return False
    if st.get("modal") == "open":
        return True
    ins = st.get("ins")
    vw, vh = st.get("vw", 0), st.get("vh", 0)
    return bool(ins and vw and vh
                and ins["w"] >= vw * 0.8 and ins["h"] >= vh * 0.8)


async def close_ad(page, human, rng, vw, vh, report, log, key):
    pt = await find_ad_dismiss(page)
    if not pt:
        return False
    x, y = clamp_point(pt[0], pt[1], vw, vh)
    await human.move(x, y)
    await human.dwell(rng.uniform(0.25, 0.6))
    await human.click()
    log(f"{key}: clicked ad dismiss at ({x:.0f},{y:.0f})")
    await asyncio.sleep(1.0)
    report[key] = {"clicked": True, "x": round(x, 1), "y": round(y, 1),
                   "at": time.strftime("%H:%M:%S")}
    return True


async def handle_auto_reward(page, human, rng, vw, vh, report, log, args, net):
    st = await page.evaluate(AUTO_STATE_JS)
    if not auto_active(st):
        return False
    log(f"auto-reward: open (modal={st.get('modal')}, "
        f"reward={st.get('reward')}) -> wait {REWARD_OPEN_WAIT:.0f}s")
    opened = time.monotonic()
    while time.monotonic() - opened < REWARD_OPEN_WAIT:
        await asyncio.sleep(0.2)
        st = await page.evaluate(AUTO_STATE_JS)
        if not auto_active(st):
            report["auto-close"] = {"clicked": False,
                                    "reason": "closed-during-open-wait"}
            return True

    box = await page.evaluate(AD_BOX_JS, AUTO_SEL)
    if not box or box["vw"] < 8 or box["vh"] < 8:
        cont = await page.evaluate(RECT_JS, "#auto-reward-modal .content")
        if not cont:
            return False
        box = {
            "cx": cont["x"] + cont["w"] / 2,
            "cy": cont["y"] + cont["h"] * 0.55,
            "vx": max(0, cont["x"]), "vy": max(0, cont["y"]),
            "vw": min(vw, cont["w"]), "vh": min(vh, cont["h"]),
        }
    seconds = pick_dwell(rng, args.hover_min, args.hover_max)
    await hover_circle(page, human, rng, box, seconds, report, "auto-hover",
                       net=net, frame_hint=AUTO_HINT,
                       debug=args.debug_net, log=log)

    log("auto-reward: waiting for reward grant")
    end = time.monotonic() + 12
    granted = False
    st = None
    while time.monotonic() < end:
        st = await page.evaluate(AUTO_STATE_JS)
        if st.get("reward") == "granted":
            granted = True
            break
        if not auto_active(st):
            break
        await asyncio.sleep(0.4)
    report["auto-hover"]["reward"] = ("granted" if granted
                                      else (st or {}).get("reward"))

    log("auto-reward: locating ad dismiss")
    end = time.monotonic() + 6
    pt = None
    while time.monotonic() < end:
        pt = await find_ad_dismiss(page)
        if pt:
            break
        await asyncio.sleep(0.4)

    if pt:
        x, y = clamp_point(pt[0], pt[1], vw, vh)
        await human.move(x, y)
        await human.dwell(rng.uniform(0.25, 0.6))
        await human.click()
        log(f"auto-reward: clicked ad dismiss at ({x:.0f},{y:.0f})")
        end = time.monotonic() + 4
        while time.monotonic() < end:
            st = await page.evaluate(AUTO_STATE_JS)
            if not auto_active(st):
                break
            await asyncio.sleep(0.25)
        report["auto-close"] = {"clicked": True, "target": "ad-dismiss",
                                "closed": not auto_active(st),
                                "x": round(x, 1), "y": round(y, 1),
                                "at": time.strftime("%H:%M:%S")}
        return True

    st = await page.evaluate(CLOSE_STATE_JS)
    if st and not st["modalHidden"]:
        pt = await find_close_point(page, st, vw, vh)
        if pt:
            x, y = clamp_point(pt[0], pt[1], vw, vh)
            await human.move(x, y)
            await human.dwell(rng.uniform(0.25, 0.6))
            await human.click()
            log(f"auto-reward: clicked page close at ({x:.0f},{y:.0f})")
            report["auto-close"] = {"clicked": True, "target": "page-close",
                                    "x": round(x, 1), "y": round(y, 1),
                                    "at": time.strftime("%H:%M:%S")}
            return True

    log("auto-reward: no close control reachable; skipped click")
    report["auto-close"] = {"clicked": False, "reason": "no-control"}
    return True


def enabled_keys(args):
    raw = getattr(args, "hover_keys", None)
    if raw is None or str(raw).strip() == "":
        return {"display-top", "display-mid", "display-bottom",
                "anchor", "auto", "download"}
    return {k.strip() for k in str(raw).split(",") if k.strip()}


async def check_targets(page, human, rng, vw, vh, done, report, log, args, net):
    enabled = enabled_keys(args)
    # auto rewarded ad first (it overlays everything)
    if "auto" in enabled and "auto" not in done:
        st = await page.evaluate(AUTO_STATE_JS)
        if auto_active(st):
            await handle_auto_reward(page, human, rng, vw, vh, report, log,
                                     args, net)
            done.add("auto")

    # display slots
    for name, sel, hint in DISPLAY_SLOTS:
        if name not in enabled or name in done:
            continue
        box = await page.evaluate(AD_BOX_JS, sel)
        if (box and box.get("status") == "filled"
                and box.get("ratio", 0) < 0.5):
            box = await bring_into_view(page, human, rng, sel, box, vw, vh)
        if (box and box.get("status") == "filled"
                and box.get("ratio", 0) >= 0.5
                and box["vw"] >= 8 and box["vh"] >= 8):
            if rng.random() < float(getattr(args, "ad_stare_chance", 0.0)):
                seconds = rng.uniform(float(args.ad_stare_min),
                                      float(args.ad_stare_max))
                await stare_at_ad(page, human, rng, box, seconds, report,
                                  name, log=log)
            else:
                seconds = pick_dwell(rng, args.hover_min, args.hover_max)
                await hover_circle(page, human, rng, box, seconds, report, name,
                                   net=net, frame_hint=hint,
                                   debug=args.debug_net, log=log)
            report[name]["size"] = box.get("size")
            report[name]["ratio"] = round(box.get("ratio", 0), 2)
            done.add(name)
            log(f"{name}: {report[name].get('mode', 'hover')} "
                f"(size={box.get('size')}, "
                f"resolved={report[name].get('resolved')})")

    # top anchor
    if "anchor" in enabled and "anchor" not in done:
        box = await page.evaluate(AD_BOX_JS, ANCHOR_SEL)
        if (box and box["vw"] >= 8 and box["vh"] >= 8
                and box.get("ratio", 0) >= 0.3):
            if rng.random() < float(getattr(args, "ad_stare_chance", 0.0)):
                seconds = rng.uniform(float(args.ad_stare_min),
                                      float(args.ad_stare_max))
                await stare_at_ad(page, human, rng, box, seconds, report,
                                  "anchor", log=log)
            else:
                seconds = pick_dwell(rng, args.hover_min, args.hover_max)
                await hover_circle(page, human, rng, box, seconds, report,
                                   "anchor", net=net, frame_hint=ANCHOR_HINT,
                                   debug=args.debug_net, log=log)
            report["anchor"]["ratio"] = round(box.get("ratio", 0), 2)
            done.add("anchor")
            log(f"anchor: {report['anchor'].get('mode', 'hover')} "
                f"(resolved={report['anchor'].get('resolved')})")

    # download rewarded
    if "download" in enabled and "download" not in done:
        btn = await page.evaluate(MARKER_JS, "#reward-watch-btn")
        if (btn and not btn["disabled"] and btn["visible"]
                and btn.get("ratio", 0) >= 0.5):
            x = btn["x"] + btn["w"] * rng.uniform(0.3, 0.7)
            y = btn["y"] + btn["h"] * rng.uniform(0.3, 0.7)
            x, y = clamp_point(x, y, vw, vh)
            await human.move(x, y)
            await human.dwell(rng.uniform(0.3, 0.8))
            await human.click()
            log(f"download: clicked watch at ({x:.0f},{y:.0f})")
            end = time.monotonic() + 12
            box = None
            while time.monotonic() < end:
                box = await page.evaluate(AD_BOX_JS, DOWNLOAD_SEL)
                if box and box["vw"] >= 8 and box["vh"] >= 8:
                    break
                await asyncio.sleep(0.35)
            if box and box["vw"] >= 8 and box["vh"] >= 8:
                log(f"download: ad open -> wait {REWARD_OPEN_WAIT:.0f}s")
                await asyncio.sleep(REWARD_OPEN_WAIT)
                box = await page.evaluate(AD_BOX_JS, DOWNLOAD_SEL)
                if box and box["vw"] >= 8 and box["vh"] >= 8:
                    seconds = pick_dwell(rng, args.hover_min, args.hover_max)
                    await hover_circle(page, human, rng, box, seconds, report,
                                       "download", net=net,
                                       frame_hint=DOWNLOAD_HINT,
                                       debug=args.debug_net, log=log)
                    report["download"]["clicked"] = True
                    report["download"]["opened_wait"] = REWARD_OPEN_WAIT
                    log(f"download: hovered "
                        f"(resolved={report['download'].get('resolved')})")
                    if "display-bottom" not in done:
                        await close_ad(page, human, rng, vw, vh, report, log,
                                       "download-close")
                else:
                    report["download"] = {"clicked": True, "ad_found": False}
            else:
                report["download"] = {"clicked": True, "ad_found": False}
                log("download: clicked, no ad iframe")
            done.add("download")


# ----------------------------------------------------------- facebook entry
async def dismiss_fb_modals(page, log, attempts=3):
    for _ in range(attempts):
        st = await page.evaluate(MODAL_JS)
        if not st:
            return True
        pt = await page.evaluate(CLOSE_JS, st)
        if pt:
            await page.mouse.move(pt["x"], pt["y"])
            await asyncio.sleep(0.1)
            await page.mouse.click(pt["x"], pt["y"])
            log(f"fb: closed {st['kind']} modal via '{pt['label']}'")
        else:
            await page.keyboard.press("Escape")
            log(f"fb: {st['kind']} modal has no close control; pressed Escape")
            try:
                vw, vh = await page.evaluate("()=>[innerWidth,innerHeight]")
            except Exception:  # noqa: BLE001
                vw, vh = 1920, 961
            if st["x"] > 20:
                bx, by = 8, min(vh - 8, st["y"] + 8)
            elif st["x"] + st["w"] < vw - 20:
                bx, by = vw - 8, min(vh - 8, st["y"] + 8)
            else:
                bx, by = vw - 8, 8
            await page.mouse.click(bx, by)
            log(f"fb: clicked backdrop at ({bx:.0f},{by:.0f})")
        await asyncio.sleep(1.0)
    st = await page.evaluate(MODAL_JS)
    return not st


def norm_path(path):
    path = (path or "/").strip()
    try:
        path = unquote(path)
    except Exception:  # noqa: BLE001
        pass
    path = path.rstrip("/")
    return path or "/"


def expected_target(args):
    host = (args.site_host or "").lower()
    path = ""
    if args.url:
        try:
            u = urlparse(args.url)
        except Exception:  # noqa: BLE001
            u = None
        if u:
            host = host or (u.hostname or "").lower()
            path = norm_path(u.path)
    return host, path


async def find_site_link(page, host, path=None, text=None):
    opts = {"host": host, "path": path or "", "text": text or ""}
    links = await page.evaluate(FIND_LINK_JS, opts)
    if path:
        want = norm_path(path)
        links = [l for l in links
                 if norm_path(urlparse(l["href"]).path) == want]
    in_view = [l for l in links if l["inView"] and l["w"] > 4 and l["h"] > 4]
    if in_view:
        return in_view[0]
    return links[0] if links else None


async def fb_scroll_scan(page, log, args, host, path, text):
    for _ in range(10):
        try:
            await page.mouse.wheel(0, 700)
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.9)
        link = await find_site_link(page, host, path, text)
        if link:
            return link
    return None


async def fb_find_link(page, ctx, log, args):
    host, path = expected_target(args)
    text = getattr(args, "link_text", None) or None
    link = await find_site_link(page, host, path, text)
    if link:
        return link
    log("fb: link not visible, scrolling the page")
    link = await fb_scroll_scan(page, log, args, host, path, text)
    if link:
        return link
    base = (args.fb_url or "").rstrip("/")
    fallbacks = [base + "/about", base + "?sk=about"]
    for url in fallbacks:
        log(f"fb: link not found, trying {url}")
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            log(f"fb: fallback nav failed: {str(exc)[:90]}")
            continue
        await asyncio.sleep(1.5)
        await dismiss_fb_modals(page, log)
        link = await find_site_link(page, host, path, text)
        if link:
            return link
        link = await fb_scroll_scan(page, log, args, host, path, text)
        if link:
            return link
    return None


async def hub_find_link(page, log, args):
    host, path = expected_target(args)
    text = getattr(args, "link_text", None) or None
    link = await find_site_link(page, host, path, text)
    if link:
        return link
    log("hub: link not visible, scrolling the page")
    return await fb_scroll_scan(page, log, args, host, path, text)


def is_site_url(url, host):
    try:
        h = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False
    host = (host or "").lower()
    return bool(host) and (h == host or h.endswith("." + host))


def is_target_url(url, host, path):
    if not is_site_url(url, host):
        return False
    if not path:
        return True
    try:
        got = norm_path(urlparse(url).path)
    except Exception:  # noqa: BLE001
        return False
    return got == norm_path(path)


async def fb_click_link(page, ctx, link, log, args):
    host, path = expected_target(args)
    try:
        vw, vh = await page.evaluate("()=>[innerWidth,innerHeight]")
    except Exception:  # noqa: BLE001
        vw, vh = 1920, 961
    x = min(max(link["x"], 4), vw - 4)
    y = min(max(link["y"], 4), vh - 4)
    before = len(ctx.pages)
    await page.mouse.move(x, y)
    await asyncio.sleep(0.15)
    await page.mouse.click(x, y)
    target = None
    end = time.monotonic() + 15
    while time.monotonic() < end:
        if len(ctx.pages) > before:
            target = ctx.pages[-1]
            log("fb: link opened a new tab")
            break
        try:
            if is_target_url(page.url, host, path):
                target = page
                break
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.25)
    target = target or page
    log(f"fb: clicked website link -> {target.url[:100]}")
    end = time.monotonic() + 25
    while time.monotonic() < end:
        if target is page and len(ctx.pages) > before:
            target = ctx.pages[-1]
            log("fb: late new tab appeared; following it")
        try:
            url = target.url
        except Exception:  # noqa: BLE001
            url = ""
        if is_target_url(url, host, path):
            break
        try:
            cont = await target.evaluate(CONTINUE_JS)
        except Exception:  # noqa: BLE001
            cont = None
        if cont:
            log(f"fb: clicking '{cont['label']}' interstitial")
            await target.mouse.click(cont["x"], cont["y"])
        await asyncio.sleep(0.6)
    try:
        landed = target.url
    except Exception:  # noqa: BLE001
        landed = ""
    if not is_target_url(landed, host, path):
        log(f"fb: did not reach target {host}{path} "
            f"(url={landed[:120]})")
        return target, landed
    if target is not page:
        try:
            await page.close()
            log("fb: closed facebook tab")
        except Exception:  # noqa: BLE001
            pass
    try:
        ref = await target.evaluate("()=>document.referrer")
    except Exception:  # noqa: BLE001
        ref = ""
    log(f"fb: landed {landed[:120]} (referrer={ref[:80]})")
    return target, landed


async def facebook_entry(page, ctx, log, args, click=True):
    log(f"fb: loading {args.fb_url}")
    await page.goto(args.fb_url, wait_until="domcontentloaded", timeout=60000)
    await asyncio.sleep(2.0)
    await dismiss_fb_modals(page, log)
    link = await fb_find_link(page, ctx, log, args)
    if not link:
        log("fb: website link NOT found")
        return page, None, None
    log(f"fb: website link found: text='{link['text']}' "
        f"href={link['href'][:120]} inView={link['inView']}")
    if not click:
        return page, link, None
    target, landed = await fb_click_link(page, ctx, link, log, args)
    return target, link, landed


async def hub_entry(page, ctx, log, args, click=True):
    log(f"hub: loading {args.hub_url}")
    await page.goto(args.hub_url, wait_until="domcontentloaded", timeout=60000)
    await asyncio.sleep(2.0)
    try:
        await page.bring_to_front()
    except Exception:  # noqa: BLE001
        pass
    link = await hub_find_link(page, log, args)
    if not link:
        log("hub: target link NOT found")
        return page, None, None
    log(f"hub: target link found: text='{link['text']}' "
        f"href={link['href'][:120]} inView={link['inView']}")
    if not click:
        return page, link, None
    target, landed = await fb_click_link(page, ctx, link, log, args)
    return target, link, landed


# ---------------------------------------------------------------------- main
def rewrite_ws(ws, host):
    if not ws or not host:
        return ws
    try:
        p = urlparse(ws)
    except Exception:  # noqa: BLE001
        return ws
    if p.hostname in ("127.0.0.1", "localhost", "0.0.0.0", "::1"):
        netloc = f"{host}:{p.port}" if p.port else host
        return p._replace(netloc=netloc).geturl()
    return ws


def start_profile(api: AdsApi, args):
    # More headroom for concurrent starts: the API throttle may queue this
    # call behind several other profiles' requests.
    res = api.start_profile(args.profile_id, timeout=180)
    if not res or res.get("code") != 0:
        raise SystemExit(f"browser start failed: {res}")
    ws = res["data"]["ws"]["puppeteer"]
    return rewrite_ws(ws, getattr(args, "ws_host", None))


def stop_profile(api: AdsApi, args):
    if not args.profile_id:
        return
    api.stop_profile(args.profile_id)


def wait_cdp(ws, timeout=25):
    try:
        p = urlparse(ws)
        host = p.hostname or "127.0.0.1"
        port = p.port
    except Exception:  # noqa: BLE001
        return True
    if not port:
        return True
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(
                    f"http://{host}:{port}/json/version", timeout=2) as r:
                if 200 <= r.status < 300:
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    return False


IP_ECHO_URLS = ("https://ipinfo.io/json",
                "https://api.ipify.org?format=json")
IP_TAB_SELECTORS = ('span[class*="_header__ip_"]',
                    '[class*="_header__ip_wrap_"]')
IP_TAB_JS = """(sel) => {
  const el = document.querySelector(sel);
  return el ? (el.textContent || '').trim() : null;
}"""
PRIVATE_PREFIX = ("0.", "10.", "127.", "169.254.", "192.168.", "100.64.")


def is_public_ip(ip):
    if any(ip.startswith(p) for p in PRIVATE_PREFIX):
        return False
    try:
        parts = [int(x) for x in ip.split(".")]
    except ValueError:
        return False
    if len(parts) != 4 or any(p < 0 or p > 255 for p in parts):
        return False
    if parts[0] == 172 and 16 <= parts[1] <= 31:
        return False
    return True


def write_json(path, data):
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True, default=str)
    os.replace(tmp, path)


def pick_public_ip(data):
    if not isinstance(data, dict):
        return None
    ip = str(data.get("ip") or data.get("query") or "").strip()
    return ip if ip and is_public_ip(ip) else None


async def read_tab_ip(page, log):
    """Read the proxy IP shown in AdsPower's start/IP tab header."""
    for sel in IP_TAB_SELECTORS:
        try:
            txt = await page.evaluate(IP_TAB_JS, sel)
        except Exception:  # noqa: BLE001
            continue
        ip = str(txt or "").strip()
        if is_public_ip(ip):
            try:
                url = (page.url or "")[:50]
            except Exception:  # noqa: BLE001
                url = ""
            log(f"browser ip (tab {url}): {ip}")
            return ip
    return None


async def read_browser_ip(page, ctx, log):
    """Read the browser exit IP from the proxied browser itself.

    AdsPower's start tab renders the exit IP in its header, which is the
    cheapest and most reliable source.  Fallback navigation also runs inside
    the browser.  ``ctx.request`` must never be used here: for a CDP-attached
    context it bypasses the browser proxy and reports the host's own IP.
    """
    pages = []
    try:
        pages = list(ctx.pages)
    except Exception:  # noqa: BLE001
        pages = []
    if page is not None and page not in pages:
        pages.insert(0, page)
    for pg in pages:
        ip = await read_tab_ip(pg, log)
        if ip:
            return ip

    tmp = page
    try:
        tmp = await ctx.new_page()
    except Exception as exc:  # noqa: BLE001
        log(f"browser ip: new tab failed: {type(exc).__name__}: "
            f"{str(exc)[:70]}")
    try:
        for attempt in range(1, 3):
            for url in IP_ECHO_URLS:
                try:
                    await tmp.goto(url, wait_until="domcontentloaded",
                                   timeout=20000)
                    txt = await tmp.evaluate(
                        "() => document.body ? document.body.innerText : ''")
                    ip = pick_public_ip(json.loads(txt))
                    if ip:
                        log(f"browser ip (page {url}): {ip}")
                        return ip
                except Exception as exc:  # noqa: BLE001
                    log(f"browser ip page {url} failed (attempt {attempt}): "
                        f"{type(exc).__name__}: {str(exc)[:70]}")
            await asyncio.sleep(attempt)
    finally:
        if tmp is not None and tmp is not page:
            try:
                await tmp.close()
            except Exception:  # noqa: BLE001
                pass
    return None


async def read_host_ip(ctx, log):
    """Read this machine's own public IP (ctx.request does not use the proxy)."""
    for url in IP_ECHO_URLS:
        try:
            resp = await ctx.request.get(url, timeout=12000)
            if not resp.ok:
                continue
            ip = pick_public_ip(await resp.json())
            if ip:
                log(f"host ip ({url}): {ip}")
                return ip
        except Exception as exc:  # noqa: BLE001
            log(f"host ip via {url} failed: {type(exc).__name__}: "
                f"{str(exc)[:60]}")
    return None


async def run(args, report=None):
    if report is None:
        report = {}
    rng = random.Random(args.seed)

    def log(msg):
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    api = AdsApi(args.api, args.api_key)
    ws = args.ws
    if not ws:
        if not args.profile_id:
            raise SystemExit("need --ws or --profile-id")
        if args.allow_no_proxy:
            cfg = profile_proxy_config(api, args.profile_id) or {}
            log(f"proxy guard bypassed (--allow-no-proxy); "
                f"soft={cfg.get('proxy_soft')}")
        else:
            cfg = assert_proxy_or_die(api, args.profile_id)
            log(f"proxy OK: {cfg.get('proxy_type')} {cfg.get('proxy_host')}:"
                f"{cfg.get('proxy_port')} ({cfg.get('proxy_soft')})")
        log(f"starting profile {args.profile_id}")
        ws = start_profile(api, args)
        args._started = True
        if not wait_cdp(ws):
            log("CDP port not up; restarting profile")
            stop_profile(api, args)
            time.sleep(8)
            ws = start_profile(api, args)
            if not wait_cdp(ws):
                log(f"CDP unreachable at {ws}")
                raise SystemExit(5)
    log(f"connecting CDP: {ws}")

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.connect_over_cdp(ws)
        except Exception as exc:  # noqa: BLE001
            if not getattr(args, "_started", False):
                raise
            log(f"CDP connect failed: {str(exc)[:120]}; restarting profile")
            stop_profile(api, args)
            await asyncio.sleep(8)
            ws = start_profile(api, args)
            log(f"retrying CDP: {ws}")
            try:
                browser = await pw.chromium.connect_over_cdp(ws)
            except Exception as exc2:  # noqa: BLE001
                log(f"CDP unreachable at {ws}: {str(exc2)[:120]}")
                raise SystemExit(5)
        ctx = (browser.contexts[0] if browser.contexts
               else await browser.new_context())
        page = None
        for pg in ctx.pages:
            if "aboveinsider" in (pg.url or ""):
                page = pg
                break
        if page is None:
            for pg in ctx.pages:
                if "start.adspower" not in (pg.url or ""):
                    page = pg
                    break
        if page is None:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            await page.bring_to_front()
        except Exception:  # noqa: BLE001
            pass

        if args.expect_ip and not args.selftest:
            host_ip = await read_host_ip(ctx, log)
            observed = await read_browser_ip(page, ctx, log)
            if not observed:
                report["browser_ip"] = {"expected": args.expect_ip,
                                        "observed": None, "host_ip": host_ip,
                                        "match": False,
                                        "status": "unreadable"}
                print(json.dumps(report["browser_ip"]), flush=True)
                raise SystemExit(4)
            if host_ip and observed == host_ip:
                report["browser_ip"] = {
                    "expected": args.expect_ip,
                    "observed": observed,
                    "host_ip": host_ip,
                    "match": False,
                    "status": "not_proxied",
                }
                print(json.dumps(report["browser_ip"]), flush=True)
                log(f"[fatal] host ip leak: browser is not using the proxy "
                    f"({observed}); closing this profile")
                raise SystemExit(6)
            match = observed == args.expect_ip
            report["browser_ip"] = {
                "expected": args.expect_ip,
                "observed": observed,
                "host_ip": host_ip,
                "match": match,
                "status": "match" if match else "mismatch",
            }
            if not match:
                print(json.dumps(report["browser_ip"]), flush=True)
                raise SystemExit(3)
            log(f"browser ip OK: {observed}")

        if args.entry in ("facebook", "hub") and not args.selftest:
            exp_host, exp_path = expected_target(args)
            is_hub = args.entry == "hub"
            entry_url = args.hub_url if is_hub else args.fb_url
            entry_tag = "hub" if is_hub else "fb"
            await asyncio.sleep(rng.uniform(0.5, 2.0))
            attempts = 1 + max(0, args.fb_retries)
            entry_deadline = time.monotonic() + max(60, args.max_seconds)
            deadline_hit = False
            page, link, landed = page, None, None
            for attempt in range(1, attempts + 1):
                if time.monotonic() > entry_deadline:
                    deadline_hit = True
                    log(f"{entry_tag}: entry deadline reached after "
                        f"{attempt - 1} attempt(s)")
                    break
                if attempt > 1:
                    log(f"{entry_tag}: retry {attempt - 1}/{args.fb_retries} "
                        f"(refreshing {entry_url})")
                    await asyncio.sleep(rng.uniform(2.0, 5.0))
                    try:
                        if page.is_closed():
                            page = ctx.pages[0] if ctx.pages \
                                else await ctx.new_page()
                        await page.goto(entry_url,
                                        wait_until="domcontentloaded",
                                        timeout=60000)
                        await asyncio.sleep(1.5)
                        if not is_hub:
                            await dismiss_fb_modals(page, log)
                        await page.bring_to_front()
                    except Exception as exc:  # noqa: BLE001
                        log(f"{entry_tag}: refresh failed: {str(exc)[:90]}")
                        page = ctx.pages[0] if ctx.pages \
                            else await ctx.new_page()
                try:
                    if is_hub:
                        page, link, landed = await hub_entry(
                            page, ctx, log, args,
                            click=not (args.dry_run or args.prepare_only))
                    else:
                        page, link, landed = await facebook_entry(
                            page, ctx, log, args,
                            click=not (args.dry_run or args.prepare_only))
                except Exception as exc:  # noqa: BLE001
                    log(f"{entry_tag}: attempt {attempt} error: "
                        f"{type(exc).__name__}: {str(exc)[:120]}")
                    link, landed = None, None
                    continue
                if link is None:
                    continue
                if args.dry_run or args.prepare_only:
                    break
                if is_target_url(landed or "", exp_host, exp_path):
                    break
                log(f"{entry_tag}: attempt {attempt} did not land on "
                    f"{exp_host}{exp_path} (url={landed})")
            if link is None:
                if deadline_hit:
                    raise SystemExit(
                        f"{entry_tag} entry deadline exceeded "
                        f"({args.max_seconds}s): website link not found")
                raise SystemExit(
                    f"{entry_tag} entry failed: website link not found")
            report["entry"] = {
                "mode": args.entry,
                "entry_url": entry_url,
                "fb_url": args.fb_url,
                "target_url": args.url,
                "link_text": link.get("text"),
                "link_href": link.get("href"),
                "clicked": not (args.dry_run or args.prepare_only),
                "landed_url": landed,
                "path_match": is_target_url(landed or "", exp_host, exp_path),
            }
            if args.dry_run:
                print(json.dumps(report["entry"], indent=1))
                return report
            if args.prepare_only:
                try:
                    await page.mouse.move(2, 2)
                except Exception:  # noqa: BLE001
                    pass
                return report
            if not is_target_url(landed, exp_host, exp_path):
                raise SystemExit(
                    f"{entry_tag} entry failed: did not land on "
                    f"{exp_host}{exp_path} (url={landed})")
        else:
            if args.reload:
                log(f"loading fresh -> {args.url}")
                await page.goto(args.url, wait_until="domcontentloaded",
                                timeout=60000)
            elif args.url not in (page.url or ""):
                log(f"navigating -> {args.url}")
                await page.goto(args.url, wait_until="domcontentloaded",
                                timeout=60000)

        ok = await wait_page_ready(page)
        log(f"page ready: {ok}")
        dims = await page.evaluate("() => [window.innerWidth, window.innerHeight]")
        vw, vh = int(dims[0]), int(dims[1])
        log(f"viewport {vw}x{vh}")

        if args.prepare_only:
            try:
                await page.mouse.move(2, 2)
            except Exception:  # noqa: BLE001
                pass
            return report

        if args.selftest:
            await page.evaluate(MOUSE_PROBE_JS)
            human = Human(page, rng)
            for fx, fy in ((0.3, 0.3), (0.5, 0.5), (0.7, 0.4)):
                await human.move(vw * fx, vh * fy)
                await asyncio.sleep(0.25)
            data = await page.evaluate(MOUSE_PROBE_REMOVE_JS)
            env = await page.evaluate(
                "()=>({webdriver:navigator.webdriver,"
                "ua:navigator.userAgent,platform:navigator.platform})")
            print(json.dumps({"env": env, "mouse_tail": data[-12:]}, indent=1))
            return report

        if args.dry_run:
            enabled = enabled_keys(args)
            for name, sel, _hint in DISPLAY_SLOTS:
                if name not in enabled:
                    continue
                info = await page.evaluate(AD_BOX_JS, sel)
                log(f"{name}: {json.dumps(info)}")
            for label, sel in (("anchor", ANCHOR_SEL),
                               ("auto", AUTO_SEL),
                               ("download", DOWNLOAD_SEL)):
                if label not in enabled:
                    continue
                info = await page.evaluate(AD_BOX_JS, sel)
                log(f"{label}: {json.dumps(info)}")
            log(f"close: {json.dumps(await page.evaluate(CLOSE_STATE_JS))}")
            log(f"watch-btn: "
                f"{json.dumps(await page.evaluate(MARKER_JS, '#reward-watch-btn'))}")
            return report

        net = NetLog(page)
        human = Human(page, rng)
        done = set()
        enabled = enabled_keys(args)
        started = time.monotonic()
        max_s = max(1, int(args.max_seconds))
        hard_deadline = started + max_s
        linger = max(0, int(getattr(args, "min_seconds", 0) or 0))
        lo = max(0, int(getattr(args, "session_min", 0) or 0))
        hi = max(lo, int(getattr(args, "session_max", 0) or 0))
        lo = min(max(lo, linger), max_s)
        hi = min(max(hi, lo), max_s)
        session_target = rng.uniform(lo, hi) if hi > lo else float(lo)
        target_at = started + session_target
        read_chance = max(0.0, min(1.0, float(
            getattr(args, "read_pause_chance", 0.0) or 0.0)))
        read_count = 0
        slow = bool(getattr(args, "slow_scroll", False))
        bottom_rounds = 0
        log(f"session target {session_target:.0f}s "
            f"(range {lo}-{hi}s / hard cap {max_s}s)")

        while time.monotonic() < hard_deadline:
            await check_targets(page, human, rng, vw, vh, done, report, log,
                                args, net)
            all_done = enabled <= done
            if all_done and time.monotonic() >= target_at:
                break

            si = await page.evaluate(SCROLL_JS)
            if si["y"] + si["vh"] >= si["h"] - 4:
                bottom_rounds += 1
                if all_done and time.monotonic() >= target_at:
                    break
                if rng.random() < read_chance:
                    seconds = rng.uniform(float(args.read_pause_min),
                                          float(args.read_pause_max))
                    if await reading_pause(page, human, rng, seconds, log):
                        read_count += 1
                    else:
                        await asyncio.sleep(0.6)
                else:
                    await asyncio.sleep(
                        rng.uniform(0.8, 1.5) if slow else 0.6)
                if bottom_rounds % 5 == 0:
                    await human.scroll(-rng.randint(300, 800))
                continue

            if slow:
                dy = rng.randint(60, 160)
                if rng.random() < 0.06:
                    dy = -rng.randint(30, 90)
                pause = rng.uniform(1.2, 2.8)
                drift = rng.uniform(0.3, 1.0)
                drift_p = 0.6
            else:
                dy = rng.randint(140, 420)
                if rng.random() < 0.08:
                    dy = -rng.randint(40, 120)
                pause = rng.uniform(0.25, 0.9)
                drift = rng.uniform(0.2, 0.7)
                drift_p = 0.55
            await human.scroll(dy)
            await asyncio.sleep(pause)
            if rng.random() < drift_p:
                await human.drift(drift)
            if rng.random() < read_chance:
                seconds = rng.uniform(float(args.read_pause_min),
                                      float(args.read_pause_max))
                if await reading_pause(page, human, rng, seconds, log):
                    read_count += 1

        # give the 15s auto-reward timer a chance after reaching the bottom
        if "auto" in enabled:
            end = time.monotonic() + 22
            while time.monotonic() < end and "auto" not in done:
                st = await page.evaluate(AUTO_STATE_JS)
                if auto_active(st):
                    await handle_auto_reward(page, human, rng, vw, vh, report,
                                             log, args, net)
                    done.add("auto")
                    break
                await asyncio.sleep(0.5)

        # final sweep of anything missed
        await check_targets(page, human, rng, vw, vh, done, report, log,
                            args, net)

        views = sum(1 for value in report.values()
                    if isinstance(value, dict)
                    and value.get("mode") == "view")
        hovers = sum(1 for value in report.values()
                     if isinstance(value, dict)
                     and value.get("mode") == "hover")
        report["session"] = {
            "target": round(session_target, 1),
            "elapsed": round(time.monotonic() - started, 1),
            "read_pauses": read_count,
            "view_ads": views,
            "hover_ads": hovers,
        }
        log(f"session: {report['session']['elapsed']:.0f}s elapsed, "
            f"target {session_target:.0f}s, reading pauses {read_count}, "
            f"views {views}, hovers {hovers}")

    print("\n===== REPORT =====")
    report_keys = []
    for key in ("display-top", "display-mid", "display-bottom",
                "anchor", "auto", "download"):
        if key not in enabled:
            continue
        if key == "auto":
            report_keys += ["auto-hover", "auto-close"]
        elif key == "download":
            report_keys += ["download", "download-close"]
        else:
            report_keys.append(key)
    for key in report_keys:
        if key in report:
            print(f"{key}: {json.dumps(report[key])}")
    missing = [k for k in report_keys if k not in report]
    if missing:
        print(f"not triggered: {', '.join(missing)}")
    print("==================")
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--entry", choices=("hub", "facebook", "direct"),
                    default="hub")
    ap.add_argument("--hub-url", default=HUB_URL)
    ap.add_argument("--fb-url", default=FB_URL)
    ap.add_argument("--site-host", default=SITE_HOST)
    ap.add_argument("--allow-no-proxy", action="store_true")
    ap.add_argument("--ws", default=None)
    ap.add_argument("--profile-id", default=None)
    ap.add_argument("--api", default=DEFAULT_API)
    ap.add_argument("--ws-host", default=None,
                    help="rewrite loopback CDP ws host to this host")
    ap.add_argument("--api-key", default=DEFAULT_KEY)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--max-seconds", type=int, default=300)
    ap.add_argument("--hover-min", type=float, default=HOVER_MIN)
    ap.add_argument("--hover-max", type=float, default=HOVER_MAX)
    ap.add_argument("--session-min", type=int, default=120)
    ap.add_argument("--session-max", type=int, default=300)
    ap.add_argument("--read-pause-chance", type=float, default=0.22)
    ap.add_argument("--read-pause-min", type=float, default=3.0)
    ap.add_argument("--read-pause-max", type=float, default=12.0)
    ap.add_argument("--ad-stare-chance", type=float, default=0.30)
    ap.add_argument("--ad-stare-min", type=float, default=6.0)
    ap.add_argument("--ad-stare-max", type=float, default=16.0)
    ap.add_argument("--link-text", default=None,
                    help="expected entry link text (optional)")
    ap.add_argument("--hover-keys", default=None,
                    help="comma list: display-top,display-mid,display-bottom,"
                         "anchor,auto,download")
    ap.add_argument("--slow-scroll", action="store_true")
    ap.add_argument("--min-seconds", type=int, default=0,
                    help="keep scrolling at least this long when using "
                         "--slow-scroll")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--prepare-only", action="store_true")
    ap.add_argument("--reload", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--debug-net", action="store_true")
    ap.add_argument("--no-close", action="store_true")
    ap.add_argument("--expect-ip", default=None)
    ap.add_argument("--json-out", default=None)
    ap.add_argument("--fb-retries", type=int, default=2)
    args = ap.parse_args()
    if args.seed is None:
        args.seed = random.randint(1, 10**9)

    report = {}
    exit_code = 0
    # Self-terminate before the runner's subprocess timeout so the finally
    # block can close the browser; a hard kill leaves the profile running and
    # AdsPower then refuses to delete it ("being used by other users").
    budget = max(90, int(args.max_seconds) + 360)
    try:
        asyncio.run(asyncio.wait_for(run(args, report), timeout=budget))
    except asyncio.TimeoutError:
        exit_code = 9
        print(f"[fatal] wall-clock timeout after {budget}s", flush=True)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            exit_code = exc.code
        else:
            exit_code = 1
            if exc.code:
                print(f"[fatal] {exc.code}", flush=True)
    except Exception as exc:  # noqa: BLE001
        exit_code = 1
        print(f"[fatal] {type(exc).__name__}: {exc}", flush=True)
    finally:
        if args.json_out:
            try:
                write_json(args.json_out, report)
            except Exception as exc:  # noqa: BLE001
                print(f"[json-out] failed: {exc}", flush=True)
        if (args.profile_id and not args.no_close
                and not args.prepare_only
                and getattr(args, "_started", False)):
            res = AdsApi(args.api, args.api_key).stop_profile(
                args.profile_id)
            print(f"[close] {res}", flush=True)
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
