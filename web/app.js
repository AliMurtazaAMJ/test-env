"use strict";

const S = {
  config: null,
  status: null,
  lastSeq: 0,
  tab: "dashboard",
  profiles: [],
  profPage: 1,
  profTotal: null,
  profLimit: 200,
  groups: [],
  active: new Set(),
  es: null,
  statusBusy: false,
  statusTimer: null,
  proxyLoaded: 0,
  proxyTotal: 0,
  proxyParsed: 0,
  proxyHasMore: false,
  proxyBusy: false,
};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));
const val = (id) => ($("#" + id)?.value ?? "").trim();
const intv = (id, def = 0) => {
  const n = parseInt(val(id), 10);
  return Number.isFinite(n) ? n : def;
};
const floatv = (id, def = 0) => {
  const n = parseFloat(val(id));
  return Number.isFinite(n) ? n : def;
};
const fmtTime = (ts) => ts ? new Date(ts * 1000).toLocaleString() : "—";
const fmtDur = (secs) => {
  secs = Math.max(0, Math.round(secs || 0));
  if (secs < 60) return secs + "s";
  const m = Math.floor(secs / 60);
  if (m < 60) return m + "m " + (secs % 60) + "s";
  const h = Math.floor(m / 60);
  return h + "h " + (m % 60) + "m";
};

function toast(msg, ok = true) {
  const box = document.createElement("div");
  box.className = "toast" + (ok ? "" : " err");
  box.textContent = String(msg);
  $("#toast").appendChild(box);
  setTimeout(() => { box.style.opacity = "0"; box.style.transition = "opacity .2s"; }, 4200);
  setTimeout(() => box.remove(), 4600);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const text = await res.text();
  let data = {};
  if (text) {
    try { data = JSON.parse(text); } catch { data = { raw: text }; }
  }
  if (!res.ok) {
    let msg = data && (data.detail ?? data.msg ?? data.raw);
    if (msg && typeof msg === "object") msg = msg.msg || JSON.stringify(msg);
    throw new Error(msg || ("HTTP " + res.status));
  }
  return data;
}

function setPill(sel, text, cls) {
  const el = $(sel);
  if (!el) return;
  el.textContent = text;
  el.className = "pill " + cls;
}

