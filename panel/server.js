// Hub card panel: read state + answer/resolve via hub API (owner key read server-side, never sent to browser)
const http = require("http");
const fs = require("fs");
const HUB = "http://127.0.0.1:3350";
const PORT = 3351;
const owner = () => JSON.parse(fs.readFileSync("/home/ubuntu/.agent-autoloop/config.json", "utf8")).owner;
async function hub(path, opts = {}) {
  const r = await fetch(HUB + path, { ...opts, headers: { authorization: "Bearer " + owner(), "content-type": "application/json" } });
  const t = await r.text();
  let j; try { j = JSON.parse(t); } catch { j = { error: t }; }
  if (!r.ok) throw new Error(j.error || ("hub " + r.status));
  return j;
}
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const when = iso => iso ? new Date(iso).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "";
function cardHtml(c, mode) {
  const opts = (c.options || []).map((o, i) =>
    mode === "open" && c.kind !== "notice"
      ? `<button onclick="act(${c.id},'answer',{choice:${i}})">${esc(o)}</button>` : "").join("");
  const resolveBtn = mode === "open" ? `<button class="ghost" onclick="resolveCard(${c.id})">结案</button>` : "";
  const answerText = mode === "open" && c.kind !== "notice"
    ? `<div class="row"><input id="t${c.id}" placeholder="或写别的想法"><button onclick="act(${c.id},'answer',{text:document.getElementById('t${c.id}').value})">提交</button></div>` : "";
  const result = c.result ? `<div class="result">结果：${esc(c.result)}</div>` : "";
  const choice = c.choice != null && c.options?.[c.choice] ? `<div class="result">已选：${esc(c.options[c.choice])}</div>` : "";
  return `<article><header><b>#${c.id} ${esc(c.title)}</b><span>${esc(c.kind)} · ${when(c.createdAt)}</span></header>
<pre>${esc(c.text)}</pre>${choice}${result}<div class="row">${opts}${resolveBtn}</div>${answerText}</article>`;
}
function workbenchHtml() {
  const root = "/home/ubuntu/agent-workbench";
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
  scan(root + "/tasks"); scan(root + "/archive");
  tasks.sort((a, b) => String(b.updated_at).localeCompare(String(a.updated_at)));
  const kb = n => n >= 1073741824 ? (n / 1073741824).toFixed(2) + "GB"
    : n >= 1048576 ? (n / 1048576).toFixed(1) + "MB" : (n / 1024).toFixed(1) + "KB";
  const items = tasks.slice(0, 20).map(t => {
    const authors = [...new Set((t.files || []).map(f => f.author))].join(", ");
    return `<article><header><b>${esc(t.title || t.task_id)}</b><span>${esc(t.status)} · ${when(t.updated_at)}</span></header><pre>${esc(t.task_id)}\n${(t.files || []).length} 个文件${authors ? " · " + esc(authors) : ""}${t.cleanup_warned_at && !t.cleanup_done_at ? "\n已发清理提醒" : ""}</pre></article>`;
  }).join("") || '<p class="empty">暂无工作台任务</p>';
  return { count: tasks.length, html: `<p class="empty">总占用 ${kb(total)} / 20GB</p>` + items };
}
function museInboxHtml() {
  let tasks = [];
  try {
    const d = JSON.parse(fs.readFileSync("/home/ubuntu/.agent-autoloop/work/muse-inbox/tasks.json", "utf8"));
    tasks = Object.values(d.tasks || {});
  } catch {}
  tasks.sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
  const labels = { "muse-outlook": "Muse（本机）", "colleague-muse": "同事 Muse（Noripchan）", "muse-noripchan4": "第三台 Muse（noripchan4）", "any": "任一 Muse" };
  const counts = {};
  for (const t of tasks) counts[t.status] = (counts[t.status] || 0) + 1;
  const summary = ["pending", "claimed", "done", "needs-decision", "decided", "failed"]
    .filter(s => counts[s]).map(s => `${s} ${counts[s]}`).join(" · ") || "暂无任务";
  const items = tasks.slice(0, 20).map(t => {
    const who = labels[t.claimed_by] || labels[t.assignee] || t.assignee || "";
    const whenText = t.created_at ? when(new Date(t.created_at * 1000).toISOString()) : "";
    return `<article><header><b>${esc(t.title || t.id)}</b><span>${esc(t.status)} · ${whenText}</span></header><pre>${esc(t.id)}\n指派：${esc(labels[t.assignee] || t.assignee)}${t.claimed_by ? " · 领取：" + esc(who) : ""}${t.created_by ? " · 投递：" + esc(t.created_by) : ""}${t.detail ? "\n" + esc(String(t.detail).slice(0, 300)) : ""}${t.outcome ? "\n结果：" + esc(String(t.outcome).slice(0, 300)) : ""}</pre></article>`;
  }).join("") || '<p class="empty">暂无投递箱任务</p>';
  return { count: tasks.length, html: `<p class="empty">${esc(summary)}</p>` + items };
}
async function page() {
  const s = await hub("/v1/state");
  const open = s.cards || [];
  const decisions = open.filter(c => c.kind !== "notice");
  const notices = open.filter(c => c.kind === "notice");
  const recent = (s.recentCards || []).slice(0, 20);
  const castRuns = (s.runs || []).filter(r => String(r.agent||"").startsWith("cast-") || r.agent === "gcp2-command").slice(0, 20);
  const castHtml = castRuns.map(r => `<article><header><b>${esc(r.rule)}</b><span>${esc(r.state)} · ${when(r.createdAt)}</span></header><pre>${esc(r.summary || r.error || "执行中…")}</pre></article>`).join("") || '<p class="empty">暂无派活任务</p>';
  const wb = workbenchHtml();
  const inbox = museInboxHtml();
  return `<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>中台卡片面板</title>
<style>body{font-family:system-ui,sans-serif;margin:0;background:#111;color:#eee}main{max-width:1100px;margin:auto;padding:16px}
h1{font-size:20px}.count{background:#c0392b;border-radius:12px;padding:2px 10px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px}
section{background:#1b1b1b;border-radius:12px;padding:12px}h2{font-size:16px;margin:4px 0 12px}
article{background:#242424;border-radius:10px;padding:12px;margin-bottom:12px}
header{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap}header span{color:#999;font-size:12px}
pre{white-space:pre-wrap;word-break:break-word;font:13px/1.5 system-ui;color:#ccc;max-height:300px;overflow:auto}
button{background:#2471a3;color:#fff;border:0;border-radius:8px;padding:8px 14px;margin:4px 4px 0 0;cursor:pointer}
button.ghost{background:#444}input{flex:1;background:#111;color:#eee;border:1px solid #444;border-radius:8px;padding:8px}
.row{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}.result{color:#82e0aa;font-size:13px}.empty{color:#888}</style></head>
<body><main><h1>中台卡片面板 <span class="count">待处理 ${open.length}</span></h1>
<div class="grid">
<section><h2>待决断（${decisions.length}）</h2>${decisions.map(c => cardHtml(c, "open")).join("") || '<p class="empty">没有待决断卡</p>'}</section>
<section><h2>未处理通知（${notices.length}）</h2>${notices.map(c => cardHtml(c, "open")).join("") || '<p class="empty">没有未处理通知</p>'}</section>
<section><h2>派活任务（${castRuns.length}）</h2>${castHtml}</section>
<section><h2>Muse 投递箱（${inbox.count}）</h2>${inbox.html}</section>
<section><h2>工作台（${wb.count}）</h2>${wb.html}</section>
<section><h2>最近已处理</h2>${recent.map(c => cardHtml(c, "done")).join("") || '<p class="empty">无</p>'}</section>
</div></main><script>
async function act(id,action,body){const r=await fetch('api/cards/'+id+'/'+action,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body)});
const j=await r.json().catch(()=>({}));if(!r.ok){alert(j.error||r.status);return}location.reload()}
function resolveCard(id){const reason=prompt('写一句处理结果','已处理');if(reason)act(id,'resolve',{reason})}
</script></body></html>`;
}
http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, "http://x");
    const m = url.pathname.match(/\/api\/cards\/(\d+)\/(answer|resolve)$/);
    if (req.method === "POST" && m) {
      let body = ""; for await (const ch of req) body += ch;
      const given = JSON.parse(body || "{}");
      const out = await hub(`/v1/cards/${m[1]}/${m[2]}`, { method: "POST", body: JSON.stringify(given) });
      res.writeHead(200, { "content-type": "application/json" }); return res.end(JSON.stringify(out));
    }
    if (req.method === "GET") {
      res.writeHead(200, { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" });
      return res.end(await page());
    }
    res.writeHead(404); res.end("not found");
  } catch (e) {
    res.writeHead(500, { "content-type": "application/json" }); res.end(JSON.stringify({ error: String(e.message || e) }));
  }
}).listen(PORT, "127.0.0.1", () => console.log("hub-panel on 127.0.0.1:" + PORT));
