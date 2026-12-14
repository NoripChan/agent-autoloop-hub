// Bark channel with end-to-end encryption (AES-128-CBC), per https://bark.day.app/#/en-us/encryption.
// The hub sends plain text to the channel; the channel encrypts it before it
// leaves this machine, so Bark's server only ever sees ciphertext.
// Config (config.json, never in rules.json):
//   "channels": { "bark": { "key": "<hub channel key>", "device_key": "<Bark device key>" } }
// Secret (secrets.env, loaded at hub start, never in config.json or rules.json):
//   AGENT_AUTOLOOP_SECRET_BARK=<16-char encryption key, same one set in the Bark app>
// The app must have the same 16-char key configured, or pushes show "Decryption Failed".
// Each push encrypts {"title": "中台", "body": "<card text>"} with a fresh random
// 16-char IV, and posts ciphertext + iv to https://api.day.app/<device_key> as form data.
// Local plugin: must not import from the engine's host/ tree; types are inline.
import { createCipheriv, randomBytes } from "node:crypto";

type Card = {
  id: number; version: number; ref: string | null; kind: "ask" | "notice";
  state: "open" | "decided" | "done" | "closed"; title: string; text: string;
  options: string[]; recommend: number | null; choice: number | null;
  answer: string | null; result: string | null; link: string | null;
};
type ChannelContext = {
  hub: {
    nextCard(wait: number): Promise<{ card: Card | null }>;
    delivered(card: number, version: number, ref: string | null): Promise<unknown>;
    failed(card: number, version: number, error: string): Promise<unknown>;
    answer(card: number, given: { choice?: number; text?: string; by?: string; ref?: string }): Promise<{ changed: boolean }>;
  };
  options: Record<string, unknown>;
  log: (line: string) => void;
  signal: AbortSignal;
};

function words(card: Card): string {
  const choices = card.options.map((option, index) => `${index + 1}. ${option}`).join("\n");
  const parts = [card.title, card.text, ...(card.state === "open" ? [choices, card.link] : [])];
  return parts.filter(Boolean).join("\n\n");
}

// AES-128-CBC, key and IV are the UTF-8 bytes of their 16-char strings
// (the same conversion the docs example does with xxd -ps for openssl).
export function encryptText(plaintext: string, key: string, ivStr: string): string {
  const cipher = createCipheriv("aes-128-cbc", Buffer.from(key, "utf8"), Buffer.from(ivStr, "utf8"));
  return Buffer.concat([cipher.update(plaintext, "utf8"), cipher.final()]).toString("base64");
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

export default async function bark({ hub, options, log, signal }: ChannelContext) {
  const deviceKey = String(options.device_key ?? "");
  const key = process.env.AGENT_AUTOLOOP_SECRET_BARK ?? "";
  if (!deviceKey) {
    log("bark: no device_key in config, channel stopped");
    return;
  }
  if (Buffer.byteLength(key, "utf8") !== 16) {
    log("bark: encryption key missing or not 16 chars (secrets.env AGENT_AUTOLOOP_SECRET_BARK), channel stopped");
    return;
  }
  while (!signal.aborted) {
    let card: Card | null;
    try {
      ({ card } = await hub.nextCard(50));
    } catch (error) {
      log(`couldn't reach the hub: ${error}`);
      await sleep(10_000);
      continue;
    }
    if (!card) continue;
    // It can't change a message once sent: an update has nothing to do.
    if (card.ref) {
      await hub.delivered(card.id, card.version, card.ref);
      continue;
    }
    try {
      const ivStr = randomBytes(8).toString("hex"); // 16 hex chars, fresh per push
      const payload = JSON.stringify({ title: "中台", body: words(card) });
      const ciphertext = encryptText(payload, key, ivStr);
      const response = await fetch(`https://api.day.app/${deviceKey}`, {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({ ciphertext, iv: ivStr }),
        signal: AbortSignal.timeout(30_000),
      });
      if (!response.ok) throw new Error(`返回 ${response.status}`);
      const result = (await response.json()) as { code?: number; message?: string };
      if (result.code !== 200) throw new Error(`Bark ${result.code}: ${result.message ?? ""}`);
      await hub.delivered(card.id, card.version, `sent-${card.id}`);
    } catch (error) {
      log(`card ${card.id} not sent: ${error}`);
      await hub.failed(card.id, card.version, String(error)).catch(() => {});
    }
  }
}
