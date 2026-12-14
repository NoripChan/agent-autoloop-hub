// Tailscale webhooks, checked against the endpoint's secret and turned into hub events.
// Tailscale posts a JSON array; each request carries
//   Tailscale-Webhook-Signature: t=<unix seconds>,v1=<hex>
// where v1 is the hex HMAC-SHA256 of "<t>.<raw body>", keyed with the webhook secret.
// The secret is shown once when the endpoint is created in the Tailscale admin console.
//   rules.json:  "sources": { "tailscale": { "name": "Tailscale", "adapter": "tailscale-source" } }
//   secrets.env: AGENT_AUTOLOOP_SECRET_TAILSCALE=<secret shown once at creation>
// The address to give Tailscale is /v1/in/tailscale (Destination: None, so Tailscale
// sends its own JSON format, not a chat-tool format).
// It only translates: it makes no requests, and it can't be async.
// No timestamp window is enforced on purpose: Tailscale retries keep the original
// event time, so a strict 5-minute window would reject every legitimate retry.
// A verified request is always acknowledged: an element that can't be read is
// skipped instead of failing the whole batch, so one bad event never blocks the rest.
import { createHmac, timingSafeEqual } from "node:crypto";

type Input = { headers: Record<string, string | string[] | undefined>; body: string; secret: string };

// Plain-language label for each Tailscale event type, plus which data field names the thing it is about.
const LABELS: Record<string, [string, string]> = {
  nodeCreated: ["新设备加入内网", "deviceName"],
  nodeDeleted: ["设备离开内网", "deviceName"],
  nodeNeedsApproval: ["有新设备等审批", "deviceName"],
  nodeApproved: ["设备已批准", "deviceName"],
  nodeAuthorized: ["设备已授权", "deviceName"],
  nodeNeedsAuthorization: ["设备等授权", "deviceName"],
  nodeKeyExpiringInOneDay: ["设备密钥明天过期", "deviceName"],
  nodeKeyExpired: ["设备密钥已过期", "deviceName"],
  nodeNeedsSignature: ["设备等签名（Tailnet Lock）", "deviceName"],
  nodeSigned: ["设备已签名", "deviceName"],
  policyUpdate: ["内网策略文件已更新", "tailnet"],
  userCreated: ["新用户加入内网", "user"],
  userNeedsApproval: ["有新用户等审批", "user"],
  userApproved: ["用户已批准", "user"],
  userRoleUpdated: ["用户角色变了", "user"],
  exitNodeIPForwardingNotEnabled: ["出口节点没开 IP 转发", "deviceName"],
  subnetIPForwardingNotEnabled: ["子网路由没开 IP 转发", "deviceName"],
  test: ["测试事件，链路通了", "tailnet"],
  webhookUpdated: ["Webhook 配置已更新", "tailnet"],
  webhookDeleted: ["Webhook 已删除", "tailnet"],
};

function header(headers: Record<string, string | string[] | undefined>, name: string): string {
  const found = Object.entries(headers).find(([key]) => key.toLowerCase() === name);
  const value = found?.[1];
  return String(Array.isArray(value) ? value[0] ?? "" : value ?? "");
}

function verify(headerValue: string, body: string, secret: string): boolean {
  if (!secret || !headerValue) return false;
  const parts: Record<string, string> = {};
  for (const element of headerValue.split(",")) {
    const index = element.indexOf("=");
    if (index > 0) parts[element.slice(0, index).trim()] = element.slice(index + 1).trim();
  }
  const timestamp = parts.t ?? "";
  const signature = parts.v1 ?? "";
  if (!/^\d+$/.test(timestamp) || !signature) return false;
  const expected = createHmac("sha256", secret).update(`${timestamp}.`).update(body).digest("hex");
  const given = Buffer.from(signature.toLowerCase(), "utf8");
  const wanted = Buffer.from(expected, "utf8");
  return given.length === wanted.length && timingSafeEqual(given, wanted);
}

// The hub only allows identifier characters in a subject; anything else becomes "-".
function clean(value: string, limit: number): string {
  return String(value ?? "").replace(/[^A-Za-z0-9#._:/@-]/g, "-").slice(0, limit) || "-";
}

function translate(event: Record<string, unknown>): Record<string, string> | null {
  if (!event || typeof event !== "object") return null;
  const type = String(event.type ?? "");
  if (!type) return null;
  const data = (event.data ?? {}) as Record<string, unknown>;
  const tailnet = String(event.tailnet ?? "");
  const [label, field] = LABELS[type] ?? [`Tailscale 事件 ${type}`, "deviceName"];
  const name =
    String(data[field] ?? data.deviceName ?? data.user ?? tailnet ?? "").trim() || tailnet || type;
  const timestamp = String(event.timestamp ?? "");
  const identifier = clean(name, 80);
  const id = clean(`tailscale:${type}:${timestamp}:${identifier}`, 200);
  const summaryParts = [label, name].filter(Boolean).join("：");
  const summary =
    type === "nodeKeyExpiringInOneDay" && data.expiration
      ? `${summaryParts}（到期 ${String(data.expiration).slice(0, 10)}）`
      : summaryParts;
  const detailLines = [String(event.message ?? "")];
  if (data.actor) detailLines.push(`操作人：${String(data.actor)}`);
  if (data.managedBy) detailLines.push(`归属：${String(data.managedBy)}`);
  if (data.oldRoles || data.newRoles)
    detailLines.push(`角色：${String(data.oldRoles ?? "")} → ${String(data.newRoles ?? "")}`);
  const link = typeof data.url === "string" && /^[\x20-\x7e]+$/.test(data.url) ? data.url.slice(0, 500) : "";
  return {
    id,
    type: `tailscale.${type}`,
    subject: identifier,
    summary: summary.slice(0, 200),
    detail: detailLines.filter(Boolean).join("\n").slice(0, 4000),
    ...(link ? { link } : {}),
  };
}

export default function tailscaleSource({ headers, body, secret }: Input) {
  if (!verify(header(headers, "tailscale-webhook-signature"), body, secret)) {
    throw new Error("signature");
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    return [];
  }
  const events = Array.isArray(parsed) ? parsed : [parsed];
  const out = [];
  for (const event of events) {
    const translated = translate(event as Record<string, unknown>);
    if (translated) out.push(translated);
  }
  return out;
}
