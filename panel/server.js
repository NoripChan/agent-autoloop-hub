// Hub card panel: read state + answer/resolve via hub API (owner key read server-side, never sent to browser)
const { createPublicKey, verify } = require("node:crypto");
const http = require("http");
const fs = require("fs");

const HUB = process.env.HUB_PANEL_HUB_URL || "http://127.0.0.1:3350";
const PORT = Number(process.env.HUB_PANEL_PORT || 3351);
const CONFIG_FILE = process.env.HUB_PANEL_CONFIG_FILE || "/home/ubuntu/.agent-autoloop/config.json";
const INBOX_FILE = process.env.HUB_PANEL_INBOX_FILE || "/home/ubuntu/.agent-autoloop/work/muse-inbox/tasks.json";
const WORKBENCH_ROOT = process.env.HUB_PANEL_WORKBENCH_ROOT || "/home/ubuntu/agent-workbench";
const DB_FILE = process.env.HUB_PANEL_DB_FILE || "/home/ubuntu/.agent-autoloop/hub.db";

const accessTeam = process.env.HUB_PANEL_ACCESS_TEAM?.trim();
const accessIssuer = `https://${accessTeam}.cloudflareaccess.com`;
const accessAudiences = new Set((process.env.HUB_PANEL_ACCESS_AUD || "").split(",").map(a => a.trim()).filter(Boolean));
const accessEmail = process.env.HUB_PANEL_ACCESS_EMAIL?.trim().toLowerCase();
const accessEnabled = Boolean(accessTeam && accessAudiences.size && accessEmail);
const certsUrl = process.env.HUB_PANEL_ACCESS_CERTS_URL || accessIssuer + "/cdn-cgi/access/certs";
const CLOCK_SKEW_SECONDS = 60;
const KEY_TTL_MS = 60 * 60 * 1000;
let accessKeys = new Map();
let keysExpireAt = 0;
let pendingRefresh;

async function refreshAccessKeys() {
  const response = await fetch(certsUrl, { redirect: "error", signal: AbortSignal.timeout(5000) });
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error("certs unavailable");
  }
  const { keys } = await response.json();
  if (!Array.isArray(keys)) throw new Error("invalid certs");
  const next = new Map();
  for (const key of keys) {
    if (key.kty !== "RSA" || typeof key.kid !== "string" || !key.kid ||
        (key.alg && key.alg !== "RS256") || (key.use && key.use !== "sig")) continue;
    next.set(key.kid, createPublicKey({ key, format: "jwk" }));
  }
  if (!next.size) throw new Error("no signing keys");
  accessKeys = next;
  keysExpireAt = Date.now() + KEY_TTL_MS;
}

async function accessKey(kid) {
  if (!accessKeys.has(kid) || Date.now() >= keysExpireAt) {
    // 并发请求共享一次刷新。刷新失败时只允许使用之前缓存的同一 kid。
    pendingRefresh ??= refreshAccessKeys()
      .catch(() => console.warn("[panel] Access certs refresh failed"))
      .finally(() => { pendingRefresh = undefined; });
    await pendingRefresh;
  }
  return accessKeys.get(kid);
}

function decodeJwtPart(part) {
  const bytes = Buffer.from(part, "base64url");
  if (bytes.toString("base64url") !== part) throw new Error("invalid base64url");
  return bytes;
}

async function validAccess(req) {
  try {
    const assertions = req.headersDistinct["cf-access-jwt-assertion"];
    if (assertions?.length !== 1) return false;
    const parts = assertions[0].split(".");
    if (parts.length !== 3 || !parts.every(p => /^[A-Za-z0-9_-]+$/.test(p))) return false;
    const [header, payload, signature] = parts;
    const decoder = new TextDecoder("utf-8", { fatal: true });
    const { alg, kid } = JSON.parse(decoder.decode(decodeJwtPart(header)));
    if (alg !== "RS256" || typeof kid !== "string" || !kid) return false;
    const key = await accessKey(kid);
    if (!key || !verify("RSA-SHA256", Buffer.from(header + "." + payload), key, decodeJwtPart(signature)))
      return false;

    const { iss, aud, exp, nbf, email } = JSON.parse(decoder.decode(decodeJwtPart(payload)));
    const audiences = Array.isArray(aud) ? aud : [aud];
    const now = Date.now() / 1000;
    return iss === accessIssuer &&
      audiences.every(a => typeof a === "string") && audiences.some(a => accessAudiences.has(a)) &&
      Number.isFinite(exp) && exp > now - CLOCK_SKEW_SECONDS &&
      (nbf === undefined || (Number.isFinite(nbf) && nbf <= now + CLOCK_SKEW_SECONDS)) &&
      typeof email === "string" && email.toLowerCase() === accessEmail;
  } catch {
    return false;
  }
}

const owner = () => JSON.parse(fs.readFileSync(CONFIG_FILE, "utf8")).owner;

class PanelError extends Error {
  constructor(statusCode, message) {
    super(message);
    this.statusCode = statusCode;
  }
}

async function hub(path, { timeoutMs = 5000, ...opts } = {}) {
  const timeout = AbortSignal.timeout(timeoutMs);
  try {
    const r = await fetch(HUB + path, {
      ...opts,
      signal: opts.signal ? AbortSignal.any([timeout, opts.signal]) : timeout,
      redirect: "error",
      headers: { authorization: "Bearer " + owner(), "content-type": "application/json" }
    });
    if (!r.ok) {
      await r.body?.cancel();
      throw new Error("hub " + r.status);
    }
    return await r.json();
  } catch (e) {
    console.error("[panel] hub", path, e.message);
    throw new PanelError(502, "中台请求失败");
  }
}

const PANEL_DOMAINS = ["panel.noripchan.dpdns.org", "panel.noripchan.cv"];
const WRITE_HOSTS = new Set([...PANEL_DOMAINS, "127.0.0.1", "localhost"]);
const BODY_LIMIT = 16 * 1024;

async function readWriteBody(req) {
  const headers = req.headersDistinct;
  const host = /^([^:]+)(?::([0-9]{1,5}))?$/.exec(req.headers.host || "");
  if (headers.host?.length !== 1 || !host || !WRITE_HOSTS.has(host[1].toLowerCase()) || Number(host[2]) > 65535)
    throw new PanelError(403, "Forbidden");
  if (headers.origin && (headers.origin.length !== 1 || !PANEL_DOMAINS.some(d => req.headers.origin === "https://" + d)))
    throw new PanelError(403, "Forbidden");
  if (headers["content-type"]?.length !== 1 ||
      !/^application\/json(?:\s*;\s*charset\s*=\s*(?:[\w.-]+|"[\w.-]+"))?$/i.test(req.headers["content-type"]))
    throw new PanelError(415, "Expected application/json");

  const chunks = [];
  let size = 0;
  if (Number(req.headers["content-length"]) > BODY_LIMIT) throw new PanelError(413, "Payload too large");
  // 超限时保留连接以发出 413，响应后关闭，不再收集剩余数据。
  for await (const chunk of req.iterator({ destroyOnReturn: false })) {
    size += chunk.length;
    if (size > BODY_LIMIT) throw new PanelError(413, "Payload too large");
    chunks.push(chunk);
  }
  let data;
  try {
    data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks)));
  } catch {
    throw new PanelError(400, "Invalid JSON");
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) throw new PanelError(400, "Expected JSON object");
  return data;
}

function checkedString(value, max) {
  if (typeof value !== "string" || Array.from(value).length > max) throw new PanelError(400, "Invalid string");
  return value;
}

function cardPayload(action, { choice, text, reason = "" }) {
  if (action === "resolve") return { reason: checkedString(reason, 500) };
  if (choice === undefined) return { text: checkedString(text, 4000) };
  if (text !== undefined || !Number.isSafeInteger(choice) || choice < 0) throw new PanelError(400, "Invalid answer");
  return { choice };
}

async function resolveAll({ ids, reason = "全部已处理" }) {
  if (!Array.isArray(ids) || ids.length > 100) throw new PanelError(400, "Invalid ids");
  const requested = new Set(ids.filter(id => Number.isSafeInteger(id) && id > 0));
  const body = JSON.stringify({ reason: checkedString(reason, 500) });
  const signal = AbortSignal.timeout(30000);
  const s = await hub("/v1/state", { signal, timeoutMs: 15000 });
  // 只清请求的 id 里当前仍是通知卡的，决断卡和已处理/不存在的 id 一律不动
  const targets = (s.cards || []).filter(c => c.kind === "notice" && requested.has(Number(c.id)));
  const resolved = [], failed = [];
  for (const c of targets) {
    if (signal.aborted) break;
    try {
      await hub(`/v1/cards/${c.id}/resolve`, { method: "POST", body, signal });
      resolved.push(c.id);
    } catch (e) {
      if (signal.aborted) break;
      failed.push({ id: c.id, error: e.message });
    }
  }
  const unprocessed = targets.length - resolved.length - failed.length;
  return { resolved, failed, total: targets.length, unprocessed };
}

const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
}[c]));

const when = iso => {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime())
    ? String(iso)
    : d.toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
};

const svgIcon = (paths, size = 16) =>
  `<svg class="ico" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`;

const ICONS = {
  hub: svgIcon('<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/>', 18),
  refresh: svgIcon('<path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/>', 16),
  clock: svgIcon('<circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/>', 13),
  decision: svgIcon('<circle cx="12" cy="12" r="9"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>', 16),
  notice: svgIcon('<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/>', 16),
  cast: svgIcon('<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>', 16),
  inbox: svgIcon('<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>', 16),
  workbench: svgIcon('<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>', 16),
  search: svgIcon('<circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>', 16),
  recent: svgIcon('<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/>', 16),
  check: svgIcon('<polyline points="20 6 9 17 4 12"/>', 14),
  warn: svgIcon('<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>', 14)
};

function statusTone(raw) {
  const s = String(raw || "").toLowerCase();
  if (s === "needs-decision" || s === "waiting_decision" || s === "attention" || s === "warning" || s === "warn") return "tone-decision";
  if (s === "pending" || s === "queued" || s === "waiting" || s === "new" || s === "draft") return "tone-pending";
  if (s === "claimed" || s === "running" || s === "active" || s === "in_progress" || s === "in-progress" || s === "working" || s === "open") return "tone-claimed";
  if (s === "done" || s === "completed" || s === "success" || s === "succeeded" || s === "ok" || s === "finished" || s === "archived") return "tone-done";
  if (s === "decided" || s === "resolved") return "tone-decided";
  if (s === "failed" || s === "error" || s === "errored" || s === "timeout" || s === "cancelled" || s === "aborted") return "tone-failed";
  if (s === "notice" || s === "info") return "tone-notice";
  return "tone-neutral";
}

function badgeHtml(text, tone) {
  return `<span class="badge ${tone}"><span class="dot" aria-hidden="true"></span><span>${esc(text)}</span></span>`;
}

// 卡片正文全文显示：不再用固定高度内滚动框（手机上看不出能滚、像被截断）。
// 长文默认展开全文，只给一个可收起的按钮；短文直接全文。
function bodyHtml(text) {
  const raw = String(text ?? "");
  if (!raw.trim()) return "";
  const long = raw.length > 600 || raw.split("\n").length > 14;
  if (!long) return `<pre class="card-body">${esc(raw)}</pre>`;
  const label = `全文 · 共 ${raw.length} 字`;
  return `<div class="card-body-wrap"><pre class="card-body">${esc(raw)}</pre>`
    + `<button type="button" class="btn btn-ghost body-toggle" aria-expanded="true"`
    + ` data-expand-label="展开${label}" data-collapse-label="收起${label}"`
    + ` onclick="toggleBody(this)">收起${label}</button></div>`;
}