/* ------------------------------------------------------------------ tabs */
function showTab(name) {
  S.tab = name;
  $$(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $$(".panel").forEach((p) => p.classList.toggle("active", p.id === "panel-" + name));
  if (name === "dashboard") { refreshStatus(); loadKernels(); }
  if (name === "profiles") { loadProfiles(); loadGroups(); loadActive(); }
  if (name === "proxies") { loadProxies(); loadProxyState(); loadAdsProxies(); }
  if (name === "results") loadResults();
  if (name === "settings") renderSettings();
}
$$(".tab").forEach((b) => { b.onclick = () => showTab(b.dataset.tab); });

/* -------------------------------------------------------------- dashboard */
async function refreshStatus() {
  if (S.statusBusy) return;
  S.statusBusy = true;
  try {
    const st = await api("/api/status");
    S.status = st;
    renderStatus();
  } catch (err) {
    setPill("#head-ads", "server ?", "red");
  } finally {
    S.statusBusy = false;
  }
}

function renderStatus() {
  const st = S.status;
  if (!st) return;
  const job = st.job || {};
  const jobColor = {
    running: "blue", stopping: "orange", orphaned: "orange",
    failed: "red", idle: "gray",
  }[job.status] || "gray";
  setPill("#job-status", job.status || "idle", jobColor);
  setPill("#head-job", job.status || "idle", jobColor);
  const jobMeta = job.pid
    ? `pid ${job.pid} · ${job.mode || ""} · ${fmtDur(job.elapsed)}`
    : (job.last
        ? `last ${job.last.mode} rc=${job.last.exit_code} · ${fmtDur(job.last.duration)}`
        : "idle");
  $("#job-meta").textContent = jobMeta;

  const ads = st.ads || {};
  setPill("#ads-status", ads.ok ? "ok" : "down", ads.ok ? "green" : "red");
  setPill("#head-ads", ads.ok ? "ads ok" : "ads down", ads.ok ? "green" : "red");
  $("#ads-meta").textContent = ads.msg || st.api_base || "";

  $("#dash-proxies").textContent = (st.proxies && st.proxies.count) || 0;
  $("#dash-lock").textContent = st.lock_pid || "none";
  const c = S.config;
  if (c) {
    $("#dash-config").textContent =
      `count ${c.runner.count || "all"} · concurrency ${c.runner.concurrency} · ` +
      `${c.qa.entry}${c.runner.keep_on_failure ? " · keep" : ""}`;
  }

  const busy = ["running", "stopping", "orphaned"].includes(job.status);
  ["btn-run", "btn-dry", "btn-manual", "btn-cleanup", "btn-kernels"].forEach((id) => {
    const el = $("#" + id); if (el) el.disabled = busy;
  });
  const stop = $("#btn-stop"); if (stop) stop.disabled = !busy;

  const clock = new Date().toLocaleTimeString();
  $("#head-time").textContent = clock;

  if (typeof st.last_seq === "number" && st.last_seq < S.lastSeq) {
    S.lastSeq = 0;
    connectLogs();
  }
}

async function loadKernels() {
  try {
    const res = await api("/api/ads/kernels");
    const list = (res.data && res.data.list) || [];
    const downloaded = list.filter((k) => k.is_downloaded)
      .map((k) => k.kernel).sort((a, b) => Number(a) - Number(b));
    $("#dash-kernels").textContent = downloaded.length
      ? downloaded.join(", ") : "none downloaded";
  } catch {
    $("#dash-kernels").textContent = "—";
  }
}

async function startJob(mode, overrides) {
  try {
    await api("/api/jobs", {
      method: "POST",
      body: JSON.stringify({ mode, overrides: overrides || null }),
    });
    toast(mode + " started");
    showTab("dashboard");
    refreshStatus();
  } catch (err) {
    toast(err.message, false);
  }
}

async function stopJob() {
  try {
    await api("/api/jobs/stop", { method: "POST" });
    toast("stopping job");
    refreshStatus();
  } catch (err) {
    toast(err.message, false);
  }
}

$("#btn-run").onclick = () => startJob("run");
$("#btn-dry").onclick = () => startJob("dry_run");
$("#btn-manual").onclick = () => startJob("manual");
$("#btn-kernels").onclick = () => startJob("kernels");
$("#btn-stop").onclick = stopJob;
$("#btn-cleanup").onclick = () => {
  if (confirm("Delete leftover qa-* profiles and proxies?")) startJob("cleanup");
};

/* ------------------------------------------------------------------ logs */
function connectLogs() {
  if (S.es) {
    try { S.es.close(); } catch { /* ignore */ }
    S.es = null;
  }
  const es = new EventSource("/api/logs/stream?since=" + S.lastSeq);
  S.es = es;
  es.onmessage = (ev) => {
    let item;
    try { item = JSON.parse(ev.data); } catch { return; }
    if (!item || typeof item.seq !== "number") return;
    if (item.seq <= S.lastSeq) return;
    S.lastSeq = item.seq;
    appendLog(item);
  };
  es.onerror = () => {
    try { es.close(); } catch { /* ignore */ }
    if (S.es === es) S.es = null;
    setTimeout(() => { if (!S.es) connectLogs(); }, 3000);
  };
}

function appendLog(item) {
  const pre = $("#log");
  if (!pre) return;
  const stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
  pre.textContent += (item.line ?? "") + "\n";
  if (pre.textContent.length > 500000) {
    pre.textContent = pre.textContent.slice(-400000);
  }
  if ($("#autoscroll").checked && stick) pre.scrollTop = pre.scrollHeight;
}

$("#btn-log-clear").onclick = () => {
  $("#log").textContent = "";
  toast("log pane cleared (server log kept)");
};

/* -------------------------------------------------------------- profiles */
async function loadProfiles(page = S.profPage) {
  const target = Math.max(1, Number(page) || 1);
  try {
    const res = await api(
      `/api/ads/profiles?page=${target}&limit=${S.profLimit}`);
    S.profPage = Number(res.page) || target;
    const total = (res.total === null || res.total === undefined)
      ? NaN : Number(res.total);
    S.profTotal = Number.isFinite(total) ? total : null;
    S.profiles = res.items || [];
    $("#prof-all").checked = false;
    if (!S.profiles.length && S.profPage > 1) {
      return loadProfiles(S.profPage - 1);
    }
    renderProfiles();
  } catch (err) {
    toast(err.message, false);
  }
}

async function loadActive() {
  try {
    const res = await api("/api/ads/profiles/active");
    const list = (res.data && res.data.list) || [];
    S.active = new Set(list.map((x) => String(x.user_id)));
    renderProfiles();
  } catch { /* AdsPower may be down */ }
}

async function loadGroups() {
  try {
    const res = await api("/api/ads/groups");
    S.groups = (res.data && res.data.list) || [];
    renderGroups();
    fillGroupSelects();
    renderProfiles();
  } catch (err) {
    toast(err.message, false);
  }
}

function groupName(id) {
  if (String(id) === "0" || id === "") return "Ungrouped";
  const g = S.groups.find((x) => String(x.group_id) === String(id));
  return g ? g.group_name : ("#" + id);
}

function renderProfiles() {
  const q = val("prof-search").toLowerCase();
  const gid = $("#prof-group-filter").value;
  const rows = S.profiles.filter((p) => {
    const hay = `${p.name} ${p.profile_id} ${p.remark}`.toLowerCase();
    return (!q || hay.includes(q)) && (!gid || p.group_id === gid);
  });
  $("#prof-rows").innerHTML = rows.length ? rows.map((p) => `
    <tr>
      <td><input type="checkbox" class="prof-check" value="${esc(p.profile_id)}"></td>
      <td class="mono">${esc(p.profile_id)}</td>
      <td>${esc(p.name)}</td>
      <td>${esc(groupName(p.group_id))}</td>
      <td class="mono">${esc(p.proxy_id)}</td>
      <td>${S.active.has(p.profile_id)
        ? '<span class="pill green">Active</span>'
        : '<span class="pill gray">Inactive</span>'}</td>
      <td class="actions">
        <button data-act="open" data-id="${esc(p.profile_id)}">Open</button>
        <button data-act="close" data-id="${esc(p.profile_id)}">Close</button>
      </td>
    </tr>`).join("")
    : '<tr><td colspan="7" class="muted">No profiles</td></tr>';
  const total = S.profTotal != null ? S.profTotal : S.profiles.length;
  $("#prof-count").textContent = `${rows.length} / ${total}`;
  const pages = S.profTotal != null
    ? Math.max(1, Math.ceil(S.profTotal / S.profLimit)) : null;
  $("#prof-page").textContent =
    `page ${S.profPage}${pages ? " / " + pages : ""}`;
  $("#prof-prev").disabled = S.profPage <= 1;
  $("#prof-next").disabled = S.profTotal != null
    ? S.profPage * S.profLimit >= S.profTotal
    : S.profiles.length < S.profLimit;
}

$("#prof-rows").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-act]");
  if (!btn) return;
  const id = btn.dataset.id;
  if (btn.dataset.act === "open") openProfile(id);
  if (btn.dataset.act === "close") closeProfile(id);
});

