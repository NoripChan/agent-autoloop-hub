// Hub card panel: read state + answer/resolve via hub API (owner key read server-side, never sent to browser)
const http = require("http");
const fs = require("fs");

const HUB = process.env.HUB_PANEL_HUB_URL || "http://127.0.0.1:3350";
const PORT = Number(process.env.HUB_PANEL_PORT || 3351);
const CONFIG_FILE = process.env.HUB_PANEL_CONFIG_FILE || "/home/ubuntu/.agent-autoloop/config.json";
const INBOX_FILE = process.env.HUB_PANEL_INBOX_FILE || "/home/ubuntu/.agent-autoloop/work/muse-inbox/tasks.json";
const WORKBENCH_ROOT = process.env.HUB_PANEL_WORKBENCH_ROOT || "/home/ubuntu/agent-workbench";

const owner = () => JSON.parse(fs.readFileSync(CONFIG_FILE, "utf8")).owner;

async function hub(path, opts = {}) {
  const r = await fetch(HUB + path, {
    ...opts,
    headers: { authorization: "Bearer " + owner(), "content-type": "application/json" }
  });
  const t = await r.text();
  let j;
  try { j = JSON.parse(t); } catch { j = { error: t }; }
  if (!r.ok) throw new Error(j.error || ("hub " + r.status));
  return j;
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
      ? `<button type="button" class="btn btn-option" onclick="act(${cidArg},'answer',{choice:${i}})">${esc(o)}</button>`
      : ""
  ).join("");
  const resolveBtn = mode === "open"
    ? `<button type="button" class="btn btn-ghost" onclick="resolveCard(${cidArg})">结案</button>`
    : "";
  const actionsRow = (opts || resolveBtn)
    ? `<div class="row action-row">${opts}${resolveBtn}</div>`
    : "";
  const answerText = mode === "open" && !isNotice
    ? `<div class="row input-row"><input id="t${cid}" type="text" placeholder="或写别的想法…" aria-label="输入回复内容" onkeydown="if(event.key==='Enter'){event.preventDefault();act(${cidArg},'answer',{text:this.value})}"><button type="button" class="btn btn-submit" onclick="act(${cidArg},'answer',{text:document.getElementById('t${cid}').value})">提交</button></div>`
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
  let tasks = [];
  try {
    const d = JSON.parse(fs.readFileSync(INBOX_FILE, "utf8"));
    tasks = Object.values(d.tasks || {});
  } catch {}
  tasks.sort((a, b) => (b.created_at || 0) - (a.created_at || 0));

  const labels = {
    "muse-outlook": "Muse（本机）",
    "colleague-muse": "同事 Muse（Noripchan）",
    "muse-noripchan4": "第三台 Muse（noripchan4）",
    "any": "任一 Muse"
  };
  const statusLabels = {
    "pending": "待领取",
    "claimed": "处理中",
    "done": "已完成",
    "needs-decision": "需要决断",
    "decided": "已决断",
    "failed": "失败"
  };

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

  // 全部任务都渲染（不再只截最近 20 件），否则点某个状态时老任务会筛不到、看起来像没有
  const items = tasks.map(t => {
    const who = labels[t.claimed_by] || labels[t.assignee] || t.assignee || "";
    const assigneeLabel = t.assignee ? (labels[t.assignee] || t.assignee) : "未指定";
    let whenText = "";
    if (t.created_at) {
      const dt = new Date(t.created_at * 1000);
      if (!Number.isNaN(dt.getTime())) whenText = when(dt.toISOString());
    }
    const st = t.status || "";
    const tone = statusTone(st);
    const statusText = statusLabels[st] ? statusLabels[st] + "（" + st + "）" : (st || "未知");
    const detailRaw = t.detail ? String(t.detail) : "";
    const outcomeRaw = t.outcome ? String(t.outcome) : "";

    return `<article class="card inbox-card ${tone}" data-inbox-status="${esc(st)}">
<header class="card-head">
  <div class="card-title-wrap">
    <b class="card-title">${esc(t.title || t.id)}</b>
  </div>
  <div class="card-meta">
    ${badgeHtml(statusText, tone)}
    ${whenText ? `<span class="meta-time">${ICONS.clock}<span>${esc(whenText)}</span></span>` : ""}
  </div>
</header>
<div class="meta-pills">
  <span class="mono-pill">${esc(t.id)}</span>
  <span class="meta-pill">指派：${esc(assigneeLabel)}</span>
  ${t.claimed_by ? `<span class="meta-pill">领取：${esc(who)}</span>` : ""}
  ${t.created_by ? `<span class="meta-pill">投递：${esc(t.created_by)}</span>` : ""}
</div>
${bodyHtml(detailRaw)}
${outcomeRaw ? `<div class="result">${ICONS.check}<span><b>结果：</b>${esc(outcomeRaw)}</span></div>` : ""}
</article>`;
  }).join("");

  const html = chips
    + `<p class="filter-note" id="inbox-filter-note">显示全部 ${tasks.length} 件，点上面的标签按状态筛选</p>`
    + `<div id="inbox-items">${items}</div>`
    + `<p class="empty" id="inbox-filter-empty"${tasks.length ? " hidden" : ""}>该状态暂无任务</p>`;

  return { count: tasks.length, html };
}