function cardHtml(c, mode) {
  const isNumericId = /^\d+$/.test(String(c.id ?? ""));
  const cid = isNumericId ? String(c.id) : esc(c.id);
  const cidArg = isNumericId ? String(c.id) : esc(JSON.stringify(String(c.id ?? "")));
  const isNotice = c.kind === "notice";
  const tone = mode === "done" ? "tone-done" : (isNotice ? "tone-notice" : "tone-decision");
  const kindLabel = isNotice ? "通知" : (c.kind === "decision" ? "决断" : (c.kind || "决断"));
  const badgeText = c.kind && kindLabel !== c.kind ? `${kindLabel} · ${c.kind}` : kindLabel;
  const timeText = when(c.createdAt);

  const opts = (c.options || []).map((o, i) =>
    mode === "open" && !isNotice
      ? `<button type="button" class="btn btn-option" onclick="act(${cidArg},'answer',{choice:${i}},this)">${esc(o)}</button>`
      : ""
  ).join("");
  const resolveBtn = mode === "open"
    ? `<button type="button" class="btn btn-ghost" onclick="resolveCard(${cidArg},this)">结案</button>`
    : "";
  const actionsRow = (opts || resolveBtn)
    ? `<div class="row action-row">${opts}${resolveBtn}</div>`
    : "";
  const answerText = mode === "open" && !isNotice
    ? `<div class="row input-row"><input id="t${cid}" type="text" placeholder="或写别的想法…" aria-label="输入回复内容" onkeydown="if(event.key==='Enter'){event.preventDefault();act(${cidArg},'answer',{text:this.value},this)}"><button type="button" class="btn btn-submit" onclick="act(${cidArg},'answer',{text:document.getElementById('t${cid}').value},this)">提交</button></div>`
    : "";

  const choice = c.choice != null && c.options?.[c.choice]
    ? `<div class="result">${ICONS.check}<span><b>已选：</b>${esc(c.options[c.choice])}</span></div>`
    : "";
  const result = c.result
    ? `<div class="result">${ICONS.check}<span><b>结果：</b>${esc(c.result)}</span></div>`
    : "";

  return `<article class="card ${tone}">
<header class="card-head">
  <div class="card-title-wrap">
    <span class="card-id">#${cid}</span>
    <b class="card-title">${esc(c.title || "未命名卡片")}</b>
  </div>
  <div class="card-meta">
    ${badgeHtml(badgeText, tone)}
    ${mode === "done" ? badgeHtml("已处理", "tone-decided") : ""}
    ${timeText ? `<span class="meta-time">${ICONS.clock}<span>${esc(timeText)}</span></span>` : ""}
  </div>
</header>
${bodyHtml(c.text)}${choice}${result}${actionsRow}${answerText}
</article>`;
}

function workbenchHtml() {
  const root = WORKBENCH_ROOT;
  const tasks = [];
  let total = 0;
  const walk = (dir, depth) => {
    let entries = [];
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch { return; }
    for (const e of entries) {
      const p = dir + "/" + e.name;
      if (e.isDirectory()) { if (depth < 4) walk(p, depth + 1); }
      else { try { total += fs.statSync(p).size; } catch {} }
    }
  };
  walk(root, 0);
  const scan = (dir) => {
    let entries = [];
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch { return; }
    for (const e of entries) {
      if (!e.isDirectory()) continue;
      const mp = dir + "/" + e.name + "/manifest.json";
      if (fs.existsSync(mp)) {
        try { tasks.push(JSON.parse(fs.readFileSync(mp, "utf8"))); } catch {}
      } else scan(dir + "/" + e.name);
    }
  };
  scan(root + "/tasks");
  scan(root + "/archive");
  tasks.sort((a, b) => String(b.updated_at ?? "").localeCompare(String(a.updated_at ?? "")));

  const kb = n => n >= 1073741824 ? (n / 1073741824).toFixed(2) + "GB"
    : n >= 1048576 ? (n / 1048576).toFixed(1) + "MB" : (n / 1024).toFixed(1) + "KB";
  const quotaBytes = 20 * 1073741824;
  const pct = Math.min(100, Math.max(0, (total / quotaBytes) * 100));
  const meterTone = pct >= 90 ? "tone-failed" : pct >= 75 ? "tone-decision" : "tone-done";

  const meterHtml = `<div class="storage-box ${meterTone}">
  <div class="storage-head">
    <span class="storage-label">总占用 ${esc(kb(total))} / 20GB</span>
    <span class="storage-pct">${pct.toFixed(1)}%</span>
  </div>
  <div class="storage-track" role="progressbar" aria-valuenow="${pct.toFixed(1)}" aria-valuemin="0" aria-valuemax="100" aria-label="工作台存储占用">
    <div class="storage-fill" style="width:${pct.toFixed(2)}%"></div>
  </div>
</div>`;

  const items = tasks.slice(0, 20).map(t => {
    const authors = [...new Set((t.files || []).map(f => f && f.author).filter(Boolean))].join(", ");
    const st = t.status || "unknown";
    const tone = statusTone(st);
    const timeText = when(t.updated_at);
    const warn = t.cleanup_warned_at && !t.cleanup_done_at
      ? `<div class="warn-banner">${ICONS.warn}<span>已发清理提醒</span></div>`
      : "";
    return `<article class="card ${tone}">
<header class="card-head">
  <div class="card-title-wrap">
    <b class="card-title">${esc(t.title || t.task_id)}</b>
  </div>
  <div class="card-meta">
    ${badgeHtml(st, tone)}
    ${timeText ? `<span class="meta-time">${ICONS.clock}<span>${esc(timeText)}</span></span>` : ""}
  </div>
</header>
<div class="meta-pills">
  <span class="mono-pill">${esc(t.task_id)}</span>
  <span class="meta-pill">${(t.files || []).length} 个文件</span>
  ${authors ? `<span class="meta-pill">作者：${esc(authors)}</span>` : ""}
</div>${warn}
</article>`;
  }).join("") || '<p class="empty">暂无工作台任务</p>';

  return { count: tasks.length, html: meterHtml + items };
}

function museInboxHtml() {
  const FINISHED_STATUSES = new Set(["done", "decided", "failed"]);
  const INITIAL_FINISHED_LIMIT = 10;

  let tasks = [];
  try {
    const d = JSON.parse(fs.readFileSync(INBOX_FILE, "utf8"));
    tasks = Object.values(d.tasks || {});
  } catch {}
  tasks.sort((a, b) => (b.created_at || 0) - (a.created_at || 0));

  const labels = MUSE_LABELS;
  const statusLabels = INBOX_STATUS_LABELS;

  const counts = {};
  for (const t of tasks) counts[t.status] = (counts[t.status] || 0) + 1;
  // 标准状态全显示（含 0 件，点了有明确空提示）；未知状态也补一个标签，免得任务被藏起来
  const extra = [...new Set(tasks.map(t => t.status).filter(st => st && !(st in statusLabels)))];
  const statuses = [...Object.keys(statusLabels), ...extra];

  const chip = (value, zhLabel, codeLabel, count, tone) =>
    `<button type="button" class="chip ${tone}${value === "all" ? " active" : ""}" data-inbox-filter="${esc(value)}" aria-pressed="${value === "all"}"><span class="chip-dot" aria-hidden="true"></span><span>${esc(zhLabel)}</span>${codeLabel ? `<span class="chip-code">${esc(codeLabel)}</span>` : ""}<span class="chip-count">${count}</span></button>`;

  const chips = `<div class="chips" role="group" aria-label="按状态筛选 Muse 投递箱任务">`
    + chip("all", "全部", "", tasks.length, "tone-all")
    + statuses.map(st => chip(st, statusLabels[st] || st, statusLabels[st] ? st : "", counts[st] || 0, statusTone(st))).join("")
    + `</div>`;

  // 全部任务都渲染（筛选要能筛到老任务），但已结默认折叠且只显示最近 10 件，
  // 其余已结卡片先 hidden，点「显示更多已结任务」逐批放出；未结永远全显、默认展开。
  let shownCount = 0;
  let finishedSeen = 0;
  let finishedShown = 0;
  let finishedHidden = 0;

  const items = tasks.map((t, idx) => {
    const who = labels[t.claimed_by] || labels[t.assignee] || t.assignee || "";
    const assigneeLabel = t.assignee ? (labels[t.assignee] || t.assignee) : "未指定";
    let whenText = "";
    if (t.created_at) {
      const dt = new Date(t.created_at * 1000);
      if (!Number.isNaN(dt.getTime())) whenText = when(dt.toISOString());
    }
    const st = t.status || "";
    const isFinished = FINISHED_STATUSES.has(st);
    const tone = statusTone(st);
    const statusText = statusLabels[st] ? statusLabels[st] + "（" + st + "）" : (st || "未知");
    const detailRaw = t.detail ? String(t.detail) : "";
    const outcomeRaw = t.outcome ? String(t.outcome) : "";

    let cardHidden = false;
    if (isFinished) {
      finishedSeen += 1;
      if (finishedSeen <= INITIAL_FINISHED_LIMIT) {
        finishedShown += 1;
        shownCount += 1;
      } else {
        finishedHidden += 1;
        cardHidden = true;
      }
    } else {
      shownCount += 1;
    }

    const bodyId = `inbox-body-${idx}`;
    const toggleText = isFinished ? "展开详情" : "收起详情";
    const expandedAttr = isFinished ? "false" : "true";

    return `<article class="card inbox-card ${tone}${isFinished ? " is-collapsed" : ""}" data-inbox-status="${esc(st)}" data-inbox-finished="${isFinished ? "1" : "0"}"${cardHidden ? " hidden" : ""}>
<header class="card-head">
  <div class="card-title-wrap">
    <b class="card-title">${esc(t.title || t.id)}</b>
  </div>
  <div class="card-meta">
    ${badgeHtml(statusText, tone)}
    ${whenText ? `<span class="meta-time">${ICONS.clock}<span>${esc(whenText)}</span></span>` : ""}
    <button type="button" class="btn btn-ghost inbox-toggle" aria-expanded="${expandedAttr}" aria-controls="${bodyId}" onclick="toggleInboxCard(this)">${toggleText}</button>
  </div>
</header>
<div class="inbox-card-body" id="${bodyId}"${isFinished ? " hidden" : ""}>
<div class="meta-pills">
  <span class="mono-pill">${esc(t.id)}</span>
  <span class="meta-pill">指派：${esc(assigneeLabel)}</span>
  ${t.claimed_by ? `<span class="meta-pill">领取：${esc(who)}</span>` : ""}
  ${t.created_by ? `<span class="meta-pill">投递：${esc(t.created_by)}</span>` : ""}
</div>
${bodyHtml(detailRaw)}
${outcomeRaw ? `<div class="result">${ICONS.check}<span><b>结果：</b>${esc(outcomeRaw)}</span></div>` : ""}
</div>
</article>`;
  }).join("");

  const noteText = `显示 ${shownCount} / ${tasks.length} 件，未结全显、已结显示最近 ${finishedShown} 件`
    + (finishedHidden > 0 ? `，还有 ${finishedHidden} 件已结未显示` : "")
    + "；点上面的标签按状态筛选";

  const html = chips
    + `<p class="filter-note" id="inbox-filter-note">${esc(noteText)}</p>`
    + `<div id="inbox-items">${items}</div>`
    + `<button type="button" class="btn btn-ghost" id="inbox-load-more" onclick="loadMoreInbox()"${finishedHidden > 0 ? "" : " hidden"}>显示更多已结任务（还有 ${finishedHidden} 件）</button>`
    + `<p class="empty" id="inbox-filter-empty"${shownCount ? " hidden" : ""}>该状态暂无任务</p>`;

  return { count: tasks.length, html };
}