async function openProfile(id) {
  try {
    const res = await api("/api/ads/profiles/start", {
      method: "POST", body: JSON.stringify({ profile_id: id }),
    });
    const ws = res?.data?.ws?.puppeteer;
    toast("opening " + id + (ws ? " (CDP ready)" : ""));
    setTimeout(() => { loadActive(); refreshStatus(); }, 1200);
  } catch (err) {
    toast(err.message, false);
  }
}

async function closeProfile(id) {
  try {
    await api("/api/ads/profiles/stop", {
      method: "POST", body: JSON.stringify({ profile_id: id }),
    });
    toast("closing " + id);
    setTimeout(() => { loadActive(); refreshStatus(); }, 1200);
  } catch (err) {
    toast(err.message, false);
  }
}

async function deleteSelectedProfiles() {
  const ids = $$(".prof-check:checked").map((x) => x.value);
  if (!ids.length) return toast("select profiles first", false);
  if (!confirm(`Delete ${ids.length} profile(s)? This cannot be undone.`)) return;
  try {
    const res = await api("/api/ads/profiles/delete", {
      method: "POST",
      body: JSON.stringify({ profile_ids: ids, confirm: true }),
    });
    const failed = (res.results || []).filter((r) => r.result?.code !== 0);
    toast(failed.length ? `${failed.length} failed` : `deleted ${ids.length}`,
      failed.length === 0);
    loadProfiles();
  } catch (err) {
    toast(err.message, false);
  }
}

