// The hub's open incident card is the checkpoint: no second scheduler, database, or pre-acknowledgement cursor.
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

type Target = { id: string; name: string; url: string; contains: string };
type Observation = { ok: boolean; reason: string };
type Context = { events: { id: string }[]; open: { card: number; title: string }[] };
type Receipt = {
  notice?: { key: string; title: string; text: string }[];
  resolve?: { card: number; reason: string }[];
  events?: { id: string; type: string; subject: string; summary: string; detail: string; link: string }[];
};

export async function probe(target: Target, request = fetch): Promise<Observation> {
  // Network and body-read failures are observations of the monitored site, not a successful check.
  try {
    const response = await request(target.url, {
      redirect: "manual",
      cache: "no-store",
      signal: AbortSignal.timeout(20_000),
      headers: { "user-agent": "agent-autoloop-site-check/1.0", "accept-encoding": "gzip" },
    });
    if (response.status !== 200) {
      await response.body?.cancel().catch(() => {});
      return { ok: false, reason: `返回 ${response.status}` };
    }
    // The health marker sits near the top of the page: stop reading once it appears
    // instead of downloading the whole homepage every five minutes.
    const reader = response.body?.getReader();
    if (!reader) {
      if (!(await response.text()).includes(target.contains)) return { ok: false, reason: "缺少约定的健康内容" };
      return { ok: true, reason: "状态为 200，且包含约定的健康内容" };
    }
    const decoder = new TextDecoder();
    let tail = "";
    for (;;) {
      const { done, value } = await reader.read();
      const text = tail + decoder.decode(value, { stream: !done });
      if (text.includes(target.contains)) {
        await reader.cancel().catch(() => {});
        return { ok: true, reason: "状态为 200，且包含约定的健康内容" };
      }
      if (done) return { ok: false, reason: "缺少约定的健康内容" };
      tail = text.slice(-(target.contains.length - 1));
    }
  } catch {
    return { ok: false, reason: "连接、读取失败或超过 20 秒未完成" };
  }
}

export function receipt(target: Target, observation: Observation, context: Context): Receipt {
  const title = `${target.name}暂时无法正常访问`;
  const open = context.open.filter((card) => card.title === title);
  const changed = observation.ok ? open.length > 0 : open.length === 0;
  if (!changed) return {};
  const id = createHash("sha256")
    .update(JSON.stringify([target.id, context.events.map((e) => e.id), observation.ok]))
    .digest("hex");
  return {
    ...(observation.ok
      ? { resolve: open.map(({ card }) => ({ card, reason: `巡检已恢复：${observation.reason}` })) }
      : {
          notice: [
            {
              key: `site-${target.id}`,
              title,
              text: "自动巡检发现异常，已派给 Muse 同事排查（投递箱，任一 Muse 领取）；恢复后会更新这张卡片。",
            },
          ],
        }),
    events: [
      {
        id,
        type: observation.ok ? "site.recovered" : "site.down",
        subject: target.id,
        summary: observation.ok ? "网站巡检已恢复" : "网站巡检发现异常",
        detail: observation.reason,
        link: new URL(target.url).href,
      },
    ],
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const target: Target = JSON.parse(readFileSync(process.argv[2], "utf8"));
  const url = new URL(target.url);
  if (
    !/^[A-Za-z0-9_.-]{1,60}$/.test(target.id) ||
    !target.name ||
    target.name.length > 100 ||
    !target.contains ||
    !["http:", "https:"].includes(url.protocol) ||
    url.username ||
    url.password ||
    url.search ||
    url.hash
  ) {
    throw new Error("检查 site.json：填写站点编号、名称、关键内容和不含凭据、查询参数或片段的 HTTP 地址");
  }
  const context: Context = JSON.parse(readFileSync(process.env.AGENT_AUTOLOOP_CONTEXT!, "utf8"));
  const observation = await probe(target);
  console.log(
    `巡检完成：${observation.reason}\n\n\`\`\`agent-autoloop\n${JSON.stringify(receipt(target, observation, context))}\n\`\`\``,
  );
}