// ---- 全历史搜索（通知卡 / 决断卡 / 派单任务）----
// 面板首页只加载未处理卡 + 最近 20 张已处理 + 最近派活，搜历史必须查全量。
// 这里只读打开中台 hub.db 的 projections（卡片与派活运行），投递箱派单读 tasks.json，
// 三路合并按时间倒序分页。只读连接、不写库；搜索结果不带结案/决断按钮，防误点历史卡。
const MUSE_LABELS = {
  "muse-outlook": "Muse（本机）",
  "colleague-muse": "同事 Muse（Noripchan）",
  "muse-noripchan4": "第三台 Muse（noripchan4）",
  "any": "任一 Muse"
};
const INBOX_STATUS_LABELS = {
  "pending": "待领取",
  "claimed": "处理中",
  "done": "已完成",
  "needs-decision": "需要决断",
  "decided": "已决断",
  "failed": "失败"
};
const SEARCH_TYPES = ["notice", "decision", "dispatch"];
const SEARCH_BODY_CAP = 4000;
const SEARCH_RESULT_CAP = 2000;

const capText = (s, cap) => {
  const raw = String(s ?? "");
  return raw.length > cap ? raw.slice(0, cap) + "\n…（搜索结果已截断，全文见原栏目/中台记录）" : raw;
};
const likePattern = s => "%" + String(s).replace(/[\\%_]/g, c => "\\" + c) + "%";

// 接收人输入可能是中文叫法（同事/本机/第三台/任一），映射回投递箱的 assignee 代号
function recipientAliases(recipient) {
  const r = String(recipient || "").trim().toLowerCase();
  if (!r) return [];
  return Object.entries(MUSE_LABELS)
    .filter(([id, label]) => id.toLowerCase().includes(r) || label.toLowerCase().includes(r))
    .map(([id]) => id);
}

function searchError(message) {
  const e = new Error(message);
  e.statusCode = 400;
  return e;
}

// 时间段按北京时间（Asia/Shanghai，UTC+8 无夏令时）解释。
// 开始含该分钟，结束含该分钟整分钟（或整天），内部转成 UTC ISO 做字符串比较。
function parseSearchBoundary(value, isEnd) {
  const v = String(value || "").trim();
  if (!v) return null;
  let ms;
  if (/^\d{4}-\d{2}-\d{2}$/.test(v)) {
    ms = Date.parse(v + "T00:00:00+08:00");
    if (isEnd) ms += 86400_000;
  } else if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(v)) {
    ms = Date.parse(v + ":00+08:00");
    if (isEnd) ms += 60_000;
  } else {
    ms = Date.parse(v);
  }
  if (Number.isNaN(ms)) throw searchError("时间格式不正确：" + v);
  return ms;
}

function parseSearchParams(params) {
  const q = String(params.get("q") || "").trim().slice(0, 100);
  const recipient = String(params.get("recipient") || "").trim().slice(0, 100);
  const typesRaw = String(params.get("types") || "").split(",").map(s => s.trim()).filter(Boolean);
  const types = typesRaw.length ? [...new Set(typesRaw.filter(t => SEARCH_TYPES.includes(t)))] : [...SEARCH_TYPES];
  if (!types.length) throw searchError("至少选一种类型（通知卡 / 决断卡 / 派单任务）");
  const fromMs = parseSearchBoundary(params.get("from"), false);
  const toMs = parseSearchBoundary(params.get("to"), true);
  if (fromMs !== null && toMs !== null && fromMs >= toMs) throw searchError("开始时间必须早于结束时间");
  function pageInteger(name, fallback, min, max) {
    const raw = params.get(name);
    if (raw === null) return fallback;
    if (!/^-?\d+$/.test(raw)) throw searchError(name + " 必须是整数");
    return Math.min(max, Math.max(min, Number(raw)));
  }
  const limit = pageInteger("limit", 50, 1, 100);
  const offset = pageInteger("offset", 0, 0, 2000);
  return { q, recipient, types, fromMs, toMs, limit, offset };
}

function openSearchDb() {
  const { DatabaseSync } = require("node:sqlite");
  return new DatabaseSync(DB_FILE, { readOnly: true });
}

const J = f => `json_extract(data,'$.${f}')`;
function likeAny(fields, pattern, args) {
  const clause = fields.map(f => `CAST(COALESCE(${J(f)},'') AS TEXT) LIKE ? ESCAPE '\\'`).join(" OR ");
  for (const _ of fields) args.push(pattern);
  return `(${clause})`;
}

// 卡片（notice / decision 两类分开查，分别计数）
function searchCards(db, type, p, fetchLimit) {
  const args = [];
  const where = ["collection='cards'"];
  where.push(type === "notice" ? `${J("kind")}='notice'` : `${J("kind")}<>'notice'`);
  if (p.q) where.push(likeAny(["title", "text", "result", "answer", "options", "rule", "agent", "by", "source", "id"], likePattern(p.q), args));
  if (p.recipient) {
    const aliases = recipientAliases(p.recipient);
    const parts = [likeAny(["agent", "rule", "source", "by"], likePattern(p.recipient), args)];
    if (aliases.length) {
      parts.push(`${J("agent")} IN (${aliases.map(() => "?").join(",")})`);
      args.push(...aliases);
    }
    where.push(`(${parts.join(" OR ")})`);
  }
  if (p.fromMs !== null) { where.push(`${J("created_at")}>=?`); args.push(new Date(p.fromMs).toISOString()); }
  if (p.toMs !== null) { where.push(`${J("created_at")}<?`); args.push(new Date(p.toMs).toISOString()); }
  const sql = `SELECT ${J("id")} id, ${J("kind")} kind, ${J("state")} state, ${J("title")} title,
      ${J("text")} text, ${J("options")} options, ${J("choice")} choice, ${J("answer")} answer,
      ${J("by")} by, ${J("result")} result, ${J("rule")} rule, ${J("source")} source,
      ${J("agent")} agent, ${J("created_at")} created_at, COUNT(*) OVER () total
    FROM projections WHERE ${where.join(" AND ")}
    ORDER BY ${J("created_at")} DESC, ${J("id")} DESC LIMIT ?`;
  const rows = db.prepare(sql).all(...args, fetchLimit);
  const items = rows.map(r => {
    let options = [];
    try { options = JSON.parse(r.options || "[]"); } catch {}
    const chosen = r.choice != null && options[r.choice] ? "已选：" + options[r.choice] : "";
    const result = [chosen, r.answer ? "回复：" + r.answer : "", r.result ? "结果：" + r.result : ""].filter(Boolean).join("\n");
    return {
      type, subtype: "card", id: "#" + r.id, title: r.title || "未命名卡片",
      body: capText(r.text, SEARCH_BODY_CAP), result: capText(result, SEARCH_RESULT_CAP),
      state: r.state || "", createdAt: r.created_at,
      recipient: r.agent || r.rule || r.source || "",
      meta: [r.rule ? "规则：" + r.rule : "", r.source ? "来源：" + r.source : "", r.by ? "处理人：" + r.by : ""].filter(Boolean)
    };
  });
  return { items, total: rows.length ? Number(rows[0].total) : 0 };
}

// 派活运行记录（中台 runs，含巡检/看门狗等全部执行器）
function searchRuns(db, p, fetchLimit) {
  const args = [];
  const where = ["collection='runs'"];
  if (p.q) where.push(likeAny(["rule", "agent", "summary", "error", "state", "id"], likePattern(p.q), args));
  if (p.recipient) {
    const aliases = recipientAliases(p.recipient);
    const parts = [likeAny(["agent", "rule"], likePattern(p.recipient), args)];
    if (aliases.length) {
      parts.push(`${J("agent")} IN (${aliases.map(() => "?").join(",")})`);
      args.push(...aliases);
    }
    where.push(`(${parts.join(" OR ")})`);
  }
  if (p.fromMs !== null) { where.push(`${J("created_at")}>=?`); args.push(new Date(p.fromMs).toISOString()); }
  if (p.toMs !== null) { where.push(`${J("created_at")}<?`); args.push(new Date(p.toMs).toISOString()); }
  const sql = `SELECT ${J("id")} id, ${J("rule")} rule, ${J("agent")} agent, ${J("state")} state,
      ${J("attempts")} attempts, ${J("created_at")} created_at, ${J("finished_at")} finished_at,
      ${J("summary")} summary, ${J("error")} error, COUNT(*) OVER () total
    FROM projections WHERE ${where.join(" AND ")}
    ORDER BY ${J("created_at")} DESC, ${J("id")} DESC LIMIT ?`;
  const rows = db.prepare(sql).all(...args, fetchLimit);
  const items = rows.map(r => ({
    type: "dispatch", subtype: "run", id: "运行 #" + r.id, title: r.rule || "派活任务",
    body: capText(r.summary || r.error || "", SEARCH_BODY_CAP),
    result: r.error && r.summary ? capText("报错：" + r.error, SEARCH_RESULT_CAP) : "",
    state: r.state || "", createdAt: r.created_at,
    recipient: r.agent || "",
    meta: ["执行器：" + (r.agent || "未知"), r.attempts > 1 ? "尝试 " + r.attempts + " 次" : "",
      r.finished_at ? "完成：" + when(r.finished_at) : ""].filter(Boolean)
  }));
  return { items, total: rows.length ? Number(rows[0].total) : 0 };
}

// Muse 投递箱派单（tasks.json 全量）
function searchInbox(p, fetchLimit) {
  let tasks = [];
  try {
    const d = JSON.parse(fs.readFileSync(INBOX_FILE, "utf8"));
    tasks = Object.values(d.tasks || {});
  } catch {}
  const q = p.q.toLowerCase();
  const recipient = p.recipient.toLowerCase();
  const aliases = recipientAliases(p.recipient);
  const matched = tasks.filter(t => {
    const createdMs = t.created_at ? t.created_at * 1000 : null;
    if (p.fromMs !== null && (createdMs === null || createdMs < p.fromMs)) return false;
    if (p.toMs !== null && (createdMs === null || createdMs >= p.toMs)) return false;
    if (q) {
      const hay = [t.id, t.title, t.detail, t.outcome, t.assignee, t.claimed_by, t.status,
        MUSE_LABELS[t.assignee], MUSE_LABELS[t.claimed_by]].filter(Boolean).join("\n").toLowerCase();
      if (!hay.includes(q)) return false;
    }
    if (recipient) {
      const fields = [t.assignee, t.claimed_by, t.created_by, MUSE_LABELS[t.assignee], MUSE_LABELS[t.claimed_by]]
        .filter(Boolean).join("\n").toLowerCase();
      if (!fields.includes(recipient) && !aliases.includes(t.assignee) && !aliases.includes(t.claimed_by)) return false;
    }
    return true;
  });
  matched.sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
  const items = matched.slice(0, fetchLimit).map(t => ({
    type: "dispatch", subtype: "inbox", id: t.id, title: t.title || t.id,
    body: capText(t.detail, SEARCH_BODY_CAP), result: capText(t.outcome, SEARCH_RESULT_CAP),
    state: INBOX_STATUS_LABELS[t.status] ? INBOX_STATUS_LABELS[t.status] + "（" + t.status + "）" : (t.status || ""),
    createdAt: t.created_at ? new Date(t.created_at * 1000).toISOString() : "",
    recipient: MUSE_LABELS[t.claimed_by] || MUSE_LABELS[t.assignee] || t.assignee || "",
    meta: ["指派：" + (MUSE_LABELS[t.assignee] || t.assignee || "未指定"),
      t.claimed_by ? "领取：" + (MUSE_LABELS[t.claimed_by] || t.claimed_by) : "",
      t.created_by ? "投递：" + t.created_by : ""].filter(Boolean)
  }));
  return { items, total: matched.length };
}