async function moveSelectedProfiles() {
  const ids = $$(".prof-check:checked").map((x) => x.value);
  const gid = $("#move-group").value;
  if (!ids.length) return toast("select profiles first", false);
  if (!gid) return toast("choose a group", false);
  try {
    await api("/api/ads/profiles/move", {
      method: "POST", body: JSON.stringify({ user_ids: ids, group_id: gid }),
    });
    toast(`moved ${ids.length} profile(s)`);
    loadProfiles();
  } catch (err) {
    toast(err.message, false);
  }
}

function renderGroups() {
  $("#group-list").innerHTML = S.groups.length ? S.groups.map((g) => `
    <div class="rowline">
      <span>${esc(g.group_name)}
        <span class="mono muted">#${esc(g.group_id)}</span>
        ${g.remark ? `<span class="muted"> — ${esc(g.remark)}</span>` : ""}</span>
      <button data-rename="${esc(g.group_id)}">Rename</button>
    </div>`).join("")
    : '<div class="muted">No groups</div>';
}

function fillGroupSelects() {
  const filter = $("#prof-group-filter");
  const move = $("#move-group");
  const curFilter = filter.value;
  const curMove = move.value;
  const all = S.groups.map((g) =>
    `<option value="${esc(g.group_id)}">${esc(g.group_name)}</option>`).join("");
  filter.innerHTML = '<option value="">All groups</option>' +
    '<option value="0">Ungrouped</option>' + all;
  move.innerHTML = '<option value="">Move to…</option>' +
    '<option value="0">Ungrouped</option>' + all;
  filter.value = curFilter;
  move.value = curMove;
}

$("#group-list").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-rename]");
  if (btn) renameGroup(btn.dataset.rename);
});

async function renameGroup(id) {
  const g = S.groups.find((x) => String(x.group_id) === String(id));
  if (!g) return;
  const name = prompt("New group name", g.group_name);
  if (name === null || !name.trim()) return;
  const remark = prompt("Remark", g.remark || "");
  if (remark === null) return;
  try {
    await api("/api/ads/groups/update", {
      method: "POST",
      body: JSON.stringify({ group_id: id, group_name: name.trim(), remark }),
    });
    toast("group updated");
    loadGroups();
  } catch (err) {
    toast(err.message, false);
  }
}

$("#group-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const name = val("group-name");
  if (!name) return;
  try {
    await api("/api/ads/groups", {
      method: "POST",
      body: JSON.stringify({ group_name: name, remark: val("group-remark") }),
    });
    $("#group-name").value = "";
    $("#group-remark").value = "";
    toast("group created");
    loadGroups();
  } catch (err) {
    toast(err.message, false);
  }
});

$("#prof-all").onchange = (ev) => {
  $$(".prof-check").forEach((c) => { c.checked = ev.target.checked; });
};
$("#prof-search").oninput = renderProfiles;
$("#prof-group-filter").onchange = renderProfiles;
$("#btn-refresh-profiles").onclick = () => { loadProfiles(); loadActive(); };
$("#prof-prev").onclick = () => { if (S.profPage > 1) loadProfiles(S.profPage - 1); };
$("#prof-next").onclick = () => {
  if (!$("#prof-next").disabled) loadProfiles(S.profPage + 1);
};
$("#btn-refresh-groups").onclick = loadGroups;
$("#btn-delete-profiles").onclick = deleteSelectedProfiles;
$("#btn-move-profiles").onclick = moveSelectedProfiles;

/* --------------------------------------------------------------- proxies */
function renderProxyCounts() {
  const loaded = S.proxyLoaded.toLocaleString();
  const total = S.proxyTotal.toLocaleString();
  const valid = S.proxyParsed.toLocaleString();
  $("#proxy-counts").textContent =
    `${loaded} of ${total} lines loaded · ${valid} valid`;
  const more = $("#btn-proxy-more");
  if (more) {
    more.disabled = S.proxyBusy || !S.proxyHasMore;
    more.textContent = S.proxyBusy ? "Loading…" : "Load more";
  }
}

async function loadProxies() {
  S.proxyBusy = true;
  renderProxyCounts();
  try {
    const res = await api("/api/proxies?offset=0&limit=100");
    $("#proxy-text").value = res.text || "";
    S.proxyLoaded = res.returned || 0;
    S.proxyTotal = res.lines || 0;
    S.proxyParsed = res.parsed || 0;
    S.proxyHasMore = !!res.has_more;
  } catch (err) {
    toast(err.message, false);
  } finally {
    S.proxyBusy = false;
    renderProxyCounts();
  }
}

