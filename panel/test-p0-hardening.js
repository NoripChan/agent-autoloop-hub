const assert = require("node:assert/strict");
const { test } = require("node:test");
const http = require("node:http");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { once } = require("node:events");

test("panel P0", { timeout: 50000 }, async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "panel-p0-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const config = path.join(dir, "config.json");
  const inbox = path.join(dir, "tasks.json");
  fs.writeFileSync(config, JSON.stringify({ owner: "fixture" }));
  const tasks = Array.from({ length: 2123 }, (_, id) => ({ id, created_at: 1700000000 + id }));
  fs.writeFileSync(inbox, JSON.stringify({ tasks }));

  const calls = [];
  let stateDelayMs = 0;
  const cards = Array.from({ length: 12 }, (_, id) => ({ id, kind: id === 2 ? "decision" : "notice" }));
  const hub = http.createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    calls.push({ path: req.url, body: raw && JSON.parse(raw) });
    if (req.url === "/v1/state") {
      if (stateDelayMs) await new Promise(resolve => setTimeout(resolve, stateDelayMs));
      return res.end(JSON.stringify({ cards }));
    }
    if (req.url === "/v1/cards/91/answer") return res.writeHead(500).end("private detail");
    if (req.url === "/v1/cards/92/answer") return res.writeHead(307, { location: "/redirected" }).end();
    if (req.url === "/v1/cards/93/answer" || /^\/v1\/cards\/([4-9]|10|11)\/resolve$/.test(req.url)) {
      res.writeHead(200);
      res.write("{");
      return; // 挂起响应体，验证超时也覆盖读取阶段
    }
    res.end('{"changed":true}');
  });
  hub.listen(0, "127.0.0.1");
  await once(hub, "listening");
  t.after(() => { hub.close(); hub.closeAllConnections(); });
  const child = spawn(process.execPath, [path.join(__dirname, "server.js")], {
    env: {
      ...process.env, HUB_PANEL_PORT: "0", HUB_PANEL_CONFIG_FILE: config,
      HUB_PANEL_INBOX_FILE: inbox, HUB_PANEL_WORKBENCH_ROOT: dir,
      HUB_PANEL_DB_FILE: path.join(dir, "missing.db"),
      HUB_PANEL_HUB_URL: "http://127.0.0.1:" + hub.address().port
    },
    stdio: ["ignore", "pipe", "inherit"]
  });
  t.after(async () => {
    if (child.exitCode === null && child.signalCode === null) {
      const done = once(child, "exit");
      child.kill();
      await done;
    }
  });
  const [line] = await Promise.race([
    once(child.stdout, "data"),
    once(child, "exit").then(() => { throw new Error("panel exited before listening"); })
  ]);
  child.stdout.resume();
  const port = Number(line.toString().match(/:(\d+)/)[1]);
  const answer = "/api/cards/1/answer";
  const resolve = "/api/cards/1/resolve";
  const batch = "/api/notices/resolve-all";
  function post(route, data, status, headers = {}, unfinished = false) {
    return new Promise((accept, reject) => {
      const req = http.request({
        host: "127.0.0.1", port, path: route, method: "POST",
        headers: { "content-type": "application/json", ...headers }
      }, async res => {
        try {
          let raw = "";
          for await (const chunk of res) raw += chunk;
          assert.equal(res.statusCode, status, route + " " + raw);
          assert.doesNotMatch(raw, /private detail/);
          accept(JSON.parse(raw));
        } catch (e) { reject(e); }
      });
      req.on("error", reject);
      req.setTimeout(35000, () => req.destroy(new Error("panel timed out")));
      if (unfinished) req.write(data);
      else req.end(typeof data === "string" ? data : JSON.stringify(data));
    });
  }

  await t.test("Origin, Host, Content-Type, JSON, 16 KiB", async () => {
    for (const route of [answer, resolve, batch]) {
      await post(route, {}, 403, { origin: "https://example.org" });
      await post(route, {}, 403, { host: "localhost.example.org:3351" });
      await post(route, {}, 415, { "content-type": "text/plain" });
      await post(route, "{", 400);
    }
    await post(answer, "x".repeat(16385), 413);
    await post(answer, "中".repeat(5462), 413, {}, true);
    assert.equal(calls.length, 0);
    for (const host of ["panel.noripchan.dpdns.org", "panel.noripchan.cv"]) {
      await post(answer, { choice: 0 }, 200, {
        origin: "https://" + host, host: host + ":443", "content-type": "application/json; charset=utf-8"
      });
    }
    await post(answer, '{"choice":1}'.padEnd(16384), 200, { host: "localhost:3351" });
  });

  await t.test("answer, resolve and resolve-all field whitelists", async () => {
    await post(answer, { choice: 0, other: "drop" }, 200);
    assert.deepEqual(calls.at(-1).body, { choice: 0 });
    await post(answer, { text: "好".repeat(4000), reason: "drop" }, 200);
    assert.deepEqual(calls.at(-1).body, { text: "好".repeat(4000) });
    for (const choice of [-1, 0.5, "1", null, 2 ** 53]) await post(answer, { choice }, 400);
    for (const data of [{}, { choice: 0, text: "" }, { text: 1 }, { text: "x".repeat(4001) }])
      await post(answer, data, 400);
    await post(resolve, { extra: true }, 200);
    assert.deepEqual(calls.at(-1).body, { reason: "" });
    await post(resolve, { reason: "x".repeat(501) }, 400);
    await post(batch, { ids: "1" }, 400);
    await post(batch, { ids: Array(101).fill(1) }, 400);
    await post(batch, { ids: [1], reason: false }, 400);
    const reason = "字".repeat(500);
    const result = await post(batch, { ids: [0, -1, 1, 1, 2, "3", 3.5], reason, extra: 1 }, 200);
    assert.deepEqual(result, { resolved: [1], failed: [], total: 1, unprocessed: 0 });
    assert.deepEqual(calls.at(-1), { path: "/v1/cards/1/resolve", body: { reason } });
  });

  await t.test("search stops after offset 2000 without duplicates", async () => {
    const search = query => fetch("http://127.0.0.1:" + port + "/api/search?types=dispatch&" + query);
    for (const q of ["offset=1.5", "limit=1.5", "offset=abc", "limit="])
      assert.equal((await search(q)).status, 400);
    const first = await (await search("")).json();
    assert.deepEqual([first.offset, first.limit, first.total], [0, 50, 2123]);
    const seen = new Set();
    let offset = 0;
    while (true) {
      const page = await (await search("limit=100&offset=" + offset)).json();
      assert.equal(page.offset, offset);
      assert.equal(page.nextOffset, offset + 100);
      assert.equal(page.hasMore, offset < 2000);
      for (const item of page.items) seen.add(item.id);
      if (!page.hasMore) break;
      offset = page.nextOffset;
    }
    assert.equal(seen.size, 2100);
  });

  await t.test("502 hides errors and refuses redirects", async () => {
    for (const id of [91, 92]) await post("/api/cards/" + id + "/answer", { choice: 0 }, 502);
    assert.ok(!calls.some(c => c.path === "/redirected"));
  });

  await t.test("6s state reads succeed, writes time out at 5s, batch ends at 30s", async t => {
    stateDelayMs = 6000;
    t.after(() => { stateDelayMs = 0; });
    const start = Date.now();
    const [result] = await Promise.all([
      post(batch, { ids: [1, 4, 5, 6, 7, 8, 9, 10, 11] }, 200),
      fetch("http://127.0.0.1:" + port + "/").then(async res => {
        assert.equal(res.status, 200);
        await res.text();
      }),
      post("/api/cards/93/answer", { choice: 1 }, 502).then(() => {
        assert.ok(Math.abs(Date.now() - start - 5000) < 1500);
      })
    ]);
    assert.ok(Math.abs(Date.now() - start - 30000) < 1500);
    assert.deepEqual(result.resolved, [1]);
    // 读状态耗时 6 秒，剩余 24 秒只够 4 次完整的写超时。
    assert.equal(result.failed.length, 4);
    assert.equal(result.unprocessed, 4);
    assert.ok(!calls.some(c => c.path === "/v1/cards/9/resolve"));
  });
});