function searchHistory(params) {
  const p = parseSearchParams(params);
  const fetchLimit = p.offset + p.limit;
  const counts = { notice: null, decision: null, dispatch: null };
  let items = [];
  let warning = "";
  const needDb = p.types.some(t => t === "notice" || t === "decision" || t === "dispatch");
  let db = null;
  if (needDb) {
    try { db = openSearchDb(); } catch (e) { warning = "历史库不可用（" + String(e.message || e) + "），卡片与派活结果缺失"; }
  }
  try {
    if (db && p.types.includes("notice")) {
      const r = searchCards(db, "notice", p, fetchLimit);
      counts.notice = r.total; items.push(...r.items);
    }
    if (db && p.types.includes("decision")) {
      const r = searchCards(db, "decision", p, fetchLimit);
      counts.decision = r.total; items.push(...r.items);
    }
    if (p.types.includes("dispatch")) {
      const inbox = searchInbox(p, fetchLimit);
      let runsTotal = null;
      if (db) {
        const runs = searchRuns(db, p, fetchLimit);
        runsTotal = runs.total; items.push(...runs.items);
      }
      items.push(...inbox.items);
      counts.dispatch = runsTotal === null ? inbox.total : runsTotal + inbox.total;
      counts.dispatchInbox = inbox.total;
      counts.dispatchRuns = runsTotal;
    }
  } finally {
    if (db) { try { db.close(); } catch {} }
  }
  items.sort((a, b) => String(b.createdAt).localeCompare(String(a.createdAt)));
  const total = SEARCH_TYPES.reduce((sum, t) => sum + (counts[t] || 0), 0);
  const pageItems = items.slice(p.offset, fetchLimit);
  const nextOffset = p.offset + pageItems.length;
  return {
    ok: true, q: p.q, recipient: p.recipient, types: p.types,
    limit: p.limit, offset: p.offset, total, counts, warning,
    items: pageItems, nextOffset, hasMore: pageItems.length > 0 && nextOffset < total && nextOffset <= 2000
  };
}

// 接收人候选（下拉提示）：三台 Muse + 历史里出现过的执行器/来源/处理人，缓存 10 分钟
let recipientsCache = { at: 0, data: null };
function searchRecipients() {
  if (recipientsCache.data && Date.now() - recipientsCache.at < 600_000) return recipientsCache.data;
  const groups = [
    { label: "Muse（派单接收人）", options: Object.entries(MUSE_LABELS).map(([value, label]) => ({ value, label })) },
    { label: "执行器 / 来源 Agent", options: [] },
    { label: "卡片处理人", options: [] }
  ];
  try {
    const db = openSearchDb();
    try {
      const agents = db.prepare(
        `SELECT DISTINCT ${J("agent")} v FROM projections WHERE collection IN ('cards','runs') AND ${J("agent")} IS NOT NULL ORDER BY v`
      ).all().map(r => String(r.v)).filter(Boolean);
      groups[1].options = agents.map(v => ({ value: v, label: v }));
      const bys = db.prepare(
        `SELECT DISTINCT ${J("by")} v FROM projections WHERE collection='cards' AND ${J("by")} IS NOT NULL ORDER BY v`
      ).all().map(r => String(r.v)).filter(Boolean);
      groups[2].options = bys.map(v => ({ value: v, label: v }));
    } finally { try { db.close(); } catch {} }
  } catch {}
  const data = { ok: true, groups: groups.filter(g => g.options.length) };
  recipientsCache = { at: Date.now(), data };
  return data;
}