async function loadMoreProxies() {
  if (S.proxyBusy || !S.proxyHasMore) return;
  S.proxyBusy = true;
  renderProxyCounts();
  try {
    const res = await api(
      `/api/proxies?offset=${S.proxyLoaded}&limit=100`);
    const chunk = res.text || "";
    const ta = $("#proxy-text");
    if (chunk) {
      ta.value = ta.value && !ta.value.endsWith("\n")
        ? ta.value + "\n" + chunk : ta.value + chunk;
    }
    S.proxyLoaded += res.returned || 0;
    S.proxyTotal = res.lines ?? S.proxyTotal;
    S.proxyParsed = res.parsed ?? S.proxyParsed;
    S.proxyHasMore = !!res.has_more;
  } catch (err) {
    toast(err.message, false);
  } finally {
    S.proxyBusy = false;
    renderProxyCounts();
  }
}

async function saveProxies(append, textOverride = null) {
  const text = textOverride === null
    ? $("#proxy-text").value : textOverride;
  if (!text.trim()) return toast("proxy text is empty", false);
  if (!append && textOverride === null
      && S.proxyLoaded < S.proxyTotal) {
    if (!confirm(`Only ${S.proxyLoaded} of ${S.proxyTotal} lines are ` +
        `loaded — replacing deletes the rest. Continue?`)) return;
  }
  try {
    const res = await api("/api/proxies", {
      method: "PUT", body: JSON.stringify({ text, append }),
    });
    toast(`saved · ${res.parsed} valid` +
      (res.skipped ? ` · ${res.skipped} skipped` : ""));
    loadProxies();
    loadProxyState();
  } catch (err) {
    toast(err.message, false);
  }
}

async function uploadProxies(append) {
  const input = $("#proxy-file");
  const file = input.files && input.files[0];
  if (!file) return toast("choose a .txt file first", false);
  if (file.size > 25 * 1024 * 1024) {
    return toast("file is too large (max 25 MB)", false);
  }
  try {
    const text = await file.text();
    if (!text.trim()) return toast("file is empty", false);
    if (!append && !confirm(
        `Replace the entire proxies.txt (${S.proxyTotal} lines) ` +
        `with ${file.name}?`)) return;
    await saveProxies(append, text);
    input.value = "";
  } catch (err) {
    toast(err.message, false);
  }
}

async function loadProxyState() {
  try {
    const st = await api("/api/proxies/state");
    const users = Object.entries(st.blocked_users || {});
    const ips = Object.entries(st.blocked_ips || {});
    const checked = Object.keys(st.checked || {}).length;
    $("#blocked-users").innerHTML = users.length ? users.map(([u, r]) => `
      <tr><td class="mono">${esc(u)}</td><td>${esc(r)}</td>
      <td><button data-unblock-user="${esc(u)}">Unblock</button></td></tr>`).join("")
      : '<tr><td colspan="3" class="muted">None</td></tr>';
    $("#blocked-ips").innerHTML = ips.length ? ips.map(([ip, r]) => `
      <tr><td class="mono">${esc(ip)}</td><td>${esc(r)}</td>
      <td><button data-unblock-ip="${esc(ip)}">Unblock</button></td></tr>`).join("")
      : '<tr><td colspan="3" class="muted">None</td></tr>';
    $("#proxy-state-counts").textContent =
      `${checked} checked · ${users.length} blocked users · ${ips.length} blocked IPs`;
  } catch (err) {
    toast(err.message, false);
  }
}

async function unblock(kind, value) {
  try {
    await api("/api/proxies/unblock", {
      method: "POST",
      body: JSON.stringify(kind === "user" ? { user: value } : { ip: value }),
    });
    toast("unblocked " + value);
    loadProxyState();
  } catch (err) {
    toast(err.message, false);
  }
}

$("#blocked-users").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-unblock-user]");
  if (btn) unblock("user", btn.dataset.unblockUser);
});
$("#blocked-ips").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-unblock-ip]");
  if (btn) unblock("ip", btn.dataset.unblockIp);
});