async function page() {
  const s = await hub("/v1/state");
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
  </div>
</main>
<button type="button" class="back-to-top" id="back-to-top" aria-label="回到顶部" title="回到顶部"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5"/><path d="m5 12 7-7 7 7"/></svg><span>回到</span><span>顶部</span></button>
<script>
async function act(id, action, body) {
  document.body.classList.add('is-busy');
  try {
    const r = await fetch('api/cards/' + id + '/' + action, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body)
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) {
      alert(j.error || r.status);
      return;
    }
    location.reload();
  } catch (err) {
    alert(err && err.message ? err.message : String(err));
  } finally {
    document.body.classList.remove('is-busy');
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
function resolveCard(id) {
  const reason = prompt('写一句处理结果', '已处理');
  if (reason) act(id, 'resolve', { reason });
}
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
    if (!r.ok) { alert(j.error || r.status); return; }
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
function filterInbox(status) {
  let shown = 0;
  const items = document.querySelectorAll('[data-inbox-status]');
  items.forEach(el => {
    const show = status === 'all' || el.dataset.inboxStatus === status;
    el.hidden = !show;
    if (show) shown++;
  });
  document.querySelectorAll('[data-inbox-filter]').forEach(btn => {
    const active = btn.dataset.inboxFilter === status;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', String(active));
  });
  const note = document.getElementById('inbox-filter-note');
  if (note) {
    note.textContent = status === 'all'
      ? '显示全部 ' + items.length + ' 件，点上面的标签按状态筛选'
      : '显示 ' + shown + ' / ' + items.length + ' 件，点「全部」看所有状态';
  }
  const empty = document.getElementById('inbox-filter-empty');
  if (empty) empty.hidden = shown !== 0;
}
document.querySelectorAll('[data-inbox-filter]').forEach(btn => {
  btn.addEventListener('click', () => filterInbox(btn.dataset.inboxFilter));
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
    const url = new URL(req.url, "http://x");
    if (req.method === "POST" && /\/api\/notices\/resolve-all$/.test(url.pathname)) {
      let body = "";
      for await (const ch of req) body += ch;
      const given = JSON.parse(body || "{}");
      const ids = new Set((Array.isArray(given.ids) ? given.ids : []).filter(id => /^\d+$/.test(String(id))).map(Number));
      const reason = String(given.reason || "全部已处理").trim().slice(0, 200) || "全部已处理";
      const s = await hub("/v1/state");
      // 只清请求的 id 里当前仍是通知卡的，决断卡和已处理/不存在的 id 一律不动
      const targets = (s.cards || []).filter(c => c.kind === "notice" && ids.has(Number(c.id)));
      const resolved = [], failed = [];
      for (const c of targets) {
        try {
          await hub(`/v1/cards/${c.id}/resolve`, { method: "POST", body: JSON.stringify({ reason }) });
          resolved.push(c.id);
        } catch (e) {
          failed.push({ id: c.id, error: String(e.message || e) });
        }
      }
      res.writeHead(200, { "content-type": "application/json" });
      return res.end(JSON.stringify({ resolved, failed, total: targets.length }));
    }
    const m = url.pathname.match(/\/api\/cards\/(\d+)\/(answer|resolve)$/);
    if (req.method === "POST" && m) {
      let body = "";
      for await (const ch of req) body += ch;
      const given = JSON.parse(body || "{}");
      const out = await hub(`/v1/cards/${m[1]}/${m[2]}`, { method: "POST", body: JSON.stringify(given) });
      res.writeHead(200, { "content-type": "application/json" });
      return res.end(JSON.stringify(out));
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
    res.writeHead(500, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: String(e.message || e) }));
  }
}).listen(PORT, "127.0.0.1", () => console.log("hub-panel on 127.0.0.1:" + PORT));