async function page() {
  const s = await hub("/v1/state", { timeoutMs: 15000 });
  const open = s.cards || [];
  const decisions = open.filter(c => c.kind !== "notice");
  const notices = open.filter(c => c.kind === "notice");
  // 全部已处理只清页面上已显示的通知（数字 id），点击后新到的通知不会被误清
  const noticeIds = notices.filter(c => /^\d+$/.test(String(c.id ?? ""))).map(c => Number(c.id));
  const recent = (s.recentCards || []).slice(0, 20);
  const castRuns = (s.runs || [])
    .filter(r => String(r.agent || "").startsWith("cast-") || r.agent === "gcp2-command")
    .slice(0, 20);

  const castHtml = castRuns.map(r => {
    const tone = statusTone(r.state);
    const timeText = when(r.createdAt);
    return `<article class="card ${tone}">
<header class="card-head">
  <div class="card-title-wrap">
    <b class="card-title">${esc(r.rule || "派活任务")}</b>
  </div>
  <div class="card-meta">
    ${badgeHtml(r.state || "running", tone)}
    ${timeText ? `<span class="meta-time">${ICONS.clock}<span>${esc(timeText)}</span></span>` : ""}
  </div>
</header>
${bodyHtml(r.summary || r.error || "执行中…")}
</article>`;
  }).join("") || '<p class="empty">暂无派活任务</p>';

  const wb = workbenchHtml();
  const inbox = museInboxHtml();
  const generatedAt = when(new Date().toISOString());

  const navItem = (href, icon, label, count, alert) =>
    `<a class="nav-pill${alert ? " is-alert" : ""}" href="${href}">${icon}<span>${label}</span><span class="nav-count">${count}</span></a>`;

  return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>中台卡片面板</title>
<style>
:root {
  color-scheme: dark light;
  --bg: #0b0f17;
  --bg-elevated: #111827;
  --card-bg: #161f30;
  --card-bg-hover: #1a2538;
  --surface-muted: #0d131f;
  --input-bg: #0b101b;
  --border: rgba(148, 163, 184, 0.16);
  --border-strong: rgba(148, 163, 184, 0.30);
  --text: #f1f5f9;
  --text-secondary: #cbd5e1;
  --text-muted: #94a3b8;
  --accent: #2563eb;
  --accent-hover: #1d4ed8;
  --accent-soft-bg: rgba(59, 130, 246, 0.16);
  --accent-soft-border: rgba(96, 165, 250, 0.42);
  --accent-soft-text: #93c5fd;
  --focus-ring: #60a5fa;
  --shadow: 0 10px 30px -12px rgba(0, 0, 0, 0.55);
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
  --sans: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;

  --result-bg: rgba(16, 185, 129, 0.12);
  --result-border: rgba(52, 211, 153, 0.36);
  --result-text: #6ee7b7;
  --warn-bg: rgba(245, 158, 11, 0.14);
  --warn-border: rgba(251, 191, 36, 0.42);
  --warn-text: #fcd34d;
  --alert-bg: #b91c1c;
  --alert-text: #ffffff;
  --clear-bg: rgba(16, 185, 129, 0.15);
  --clear-border: rgba(52, 211, 153, 0.38);
  --clear-text: #6ee7b7;
}

.tone-all { --t-bg: rgba(59, 130, 246, 0.15); --t-border: rgba(96, 165, 250, 0.42); --t-text: #93c5fd; --t-dot: #60a5fa; --t-active: #1d4ed8; }
.tone-pending { --t-bg: rgba(99, 102, 241, 0.16); --t-border: rgba(129, 140, 248, 0.44); --t-text: #a5b4fc; --t-dot: #818cf8; --t-active: #4338ca; }
.tone-claimed { --t-bg: rgba(6, 182, 212, 0.15); --t-border: rgba(34, 211, 238, 0.42); --t-text: #67e8f9; --t-dot: #22d3ee; --t-active: #0e7490; }
.tone-done { --t-bg: rgba(16, 185, 129, 0.15); --t-border: rgba(52, 211, 153, 0.42); --t-text: #6ee7b7; --t-dot: #34d399; --t-active: #047857; }
.tone-decision { --t-bg: rgba(245, 158, 11, 0.16); --t-border: rgba(251, 191, 36, 0.48); --t-text: #fcd34d; --t-dot: #fbbf24; --t-active: #b45309; }
.tone-decided { --t-bg: rgba(139, 92, 246, 0.16); --t-border: rgba(167, 139, 250, 0.44); --t-text: #c4b5fd; --t-dot: #a78bfa; --t-active: #6d28d9; }
.tone-failed { --t-bg: rgba(239, 68, 68, 0.16); --t-border: rgba(248, 113, 113, 0.48); --t-text: #fca5a5; --t-dot: #f87171; --t-active: #b91c1c; }
.tone-notice { --t-bg: rgba(14, 165, 233, 0.15); --t-border: rgba(56, 189, 248, 0.44); --t-text: #7dd3fc; --t-dot: #38bdf8; --t-active: #0369a1; }
.tone-neutral { --t-bg: rgba(148, 163, 184, 0.14); --t-border: rgba(148, 163, 184, 0.34); --t-text: #cbd5e1; --t-dot: #94a3b8; --t-active: #334155; }

@media (prefers-color-scheme: light) {
  :root {
    --bg: #f1f5f9;
    --bg-elevated: #ffffff;
    --card-bg: #f8fafc;
    --card-bg-hover: #f1f5f9;
    --surface-muted: #f1f5f9;
    --input-bg: #ffffff;
    --border: #dde4ee;
    --border-strong: #c4d0df;
    --text: #0f172a;
    --text-secondary: #334155;
    --text-muted: #475569;
    --accent: #1d4ed8;
    --accent-hover: #1e40af;
    --accent-soft-bg: #eff6ff;
    --accent-soft-border: #93c5fd;
    --accent-soft-text: #1e40af;
    --focus-ring: #2563eb;
    --shadow: 0 4px 18px -6px rgba(15, 23, 42, 0.10);

    --result-bg: #ecfdf5;
    --result-border: #6ee7b7;
    --result-text: #065f46;
    --warn-bg: #fffbeb;
    --warn-border: #fcd34d;
    --warn-text: #92400e;
    --alert-bg: #b91c1c;
    --alert-text: #ffffff;
    --clear-bg: #ecfdf5;
    --clear-border: #6ee7b7;
    --clear-text: #065f46;
  }

  .tone-all { --t-bg: #eff6ff; --t-border: #93c5fd; --t-text: #1e40af; --t-dot: #2563eb; --t-active: #1d4ed8; }
  .tone-pending { --t-bg: #eef2ff; --t-border: #a5b4fc; --t-text: #3730a3; --t-dot: #4f46e5; --t-active: #4338ca; }
  .tone-claimed { --t-bg: #ecfeff; --t-border: #67e8f9; --t-text: #155e75; --t-dot: #0891b2; --t-active: #0e7490; }
  .tone-done { --t-bg: #ecfdf5; --t-border: #6ee7b7; --t-text: #065f46; --t-dot: #059669; --t-active: #047857; }
  .tone-decision { --t-bg: #fffbeb; --t-border: #fcd34d; --t-text: #92400e; --t-dot: #d97706; --t-active: #b45309; }
  .tone-decided { --t-bg: #f5f3ff; --t-border: #c4b5fd; --t-text: #5b21b6; --t-dot: #7c3aed; --t-active: #6d28d9; }
  .tone-failed { --t-bg: #fef2f2; --t-border: #fca5a5; --t-text: #991b1b; --t-dot: #dc2626; --t-active: #b91c1c; }
  .tone-notice { --t-bg: #f0f9ff; --t-border: #7dd3fc; --t-text: #075985; --t-dot: #0284c7; --t-active: #0369a1; }
  .tone-neutral { --t-bg: #f1f5f9; --t-border: #cbd5e1; --t-text: #334155; --t-dot: #64748b; --t-active: #334155; }
}

*, *::before, *::after { box-sizing: border-box; }
html { scroll-behavior: smooth; max-width: 100%; overflow-x: hidden; overflow-x: clip; }
body {
  margin: 0;
  padding: 0;
  max-width: 100%;
  overflow-x: hidden;
  overflow-x: clip;
  background: var(--bg);
  color: var(--text);
  font-family: var(--sans);
  font-size: 14px;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}
body.is-busy { cursor: progress; }
.btn:disabled { opacity: 0.55; cursor: wait; }
body.is-busy .topbar { opacity: 0.92; }

@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
  *, *::before, *::after { transition: none !important; animation: none !important; }
}

:focus-visible {
  outline: 2px solid var(--focus-ring);
  outline-offset: 2px;
}

.ico { display: inline-block; vertical-align: middle; flex-shrink: 0; }

main.shell {
  width: 100%;
  max-width: 1400px;
  margin: 0 auto;
  padding: 20px 24px 48px;
}

.topbar {
  background: var(--bg-elevated);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 18px 20px 14px;
  margin-bottom: 20px;
  box-shadow: var(--shadow);
}
.topbar-main {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
}
.brand {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.brand-mark {
  width: 40px;
  height: 40px;
  border-radius: 11px;
  background: var(--accent-soft-bg);
  border: 1px solid var(--accent-soft-border);
  color: var(--accent-soft-text);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.brand-text { min-width: 0; }
.brand-text h1 {
  margin: 0;
  font-size: 20px;
  font-weight: 700;
  letter-spacing: -0.01em;
  line-height: 1.25;
}
.brand-sub {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 3px;
  color: var(--text-muted);
  font-size: 12.5px;
}
.brand-sub .sep { opacity: 0.45; }

.topbar-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.count {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-height: 40px;
  padding: 6px 14px;
  border-radius: 999px;
  font-size: 13.5px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}
.count.count-alert {
  background: var(--alert-bg);
  color: var(--alert-text);
  box-shadow: 0 2px 10px -2px rgba(185, 28, 28, 0.55);
}
.count.count-clear {
  background: var(--clear-bg);
  border: 1px solid var(--clear-border);
  color: var(--clear-text);
}
.count-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: currentColor;
}

.section-nav {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--border);
  overflow-x: auto;
  max-width: 100%;
  scrollbar-width: thin;
}
.nav-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-height: 40px;
  padding: 6px 12px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--surface-muted);
  color: var(--text-secondary);
  text-decoration: none;
  font-size: 13px;
  font-weight: 500;
  white-space: nowrap;
  flex-shrink: 0;
  transition: border-color 0.15s ease, background-color 0.15s ease, color 0.15s ease;
}
.nav-pill:hover {
  border-color: var(--border-strong);
  background: var(--card-bg-hover);
  color: var(--text);
}
.nav-pill.is-alert {
  border-color: var(--warn-border);
  color: var(--text);
}
.nav-count {
  font-family: var(--mono);
  font-size: 11.5px;
  font-weight: 600;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.18);
  font-variant-numeric: tabular-nums;
}
.nav-pill.is-alert .nav-count {
  background: var(--warn-bg);
  color: var(--warn-text);
}

.grid {
  display: grid;
  grid-template-columns: repeat(12, minmax(0, 1fr));
  gap: 18px;
  align-items: start;
}
.panel-section {
  grid-column: span 6;
  min-width: 0;
  background: var(--bg-elevated);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 16px;
  box-shadow: var(--shadow);
  scroll-margin-top: 16px;
}
.panel-section.span-7 { grid-column: span 7; }
.panel-section.span-5 { grid-column: span 5; }
.panel-section.has-urgent {
  border-color: var(--warn-border);
}

.sec-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 14px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border);
}
.sec-title {
  display: flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
}
.sec-ico {
  width: 30px;
  height: 30px;
  border-radius: 8px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: var(--t-bg, var(--surface-muted));
  border: 1px solid var(--t-border, var(--border));
  color: var(--t-text, var(--text-secondary));
  flex-shrink: 0;
}
.sec-head h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 700;
  letter-spacing: -0.01em;
}
.sec-count {
  font-family: var(--mono);
  font-size: 12.5px;
  font-weight: 600;
  padding: 3px 10px;
  border-radius: 999px;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}
.sec-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.btn-resolve-all {
  min-height: 36px;
  padding: 6px 12px;
  background: var(--t-bg, var(--surface-muted));
  border-color: var(--t-border, var(--border-strong));
  color: var(--t-text, var(--text-secondary));
  white-space: nowrap;
}
.btn-resolve-all:hover {
  border-color: var(--t-dot, var(--text-muted));
  color: var(--text);
}
.btn:disabled {
  opacity: 0.55;
  cursor: wait;
}

article.card {
  min-width: 0;
  background: var(--card-bg);
  border: 1px solid var(--border);
  border-left: 3px solid var(--t-dot, var(--border-strong));
  border-radius: 12px;
  padding: 14px;
  margin-bottom: 12px;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}
article.card:last-child { margin-bottom: 0; }
article.card:hover { background: var(--card-bg-hover); }

.card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.card-title-wrap {
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
  flex: 1 1 200px;
}
.card-id {
  font-family: var(--mono);
  font-size: 12px;
  font-weight: 600;
  color: var(--text-muted);
  background: var(--surface-muted);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 1px 6px;
  flex-shrink: 0;
}
.card-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text);
  line-height: 1.4;
  word-break: break-word;
  overflow-wrap: anywhere;
}
.card-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  flex-shrink: 0;
}
.meta-time {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--text-muted);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  border: 1px solid var(--t-border, var(--border));
  background: var(--t-bg, var(--surface-muted));
  color: var(--t-text, var(--text-secondary));
  white-space: nowrap;
}
.badge .dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--t-dot, var(--text-muted));
  flex-shrink: 0;
}

.meta-pills {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 9px;
}
.mono-pill, .meta-pill {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--surface-muted);
  color: var(--text-secondary);
  max-width: 100%;
  word-break: break-word;
  overflow-wrap: anywhere;
}
.mono-pill { font-family: var(--mono); color: var(--text-muted); }

pre.card-body {
  margin: 10px 0 0;
  padding: 10px 12px;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  border-radius: 9px;
  white-space: pre-wrap;
  word-break: break-word;
  overflow-wrap: anywhere;
  font-family: inherit;
  font-size: 13.5px;
  line-height: 1.6;
  color: var(--text-secondary);
}
pre.card-body:empty { display: none; }
.card-body-wrap.is-collapsed pre.card-body {
  max-height: 220px;
  overflow: hidden;
  -webkit-mask-image: linear-gradient(to bottom, #000 72%, transparent);
  mask-image: linear-gradient(to bottom, #000 72%, transparent);
}
.body-toggle {
  margin-top: 8px;
  min-height: 36px;
  font-size: 13px;
}

article.card[hidden],
.inbox-card-body[hidden],
#inbox-load-more[hidden],
#inbox-filter-empty[hidden] {
  display: none;
}

.inbox-toggle {
  min-height: 36px;
  padding: 6px 10px;
  font-size: 13px;
  line-height: 1.2;
  white-space: nowrap;
  color: var(--text-muted);
  border-color: var(--border);
}

.inbox-toggle:hover,
.inbox-toggle:focus-visible {
  color: var(--text);
  background: var(--surface-muted);
}

article.card.inbox-card.is-collapsed {
  padding-top: 10px;
  padding-bottom: 10px;
  margin-bottom: 8px;
}

article.card.inbox-card.is-collapsed .card-title {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
}

#inbox-load-more {
  width: 100%;
  min-height: 44px;
  margin-top: 12px;
  color: var(--text);
  border-color: var(--border);
  background: var(--surface-muted);
}

@media (max-width: 600px) {
  /* 手机上徽标+时间+折叠按钮一行放不下，标题与元信息上下排，按钮不被挤出卡片 */
  .inbox-card .card-head { flex-direction: column; }
  .inbox-card .card-title-wrap { flex: none; }
  .inbox-card .card-meta { justify-content: flex-start; }
}

.result {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  margin-top: 10px;
  padding: 8px 11px;
  border-radius: 9px;
  background: var(--result-bg);
  border: 1px solid var(--result-border);
  color: var(--result-text);
  font-size: 13px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
  overflow-wrap: anywhere;
}
.result .ico { margin-top: 3px; }

.warn-banner {
  display: flex;
  align-items: center;
  gap: 7px;
  margin-top: 10px;
  padding: 7px 11px;
  border-radius: 9px;
  background: var(--warn-bg);
  border: 1px solid var(--warn-border);
  color: var(--warn-text);
  font-size: 12.5px;
  font-weight: 600;
}

.row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 10px;
}
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 40px;
  padding: 8px 14px;
  border-radius: 9px;
  font-family: inherit;
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.2;
  cursor: pointer;
  border: 1px solid transparent;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}
.btn-option {
  background: var(--accent-soft-bg);
  border-color: var(--accent-soft-border);
  color: var(--accent-soft-text);
}
.btn-option:hover {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
}
.btn-submit {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
  flex-shrink: 0;
}
.btn-submit:hover {
  background: var(--accent-hover);
  border-color: var(--accent-hover);
}
.btn-ghost {
  background: var(--surface-muted);
  border-color: var(--border-strong);
  color: var(--text-secondary);
}
.btn-ghost:hover {
  border-color: var(--text-muted);
  color: var(--text);
}
.btn-refresh {
  background: var(--surface-muted);
  border-color: var(--border-strong);
  color: var(--text);
}
.btn-refresh:hover {
  border-color: var(--accent-soft-border);
  background: var(--accent-soft-bg);
  color: var(--accent-soft-text);
}

.input-row input {
  flex: 1 1 200px;
  min-width: 0;
  min-height: 42px;
  padding: 8px 12px;
  border-radius: 9px;
  border: 1px solid var(--border-strong);
  background: var(--input-bg);
  color: var(--text);
  font-family: inherit;
  font-size: 14px;
}
.input-row input::placeholder { color: var(--text-muted); }
.input-row input:focus { border-color: var(--focus-ring); }

.chips {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
button.chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-height: 40px;
  padding: 6px 12px;
  border-radius: 999px;
  border: 1px solid var(--t-border, var(--border-strong));
  background: var(--t-bg, var(--card-bg));
  color: var(--t-text, var(--text-secondary));
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}
button.chip:hover {
  border-color: var(--t-dot, var(--text-muted));
}
button.chip .chip-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--t-dot, var(--text-muted));
  flex-shrink: 0;
}
button.chip .chip-code {
  font-family: var(--mono);
  font-size: 11px;
  opacity: 0.85;
}
button.chip .chip-count {
  font-family: var(--mono);
  font-size: 12px;
  font-weight: 600;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.18);
  font-variant-numeric: tabular-nums;
}
button.chip.active {
  background: var(--t-active, var(--accent));
  border-color: var(--t-active, var(--accent));
  color: #ffffff;
}
button.chip.active .chip-dot {
  background: #ffffff;
  box-shadow: 0 0 0 2px rgba(255, 255, 255, 0.28);
}
button.chip.active .chip-count {
  background: rgba(255, 255, 255, 0.24);
  color: #ffffff;
}