async function loadAdsProxies() {
  try {
    const res = await api("/api/ads/proxies?limit=200");
    const list = (res.data && res.data.list) || [];
    $("#ads-proxy-rows").innerHTML = list.length ? list.map((p) => `
      <tr>
        <td><input type="checkbox" class="adsproxy-check" value="${esc(p.proxy_id)}"></td>
        <td class="mono">${esc(p.proxy_id)}</td>
        <td class="mono">${esc(p.host)}:${esc(p.port)}</td>
        <td class="mono">${esc(p.proxy_user || p.user || "")}</td>
        <td>${esc(p.remark || "")}</td>
        <td>${esc(p.profile_count ?? "")}</td>
      </tr>`).join("")
      : '<tr><td colspan="6" class="muted">None</td></tr>';
  } catch (err) {
    toast(err.message, false);
  }
}

async function deleteAdsProxies() {
  const ids = $$(".adsproxy-check:checked").map((x) => x.value);
  if (!ids.length) return toast("select proxy records first", false);
  if (!confirm(`Delete ${ids.length} AdsPower proxy record(s)?`)) return;
  try {
    await api("/api/ads/proxies/delete", {
      method: "POST", body: JSON.stringify({ proxy_ids: ids, confirm: true }),
    });
    toast("deleted");
    loadAdsProxies();
  } catch (err) {
    toast(err.message, false);
  }
}

$("#btn-proxy-reload").onclick = loadProxies;
$("#btn-proxy-more").onclick = loadMoreProxies;
$("#btn-proxy-replace").onclick = () => saveProxies(false);
$("#btn-proxy-append").onclick = () => saveProxies(true);
$("#btn-proxy-upload-replace").onclick = () => uploadProxies(false);
$("#btn-proxy-upload-append").onclick = () => uploadProxies(true);
$("#btn-proxy-check").onclick = () => startJob("dry_run");
$("#btn-adsproxy-refresh").onclick = loadAdsProxies;
$("#btn-adsproxy-delete").onclick = deleteAdsProxies;

/* --------------------------------------------------------------- results */
function statusPill(s) {
  const colors = {
    ok: "green", proxy_reject: "orange", qa_error: "red",
    cdp_unreachable: "red", ip_mismatch: "red", ip_unreadable: "orange",
    blocked: "orange", skipped: "gray", timeout: "orange",
    proxy_create_fail: "red", profile_create_fail: "red",
    qa_incomplete: "orange",
    manual_opened: "green", manual_closed: "blue",
    manual_open_fail: "red", manual_create_fail: "red",
    manual_proxy_reject: "orange",
  };
  return `<span class="pill ${colors[s] || "gray"}">${esc(s || "")}</span>`;
}

async function loadResults() {
  const status = $("#res-status").value;
  const qs = new URLSearchParams({ limit: "300" });
  if (status) qs.set("status", status);
  try {
    const res = await api("/api/results?" + qs.toString());
    const items = res.items || [];
    $("#res-rows").innerHTML = items.length ? items.map((r) => `
      <tr>
        <td>${fmtTime(r.ts)}</td>
        <td class="mono">${esc(r.name)}</td>
        <td>${statusPill(r.status)}</td>
        <td class="mono">${esc(r.host)}:${esc(r.port)}</td>
        <td class="mono">${esc(r.observed_ip || r.expect_ip || "")}</td>
        <td>${esc(r.rc ?? "")}</td>
        <td>${esc(r.reason || "")}</td>
        <td>${r.name
          ? `<a href="/api/reports/${encodeURIComponent(r.name)}" target="_blank">json</a>
             <a href="/api/reports/${encodeURIComponent(r.name)}/log" target="_blank">log</a>`
          : ""}</td>
      </tr>`).join("")
      : '<tr><td colspan="8" class="muted">No results</td></tr>';
    $("#res-count").textContent = `${items.length}${res.total != null ? " / " + res.total : ""}`;
  } catch (err) {
    toast(err.message, false);
  }
}

$("#btn-res-refresh").onclick = loadResults;
$("#res-status").onchange = loadResults;

/* -------------------------------------------------------------- settings */
function targetNames(qa) {
  const targets = (qa && qa.targets) || {};
  const names = Object.keys(targets);
  return names.length ? names : ["aboveinsider", "charmblessings"];
}