.filter-note {
  margin: 0 0 12px;
  padding: 7px 11px;
  border-radius: 8px;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  color: var(--text-muted);
  font-size: 12.5px;
}

.storage-box {
  padding: 11px 13px;
  margin-bottom: 12px;
  border-radius: 11px;
  background: var(--card-bg);
  border: 1px solid var(--border);
}
.storage-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 8px;
}
.storage-pct {
  font-family: var(--mono);
  font-size: 12.5px;
  color: var(--t-text, var(--text-secondary));
  font-variant-numeric: tabular-nums;
}
.storage-track {
  height: 7px;
  border-radius: 999px;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  overflow: hidden;
}
.storage-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--t-dot, var(--accent));
}

.empty {
  margin: 0;
  padding: 20px 14px;
  border-radius: 10px;
  border: 1px dashed var(--border-strong);
  background: var(--surface-muted);
  color: var(--text-muted);
  text-align: center;
  font-size: 13px;
}

/* 右下角圆形浮动按钮：固定在视窗右下端，点按平滑回到顶部 */
.back-to-top {
  position: fixed;
  right: max(18px, env(safe-area-inset-right));
  bottom: max(18px, env(safe-area-inset-bottom));
  z-index: 1000;
  width: 60px;
  height: 60px;
  padding: 0;
  border-radius: 50%;
  border: 1px solid var(--accent-soft-border);
  background: var(--accent);
  color: #ffffff;
  box-shadow: var(--shadow);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 0;
  font-family: var(--sans);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.15;
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
}
.back-to-top svg { width: 15px; height: 15px; margin-bottom: 1px; }
.back-to-top:hover { background: var(--accent-hover); }
.back-to-top:active { transform: scale(0.96); }
.back-to-top:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 3px; }
@media (max-width: 600px) {
  .back-to-top {
    right: max(14px, env(safe-area-inset-right));
    bottom: max(14px, env(safe-area-inset-bottom));
    width: 56px;
    height: 56px;
  }
}

/* 全历史搜索选项卡 */
.panel-section.span-12 { grid-column: span 12; }
.search-form {
  display: grid;
  grid-template-columns: repeat(12, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 12px;
}
.search-field { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.search-field label { font-size: 12.5px; font-weight: 600; color: var(--text-secondary); }
.search-field input[type="search"],
.search-field input[type="text"],
.search-field input[type="datetime-local"] {
  min-height: 42px;
  padding: 8px 12px;
  border-radius: 9px;
  border: 1px solid var(--border-strong);
  background: var(--input-bg);
  color: var(--text);
  font-family: inherit;
  font-size: 14px;
  min-width: 0;
  width: 100%;
}
.search-field input:focus { border-color: var(--focus-ring); }
.search-field.f-q { grid-column: span 4; }
.search-field.f-recipient { grid-column: span 3; }
.search-field.f-from, .search-field.f-to { grid-column: span 2; }
.search-field.f-actions { grid-column: span 1; justify-content: flex-end; }
.search-types {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.search-types .types-label { font-size: 12.5px; font-weight: 600; color: var(--text-secondary); }
label.type-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-height: 40px;
  padding: 6px 14px;
  border-radius: 999px;
  border: 1px solid var(--t-border, var(--border-strong));
  background: var(--t-bg, var(--card-bg));
  color: var(--t-text, var(--text-secondary));
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
}
label.type-chip input { accent-color: var(--accent); width: 16px; height: 16px; margin: 0; }
label.type-chip:has(input:checked) {
  background: var(--t-active, var(--accent));
  border-color: var(--t-active, var(--accent));
  color: #ffffff;
}
.search-quick { display: inline-flex; gap: 6px; flex-wrap: wrap; margin-left: auto; }
.search-quick button {
  min-height: 36px;
  padding: 5px 12px;
  border-radius: 999px;
  border: 1px solid var(--border-strong);
  background: var(--surface-muted);
  color: var(--text-secondary);
  font-family: inherit;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
}
.search-quick button:hover { border-color: var(--accent-soft-border); color: var(--text); }
.search-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.search-summary { margin-bottom: 12px; }
.search-summary:empty { display: none; }
.search-more { display: flex; justify-content: center; margin-top: 14px; }
mark.search-hit {
  background: var(--warn-bg);
  color: var(--warn-text);
  border-radius: 3px;
  padding: 0 1px;
}
@media (max-width: 960px) {
  .panel-section.span-12 { grid-column: auto; }
  .search-field.f-q, .search-field.f-recipient { grid-column: span 6; }
  .search-field.f-from, .search-field.f-to { grid-column: span 6; }
  .search-field.f-actions { grid-column: span 12; }
  .search-quick { margin-left: 0; }
}
@media (max-width: 600px) {
  .search-field.f-q, .search-field.f-recipient,
  .search-field.f-from, .search-field.f-to { grid-column: span 12; }
  .search-field input[type="search"],
  .search-field input[type="text"],
  .search-field input[type="datetime-local"] { font-size: 16px; }
  .search-actions .btn { flex: 1 1 auto; }
}
@media (max-width: 600px) {
  #search-results .card-head { flex-direction: column; }
  #search-results .card-meta { flex-shrink: 1; min-width: 0; }
}


[hidden] { display: none !important; }

@media (max-width: 960px) {
  .grid { grid-template-columns: minmax(0, 1fr); }
  .panel-section,
  .panel-section.span-7,
  .panel-section.span-5 { grid-column: auto; }
}

@media (max-width: 600px) {
  main.shell { padding: 12px 12px 36px; }
  .topbar { padding: 14px; border-radius: 14px; margin-bottom: 14px; }
  .brand-text h1 { font-size: 18px; }
  .panel-section { padding: 13px; border-radius: 14px; }
  article.card { padding: 12px; }
  .input-row input { font-size: 16px; }
  .input-row .btn-submit { flex: 1 1 auto; }
}
</style>
<script>
// 决断/结案等点击处理放在 head：页面很大，按钮先渲染、文末脚本后执行，
// 旧版在脚本执行前点按钮会静默无反应（act 未定义），看起来像提交不了。
async function act(id, action, body, btn) {
  if (btn && btn.dataset && btn.dataset.busy) return;
  var card = btn && btn.closest ? btn.closest('.card') : null;
  var btns = card ? card.querySelectorAll('button') : (btn ? [btn] : []);
  var origText = btn ? btn.textContent : '';
  btns.forEach(function (b) { b.disabled = true; if (b.dataset) b.dataset.busy = '1'; });
  if (btn && btn.tagName !== 'BUTTON') btn.disabled = true;
  if (btn && btn.tagName === 'BUTTON') btn.textContent = '提交中…';
  document.body.classList.add('is-busy');
  function restore() {
    btns.forEach(function (b) { b.disabled = false; if (b.dataset) delete b.dataset.busy; });
    if (btn && btn.tagName !== 'BUTTON') { btn.disabled = false; if (btn.dataset) delete btn.dataset.busy; }
    if (btn && btn.tagName === 'BUTTON') btn.textContent = origText;
    document.body.classList.remove('is-busy');
  }
  try {
    const r = await fetch('api/cards/' + id + '/' + action, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'content-type': 'application/json', 'accept': 'application/json' },
      body: JSON.stringify(body)
    });
    var ct = r.headers.get('content-type') || '';
    if (r.redirected || ct.indexOf('application/json') < 0) {
      // Cloudflare Access 登录过期时 POST 会被重定向到登录页（HTML 200），
      // 旧版把这当成功直接刷新，用户只看到选择没提交。
      alert('登录状态已过期，刚才的选择没有提交。请刷新页面重新登录后再点一次。');
      restore();
      return;
    }
    const j = await r.json().catch(() => ({}));
    if (!r.ok) {
      alert('提交失败：' + (j.error || ('HTTP ' + r.status)));
      restore();
      return;
    }
    if (j && j.changed === false) {
      alert('这张卡已经处理过了，页面将刷新。');
    }
    if (btn && btn.tagName === 'BUTTON') btn.textContent = '已提交 ✓';
    setTimeout(function () { location.reload(); }, 350);
  } catch (err) {
    alert('提交失败：' + (err && err.message ? err.message : String(err)));
    restore();
  }
}
function toggleBody(btn) {
  const wrap = btn.closest('.card-body-wrap');
  if (!wrap) return;
  const beforeTop = btn.getBoundingClientRect().top;
  const collapsed = wrap.classList.toggle('is-collapsed');
  btn.setAttribute('aria-expanded', String(!collapsed));
  btn.textContent = collapsed ? btn.dataset.expandLabel : btn.dataset.collapseLabel;
  if (collapsed) {
    // 收起后卡片变矮、下面内容顶上来，浏览器保持原 scrollY 会把视窗甩到别的卡片；
    // 把滚动位置补回按钮上移的距离，让按钮和它下面的内容停在原地，视窗仍在这张卡片。
    const delta = btn.getBoundingClientRect().top - beforeTop;
    if (delta) window.scrollBy({ top: delta, behavior: 'instant' });
  }
}
var inboxViewState = { status: 'all', finishedLimit: 10 };

function applyInboxView() {
  var status = inboxViewState.status;
  var limit = inboxViewState.finishedLimit;
  var cards = document.querySelectorAll('#inbox-items article[data-inbox-status]');
  var matched = 0;
  var shown = 0;
  var finishedShown = 0;
  var finishedHidden = 0;
  var finishedSeen = 0;

  for (var i = 0; i < cards.length; i++) {
    var card = cards[i];
    var cardStatus = card.getAttribute('data-inbox-status') || '';
    var isMatch = status === 'all' || cardStatus === status;
    if (!isMatch) {
      card.hidden = true;
      continue;
    }

    matched += 1;
    var isFinished = card.getAttribute('data-inbox-finished') === '1';
    if (isFinished) {
      finishedSeen += 1;
      if (finishedSeen <= limit) {
        card.hidden = false;
        shown += 1;
        finishedShown += 1;
      } else {
        card.hidden = true;
        finishedHidden += 1;
      }
    } else {
      card.hidden = false;
      shown += 1;
    }
  }

  var chips = document.querySelectorAll('[data-inbox-filter]');
  for (var j = 0; j < chips.length; j++) {
    var chip = chips[j];
    var active = (chip.getAttribute('data-inbox-filter') || '') === status;
    chip.classList.toggle('active', active);
    chip.setAttribute('aria-pressed', active ? 'true' : 'false');
  }

  var note = document.getElementById('inbox-filter-note');
  if (note) {
    if (status === 'all') {
      note.textContent =
        '显示 ' + shown + ' / ' + matched + ' 件，未结全显、已结显示最近 ' + finishedShown + ' 件' +
        (finishedHidden > 0 ? '，还有 ' + finishedHidden + ' 件已结未显示' : '') +
        '；点上面的标签按状态筛选';
    } else {
      note.textContent =
        '显示 ' + shown + ' / ' + matched + ' 件' +
        (finishedHidden > 0 ? '，还有 ' + finishedHidden + ' 件已结未显示' : '') +
        '；点「全部」看所有状态';
    }
  }

  var empty = document.getElementById('inbox-filter-empty');
  if (empty) {
    empty.hidden = shown > 0;
  }

  var moreBtn = document.getElementById('inbox-load-more');
  if (moreBtn) {
    moreBtn.hidden = finishedHidden <= 0;
    moreBtn.textContent = '显示更多已结任务（还有 ' + finishedHidden + ' 件）';
  }
}

function filterInbox(status) {
  inboxViewState.status = status === null || status === undefined ? 'all' : String(status);
  inboxViewState.finishedLimit = 10;
  applyInboxView();
}

function loadMoreInbox() {
  inboxViewState.finishedLimit += 20;
  applyInboxView();
}

function toggleInboxCard(btn) {
  var bodyId = btn.getAttribute('aria-controls');
  var body = bodyId ? document.getElementById(bodyId) : null;
  var card = btn.closest ? btn.closest('article.inbox-card') : null;
  if (!body || !card) return;

  var collapsing = !body.hidden;
  var beforeTop = collapsing ? btn.getBoundingClientRect().top : 0;

  body.hidden = collapsing;
  card.classList.toggle('is-collapsed', collapsing);
  btn.setAttribute('aria-expanded', collapsing ? 'false' : 'true');
  btn.textContent = collapsing ? '展开详情' : '收起详情';

  if (collapsing) {
    var afterTop = btn.getBoundingClientRect().top;
    window.scrollBy(0, afterTop - beforeTop);
  }
}
function resolveCard(id, btn) {
  const reason = prompt('写一句处理结果', '已处理');
  if (reason) act(id, 'resolve', { reason }, btn);
}
</script>
</head>
<body>
<main class="shell">
  <header class="topbar">
    <div class="topbar-main">
      <div class="brand">
        <span class="brand-mark">${ICONS.hub}</span>
        <div class="brand-text">
          <h1>中台卡片面板</h1>
          <div class="brand-sub">
            <span>${ICONS.clock} 生成时间（Asia/Shanghai）：${esc(generatedAt)}</span>
            <span class="sep" aria-hidden="true">|</span>
            <span>手动刷新以保留输入与筛选状态</span>
          </div>
        </div>
      </div>
      <div class="topbar-actions">
        <span class="count ${open.length > 0 ? "count-alert" : "count-clear"}"><span class="count-dot" aria-hidden="true"></span>待处理 ${open.length}</span>
        <button type="button" class="btn btn-refresh" onclick="location.reload()">${ICONS.refresh}<span>刷新</span></button>
      </div>
    </div>
    <nav class="section-nav" aria-label="栏目导航">
      ${navItem("#sec-decisions", ICONS.decision, "待决断", decisions.length, decisions.length > 0)}
      ${navItem("#sec-notices", ICONS.notice, "未处理通知", notices.length, notices.length > 0)}
      ${navItem("#sec-cast", ICONS.cast, "派活任务", castRuns.length, false)}
      ${navItem("#sec-inbox", ICONS.inbox, "Muse 投递箱", inbox.count, false)}
      ${navItem("#sec-workbench", ICONS.workbench, "工作台", wb.count, false)}
      ${navItem("#sec-recent", ICONS.recent, "最近已处理", recent.length, false)}
      ${navItem("#sec-search", ICONS.search, "搜索", "全历史", false)}
    </nav>
  </header>

  <div class="grid">
    <section id="sec-decisions" class="panel-section span-7 tone-decision${decisions.length > 0 ? " has-urgent" : ""}">
      <div class="sec-head">
        <div class="sec-title"><span class="sec-ico">${ICONS.decision}</span><h2>待决断</h2></div>
        <span class="sec-count">${decisions.length}</span>
      </div>
      ${decisions.map(c => cardHtml(c, "open")).join("") || '<p class="empty">没有待决断卡</p>'}
    </section>

    <section id="sec-notices" class="panel-section span-5 tone-notice">
      <div class="sec-head">
        <div class="sec-title"><span class="sec-ico">${ICONS.notice}</span><h2>未处理通知</h2></div>
        <div class="sec-actions">${noticeIds.length ? `<button type="button" class="btn btn-resolve-all" id="resolve-all-notices" onclick="resolveAllNotices([${noticeIds.join(",")}])">全部已处理</button>` : ""}<span class="sec-count">${notices.length}</span></div>
      </div>
      ${notices.map(c => cardHtml(c, "open")).join("") || '<p class="empty">没有未处理通知</p>'}
    </section>

    <section id="sec-cast" class="panel-section span-5 tone-claimed">
      <div class="sec-head">
        <div class="sec-title"><span class="sec-ico">${ICONS.cast}</span><h2>派活任务</h2></div>
        <span class="sec-count">${castRuns.length}</span>
      </div>
      ${castHtml}
    </section>

    <section id="sec-inbox" class="panel-section span-7 tone-all">
      <div class="sec-head">
        <div class="sec-title"><span class="sec-ico">${ICONS.inbox}</span><h2>Muse 投递箱</h2></div>
        <span class="sec-count">${inbox.count}</span>
      </div>
      ${inbox.html}
    </section>

    <section id="sec-workbench" class="panel-section tone-pending">
      <div class="sec-head">
        <div class="sec-title"><span class="sec-ico">${ICONS.workbench}</span><h2>工作台</h2></div>
        <span class="sec-count">${wb.count}</span>
      </div>
      ${wb.html}
    </section>

    <section id="sec-recent" class="panel-section tone-done">
      <div class="sec-head">
        <div class="sec-title"><span class="sec-ico">${ICONS.recent}</span><h2>最近已处理</h2></div>
        <span class="sec-count">${recent.length}</span>
      </div>
      ${recent.map(c => cardHtml(c, "done")).join("") || '<p class="empty">暂无最近已处理记录</p>'}
    </section>

    <section id="sec-search" class="panel-section span-12 tone-all">
      <div class="sec-head">
        <div class="sec-title"><span class="sec-ico">${ICONS.search}</span><h2>搜索</h2></div>
        <span class="sec-count">全历史</span>
      </div>
      <div class="search-form">
        <div class="search-field f-q">
          <label for="search-q">关键词</label>
          <input id="search-q" type="search" placeholder="标题、正文、结果里搜…" autocomplete="off">
        </div>
        <div class="search-field f-recipient">
          <label for="search-recipient">接收人</label>
          <input id="search-recipient" type="text" list="search-recipients" placeholder="三台 Muse / 执行器 / 处理人" autocomplete="off">
          <datalist id="search-recipients"></datalist>
        </div>
        <div class="search-field f-from">
          <label for="search-from">开始时间（北京时间）</label>
          <input id="search-from" type="datetime-local">
        </div>
        <div class="search-field f-to">
          <label for="search-to">结束时间（含）</label>
          <input id="search-to" type="datetime-local">
        </div>
        <div class="search-field f-actions">
          <div class="search-actions">
            <button type="button" class="btn btn-submit" id="search-go">搜索</button>
            <button type="button" class="btn btn-ghost" id="search-clear">清空</button>
          </div>
        </div>
      </div>
      <div class="search-types" role="group" aria-label="搜索类型">
        <span class="types-label">类型：</span>
        <label class="type-chip tone-notice"><input type="checkbox" class="search-type" value="notice" checked><span>通知卡</span></label>
        <label class="type-chip tone-decision"><input type="checkbox" class="search-type" value="decision" checked><span>决断卡</span></label>
        <label class="type-chip tone-claimed"><input type="checkbox" class="search-type" value="dispatch" checked><span>派单任务</span></label>
        <span class="search-quick" role="group" aria-label="快捷时间段">
          <button type="button" data-search-range="today">今天</button>
          <button type="button" data-search-range="7d">近 7 天</button>
          <button type="button" data-search-range="30d">近 30 天</button>
          <button type="button" data-search-range="all">全部时间</button>
        </span>
      </div>
      <p class="filter-note">搜全部历史，不只当前页面：通知卡与决断卡查中台卡片库，派单任务含 Muse 投递箱派单和全部派活运行。结果只读，不带结案/决断按钮；不填条件直接搜，显示最近 50 条。</p>
      <div class="search-summary" id="search-summary" aria-live="polite"></div>
      <div id="search-results"><p class="empty">输入关键词、接收人或时间段，点「搜索」</p></div>
      <div class="search-more"><button type="button" class="btn btn-ghost" id="search-more" hidden>加载更多</button></div>
    </section>
  </div>