function fillTargetFields(name) {
  const qa = (S.config && S.config.qa) || {};
  const t = (qa.targets || {})[name] || {};
  $("#cfg-fb-url").value = t.fb_url || "";
  $("#cfg-url").value = t.url || "";
  $("#cfg-site-host").value = t.site_host || "";
  $("#cfg-link-text").value = t.link_text || "";
  $("#cfg-hover-keys").value = t.hover_keys || "";
  $("#cfg-slow-scroll").checked = !!t.slow_scroll;
  $("#cfg-min-seconds").value = t.min_seconds ?? 0;
  $("#cfg-qa-max-seconds").value = t.max_seconds ?? 300;
}

function renderSettings() {
  const c = S.config;
  if (!c) return;
  const apiC = c.api || {};
  const run = c.runner || {};
  const qa = c.qa || {};
  const ui = c.ui || {};

  $("#cfg-api-base").value = apiC.base || "";
  $("#cfg-api-ws").value = apiC.ws_host || "";
  const keyEl = $("#cfg-api-key");
  keyEl.value = "";
  keyEl.placeholder = apiC.key_set
    ? `leave blank to keep (${apiC.key_hint})`
    : "API key (required)";

  $("#cfg-count").value = run.count ?? 0;
  $("#cfg-concurrency").value = run.concurrency ?? 3;
  $("#cfg-max-seconds").value = run.max_seconds ?? 300;
  $("#cfg-proxy-timeout").value = run.proxy_timeout ?? 25;
  $("#cfg-min-ads").value = run.min_ads ?? 6;
  $("#cfg-fb-retries").value = run.fb_retries ?? 2;
  $("#cfg-max-profile-failures").value = run.max_profile_failures ?? 10;
  $("#cfg-max-proxy-rejects").value = run.max_proxy_rejects ?? 50;
  $("#cfg-manual-detect").value = run.manual_detect_seconds ?? 5;
  $("#cfg-manual-min-lifetime").value = run.manual_min_lifetime ?? 15;
  $("#cfg-manual-grace").value = run.manual_grace_seconds ?? 30;
  $("#cfg-session-min").value = run.session_min_seconds ?? 120;
  $("#cfg-session-max").value = run.session_max_seconds ?? 300;
  $("#cfg-read-chance").value = run.read_pause_chance ?? 0.22;
  $("#cfg-read-min").value = run.read_pause_min ?? 3;
  $("#cfg-read-max").value = run.read_pause_max ?? 12;
  $("#cfg-stare-chance").value = run.ad_stare_chance ?? 0.30;
  $("#cfg-stare-min").value = run.ad_stare_min ?? 6;
  $("#cfg-stare-max").value = run.ad_stare_max ?? 16;
  $("#cfg-run-id").value = run.run_id || "";
  $("#cfg-kernel-versions").value = run.kernel_versions || "";
  $("#cfg-kernel-timeout").value = run.kernel_timeout ?? 900;
  $("#cfg-keep").checked = !!run.keep_on_failure;
  $("#cfg-noreconcile").checked = !!run.no_reconcile;

  const sel = $("#cfg-target");
  const names = targetNames(qa);
  sel.innerHTML = names
    .map((n) => `<option value="${esc(n)}">${esc(n)}</option>`)
    .join("");
  const active = names.includes(qa.target) ? qa.target : names[0];
  sel.value = active;
  fillTargetFields(active);

  $("#cfg-entry").value = qa.entry || "hub";
  $("#cfg-hub-url").value = qa.hub_url || "";
  $("#cfg-hover-min").value = qa.hover_min ?? "";
  $("#cfg-hover-max").value = qa.hover_max ?? "";
  $("#cfg-allow-no-proxy").checked = !!qa.allow_no_proxy;
  $("#cfg-refresh").value = ui.refresh_seconds ?? 5;
  $("#settings-status").textContent = "";
}