</main>
<button type="button" class="back-to-top" id="back-to-top" aria-label="回到顶部" title="回到顶部"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5"/><path d="m5 12 7-7 7 7"/></svg><span>回到</span><span>顶部</span></button>
<script>
async function resolveAllNotices(ids) {
  if (!ids.length) return;
  if (!confirm('确定把 ' + ids.length + ' 条未处理通知全部标记为已处理？\\n待决断卡不受影响。')) return;
  const btn = document.getElementById('resolve-all-notices');
  if (btn) { btn.disabled = true; btn.textContent = '处理中…'; }
  document.body.classList.add('is-busy');
  try {
    const r = await fetch('api/notices/resolve-all', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ ids: ids, reason: '全部已处理' })
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok && !j.failed) { alert(j.error || r.status); return; }
    if (j.failed && j.failed.length) {
      alert('已处理 ' + (j.resolved || []).length + ' 条，' + j.failed.length + ' 条失败：'
        + j.failed.map(f => '#' + f.id + ' ' + f.error).join('；'));
    }
    location.reload();
  } catch (err) {
    alert(err && err.message ? err.message : String(err));
  } finally {
    document.body.classList.remove('is-busy');
    if (btn) { btn.disabled = false; btn.textContent = '全部已处理'; }
  }
}
document.querySelectorAll('[data-inbox-filter]').forEach(btn => {
  btn.addEventListener('click', () => filterInbox(btn.dataset.inboxFilter));
});
/* 全历史搜索：关键词 / 接收人 / 时间段，通知卡+决断卡+派单任务 */
var searchState = { offset: 0, limit: 50, total: 0, shown: 0, busy: false, recipientsLoaded: false };
function escHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
  });
}
function highlightHtml(text, q) {
  var raw = String(text == null ? '' : text);
  if (!q) return escHtml(raw);
  var lower = raw.toLowerCase(), needle = q.toLowerCase(), out = '', i = 0, at;
  while ((at = lower.indexOf(needle, i)) !== -1) {
    out += escHtml(raw.slice(i, at)) + '<mark class="search-hit">' + escHtml(raw.slice(at, at + needle.length)) + '</mark>';
    i = at + needle.length;
  }
  return out + escHtml(raw.slice(i));
}
function searchTimeText(iso) {
  if (!iso) return '';
  var d = new Date(iso);
  return isNaN(d.getTime()) ? String(iso)
    : d.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false });
}
var SEARCH_TYPE_LABELS = { notice: '通知卡', decision: '决断卡', dispatch: '派单任务' };
var SEARCH_SUBTYPE_LABELS = { card: '', inbox: '投递箱', run: '派活运行' };
function searchItemHtml(item, q) {
  var tone = item.type === 'notice' ? 'tone-notice' : item.type === 'decision' ? 'tone-decision' : 'tone-claimed';
  var typeLabel = SEARCH_TYPE_LABELS[item.type] || item.type;
  var sub = SEARCH_SUBTYPE_LABELS[item.subtype];
  var badge = typeLabel + (sub ? ' · ' + sub : '') + (item.state ? ' · ' + item.state : '');
  var pills = '';
  if (item.recipient) pills += '<span class="meta-pill">接收人：' + escHtml(item.recipient) + '</span>';
  (item.meta || []).forEach(function (m) { pills += '<span class="meta-pill">' + escHtml(m) + '</span>'; });
  var body = '';
  if (item.body) {
    if (item.body.length > 600 || item.body.split('\\n').length > 14) {
      var label = '全文 · 共 ' + item.body.length + ' 字';
      body = '<div class="card-body-wrap is-collapsed"><pre class="card-body">' + highlightHtml(item.body, q) + '</pre>'
        + '<button type="button" class="btn btn-ghost body-toggle" aria-expanded="false"'
        + ' data-expand-label="展开' + label + '" data-collapse-label="收起' + label + '"'
        + ' onclick="toggleBody(this)">展开' + label + '</button></div>';
    } else {
      body = '<pre class="card-body">' + highlightHtml(item.body, q) + '</pre>';
    }
  }
  var result = item.result ? '<div class="result"><span>' + highlightHtml(item.result, q) + '</span></div>' : '';
  return '<article class="card ' + tone + '">'
    + '<header class="card-head"><div class="card-title-wrap">'
    + '<span class="card-id">' + escHtml(item.id) + '</span>'
    + '<b class="card-title">' + highlightHtml(item.title, q) + '</b></div>'
    + '<div class="card-meta"><span class="badge ' + tone + '"><span class="dot" aria-hidden="true"></span><span>' + escHtml(badge) + '</span></span>'
    + (item.createdAt ? '<span class="meta-time"><span>' + escHtml(searchTimeText(item.createdAt)) + '</span></span>' : '')
    + '</div></header>'
    + (pills ? '<div class="meta-pills">' + pills + '</div>' : '')
    + body + result + '</article>';
}
function searchParams(offset) {
  var types = [];
  document.querySelectorAll('.search-type').forEach(function (el) { if (el.checked) types.push(el.value); });
  var p = new URLSearchParams();
  p.set('q', document.getElementById('search-q').value.trim());
  p.set('recipient', document.getElementById('search-recipient').value.trim());
  p.set('types', types.join(','));
  p.set('from', document.getElementById('search-from').value);
  p.set('to', document.getElementById('search-to').value);
  p.set('limit', String(searchState.limit));
  p.set('offset', String(offset));
  return p;
}
async function runSearch(append) {
  if (searchState.busy) return;
  var types = document.querySelectorAll('.search-type:checked');
  var summary = document.getElementById('search-summary');
  var results = document.getElementById('search-results');
  var more = document.getElementById('search-more');
  var go = document.getElementById('search-go');
  if (!types.length) { summary.innerHTML = '<p class="warn-banner">至少选一种类型</p>'; return; }
  if (!append) { searchState.offset = 0; searchState.shown = 0; }
  searchState.busy = true;
  go.disabled = true; go.textContent = '搜索中…';
  more.disabled = true;
  document.body.classList.add('is-busy');
  try {
    var r = await fetch('api/search?' + searchParams(searchState.offset).toString());
    var j = await r.json().catch(function () { return {}; });
    if (!r.ok) throw new Error(j.error || ('搜索失败 ' + r.status));
    searchState.total = j.total || 0;
    var html = (j.items || []).map(function (item) { return searchItemHtml(item, j.q); }).join('');
    if (append) {
      results.insertAdjacentHTML('beforeend', html);
    } else {
      results.innerHTML = html || '<p class="empty">没有符合条件的记录，换个关键词、接收人或放宽时间段再试</p>';
    }
    searchState.shown += (j.items || []).length;
    searchState.offset = j.nextOffset;
    var c = j.counts || {};
    var parts = [];
    if (c.notice != null) parts.push('通知卡 ' + c.notice + ' 条');
    if (c.decision != null) parts.push('决断卡 ' + c.decision + ' 条');
    if (c.dispatch != null) {
      parts.push('派单任务 ' + c.dispatch + ' 条'
        + (c.dispatchInbox != null ? '（投递箱 ' + c.dispatchInbox + ' + 派活运行 ' + (c.dispatchRuns == null ? '?' : c.dispatchRuns) + '）' : ''));
    }
    summary.innerHTML = '<p class="filter-note">共 ' + searchState.total + ' 条'
      + (parts.length ? '：' + escHtml(parts.join('，')) : '')
      + '；已显示 ' + searchState.shown + ' 条，按时间倒序</p>'
      + (j.warning ? '<p class="warn-banner">' + escHtml(j.warning) + '</p>' : '');
    more.hidden = !j.hasMore;
  } catch (err) {
    summary.innerHTML = '<p class="warn-banner">' + escHtml(err && err.message ? err.message : String(err)) + '</p>';
  } finally {
    searchState.busy = false;
    go.disabled = false; go.textContent = '搜索';
    more.disabled = false;
    document.body.classList.remove('is-busy');
  }
}
function localInputValue(d) {
  var pad = function (n) { return String(n).padStart(2, '0'); };
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate())
    + 'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}
function setSearchRange(range) {
  var from = document.getElementById('search-from');
  var to = document.getElementById('search-to');
  var now = new Date();
  if (range === 'all') { from.value = ''; to.value = ''; return; }
  var start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  if (range === '7d') start.setDate(start.getDate() - 6);
  if (range === '30d') start.setDate(start.getDate() - 29);
  from.value = localInputValue(start);
  to.value = localInputValue(now);
}
async function loadSearchRecipients() {
  if (searchState.recipientsLoaded) return;
  searchState.recipientsLoaded = true;
  try {
    var r = await fetch('api/search/recipients');
    var j = await r.json().catch(function () { return {}; });
    var list = document.getElementById('search-recipients');
    (j.groups || []).forEach(function (g) {
      (g.options || []).forEach(function (o) {
        var opt = document.createElement('option');
        opt.value = o.value;
        opt.label = g.label + (o.label && o.label !== o.value ? ' · ' + o.label : '');
        list.appendChild(opt);
      });
    });
  } catch (err) { /* 候选加载失败不影响手输接收人 */ }
}
document.getElementById('search-go').addEventListener('click', function () { runSearch(false); });
document.getElementById('search-more').addEventListener('click', function () { runSearch(true); });
document.getElementById('search-clear').addEventListener('click', function () {
  document.getElementById('search-q').value = '';
  document.getElementById('search-recipient').value = '';
  document.getElementById('search-from').value = '';
  document.getElementById('search-to').value = '';
  document.querySelectorAll('.search-type').forEach(function (el) { el.checked = true; });
  document.getElementById('search-summary').innerHTML = '';
  document.getElementById('search-results').innerHTML = '<p class="empty">输入关键词、接收人或时间段，点「搜索」</p>';
  document.getElementById('search-more').hidden = true;
  searchState.offset = 0; searchState.shown = 0; searchState.total = 0;
});
['search-q', 'search-recipient', 'search-from', 'search-to'].forEach(function (id) {
  document.getElementById(id).addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') { ev.preventDefault(); runSearch(false); }
  });
});
document.getElementById('search-recipient').addEventListener('focus', loadSearchRecipients);
document.querySelectorAll('[data-search-range]').forEach(function (btn) {
  btn.addEventListener('click', function () { setSearchRange(btn.dataset.searchRange); runSearch(false); });
});
document.getElementById('back-to-top').addEventListener('click', () => {
  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  window.scrollTo({ top: 0, behavior: reduce ? 'auto' : 'smooth' });
});
</script>
</body>
</html>`;
}

http.createServer(async (req, res) => {
  try {
    if (accessEnabled && !await validAccess(req)) {
      if (!req.complete) res.setHeader("connection", "close");
      res.writeHead(403, { "content-type": "text/plain", "cache-control": "no-store" });
      return res.end("Forbidden");
    }
    const url = new URL(req.url, "http://x");
    if (req.method === "POST" && /\/api\/notices\/resolve-all$/.test(url.pathname)) {
      const result = await resolveAll(await readWriteBody(req));
      const status = result.failed.length && !result.unprocessed ? 502 : 200;
      if (status === 502) result.error = "中台请求失败";
      res.writeHead(status, { "content-type": "application/json" });
      return res.end(JSON.stringify(result));
    }
    const m = url.pathname.match(/\/api\/cards\/(\d+)\/(answer|resolve)$/);
    if (req.method === "POST" && m) {
      const t0 = Date.now();
      const given = cardPayload(m[2], await readWriteBody(req));
      try {
        const out = await hub(`/v1/cards/${m[1]}/${m[2]}`, { method: "POST", body: JSON.stringify(given) });
        console.log(`[panel] POST /api/cards/${m[1]}/${m[2]} choice=${given.choice ?? "-"} textLen=${typeof given.text === "string" ? given.text.length : "-"} changed=${out && out.changed} ${Date.now() - t0}ms`);
        res.writeHead(200, { "content-type": "application/json" });
        return res.end(JSON.stringify(out));
      } catch (e) {
        console.log(`[panel] POST /api/cards/${m[1]}/${m[2]} FAILED ${Date.now() - t0}ms: ${String(e.message || e)}`);
        throw e;
      }
    }
    if (req.method === "GET" && /(?:^|\/)api\/search\/recipients$/.test(url.pathname)) {
      const data = searchRecipients();
      res.writeHead(200, { "content-type": "application/json", "cache-control": "no-store" });
      return res.end(JSON.stringify(data));
    }
    if (req.method === "GET" && /(?:^|\/)api\/search$/.test(url.pathname)) {
      try {
        const data = searchHistory(url.searchParams);
        res.writeHead(200, { "content-type": "application/json", "cache-control": "no-store" });
        return res.end(JSON.stringify(data));
      } catch (e) {
        res.writeHead(e.statusCode || 500, { "content-type": "application/json", "cache-control": "no-store" });
        return res.end(JSON.stringify({ error: String(e.message || e) }));
      }
    }
    if (req.method === "GET") {
      // 先生成页面再发头：page() 抛错时 catch 才能正常回 500，不会 ERR_HTTP_HEADERS_SENT 打崩进程
      const html = await page();
      res.writeHead(200, { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" });
      return res.end(html);
    }
    res.writeHead(404);
    res.end("not found");
  } catch (e) {
    if (!req.complete) res.setHeader("connection", "close");
    res.writeHead(e instanceof PanelError ? e.statusCode : 500, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: String(e.message || e) }));
  }
}).listen(PORT, "127.0.0.1", function () {
  console.log("hub-panel on 127.0.0.1:" + this.address().port, "Access JWT", accessEnabled ? "enabled" : "disabled");
});