function collectSettings() {
  const apiC = {
    base: val("cfg-api-base"),
    ws_host: val("cfg-api-ws") || null,
  };
  const key = $("#cfg-api-key").value.trim();
  if (key) apiC.key = key;
  const hoverMin = $("#cfg-hover-min").value;
  const hoverMax = $("#cfg-hover-max").value;
  const targets = {};
  const prevTargets = (S.config && S.config.qa && S.config.qa.targets) || {};
  for (const name of targetNames(S.config && S.config.qa)) {
    targets[name] = JSON.parse(JSON.stringify(prevTargets[name] || {}));
  }
  const active = $("#cfg-target").value || "aboveinsider";
  targets[active] = {
    ...(targets[active] || {}),
    fb_url: val("cfg-fb-url"),
    url: val("cfg-url"),
    site_host: val("cfg-site-host"),
    link_text: val("cfg-link-text") || null,
    hover_keys: val("cfg-hover-keys"),
    slow_scroll: $("#cfg-slow-scroll").checked,
    min_seconds: intv("cfg-min-seconds", 0),
    max_seconds: intv("cfg-qa-max-seconds", 300),
  };
  return {
    api: apiC,
    runner: {
      count: intv("cfg-count", 0),
      concurrency: intv("cfg-concurrency", 3),
      max_seconds: intv("cfg-max-seconds", 300),
      proxy_timeout: intv("cfg-proxy-timeout", 25),
      min_ads: intv("cfg-min-ads", 6),
      fb_retries: intv("cfg-fb-retries", 2),
      max_profile_failures: intv("cfg-max-profile-failures", 10),
      max_proxy_rejects: intv("cfg-max-proxy-rejects", 50),
      manual_detect_seconds: intv("cfg-manual-detect", 5),
      manual_min_lifetime: intv("cfg-manual-min-lifetime", 15),
      manual_grace_seconds: intv("cfg-manual-grace", 30),
      session_min_seconds: intv("cfg-session-min", 120),
      session_max_seconds: intv("cfg-session-max", 300),
      read_pause_chance: floatv("cfg-read-chance", 0.22),
      read_pause_min: floatv("cfg-read-min", 3),
      read_pause_max: floatv("cfg-read-max", 12),
      ad_stare_chance: floatv("cfg-stare-chance", 0.30),
      ad_stare_min: floatv("cfg-stare-min", 6),
      ad_stare_max: floatv("cfg-stare-max", 16),
      keep_on_failure: $("#cfg-keep").checked,
      no_reconcile: $("#cfg-noreconcile").checked,
      run_id: val("cfg-run-id"),
      kernel_versions: val("cfg-kernel-versions"),
      kernel_timeout: intv("cfg-kernel-timeout", 900),
    },
    qa: {
      target: active,
      targets,
      entry: $("#cfg-entry").value,
      hub_url: val("cfg-hub-url"),
      url: null,
      fb_url: null,
      site_host: null,
      link_text: null,
      hover_keys: null,
      slow_scroll: null,
      min_seconds: null,
      max_seconds: null,
      hover_min: hoverMin === "" ? null : floatv("cfg-hover-min"),
      hover_max: hoverMax === "" ? null : floatv("cfg-hover-max"),
      allow_no_proxy: $("#cfg-allow-no-proxy").checked,
    },
    ui: {
      refresh_seconds: intv("cfg-refresh", 5),
    },
  };
}

$("#cfg-target").addEventListener("change", (ev) => {
  fillTargetFields(ev.target.value);
});

$("#settings-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    const res = await api("/api/config", {
      method: "PUT", body: JSON.stringify(collectSettings()),
    });
    S.config = res;
    renderSettings();
    scheduleStatus();
    toast("settings saved");
    refreshStatus();
  } catch (err) {
    toast(err.message, false);
  }
});

$("#btn-test-ads").onclick = async () => {
  const el = $("#test-ads-result");
  el.textContent = "testing…";
  try {
    const res = await api("/api/ads/health");
    el.textContent = res.ok ? "ok" : ("failed: " + (res.msg || "unknown"));
    el.style.color = res.ok ? "var(--green)" : "var(--red)";
  } catch (err) {
    el.textContent = "failed: " + err.message;
    el.style.color = "var(--red)";
  }
};

/* ------------------------------------------------------------------ boot */
async function loadConfig() {
  try {
    S.config = await api("/api/config");
    renderSettings();
  } catch (err) {
    toast("config load failed: " + err.message, false);
  }
}

function scheduleStatus() {
  if (S.statusTimer) clearInterval(S.statusTimer);
  const secs = Math.max(2, Number(S.config?.ui?.refresh_seconds) || 5);
  S.statusTimer = setInterval(refreshStatus, secs * 1000);
}

async function init() {
  await loadConfig();
  await refreshStatus();
  loadKernels();
  connectLogs();
  scheduleStatus();
  setInterval(() => { if (S.tab === "profiles") loadActive(); }, 5000);
}

init();
