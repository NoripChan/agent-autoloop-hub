// Telegram channel for agent-autoloop, modelled on plugins/feishu/channel.ts.
// Config (config.json, 0600, never in rules.json):
//   "channels": { "telegram": { "key": "<hub channel key>", "botToken": "<bot token>",
//                               "chatId": "<private chat id>", "userId": "<allowed telegram user id>" } }
// Rules (rules.json): "channels": { "telegram": { "name": "Telegram", "answerers": ["<user id>"] } }
// Delivery: hub.nextCard(50) loop, sendMessage with inline keyboard for open ask
// cards, editMessageText/editMessageReplyMarkup for later versions (ref = message_id).
// Listening: getUpdates long polling (outbound only, no public URL needed).
// Only one process may poll getUpdates for a bot, otherwise callbacks are raced.
// Only callbacks from the configured userId are forwarded to hub.answer;
// the hub also checks answerers + original message ref.
// Local plugins live in <home>/plugins/<name>/, so they must not import
// from the engine's host/ tree (that path only exists for built-in plugins
// in the repo). Types are defined inline, as in examples/plugins/hello-channel.
// v2ray fix (2026-11-05): Node global fetch (undici) times out on
// api.telegram.org from v2ray even though curl and node:https succeed, because
// undici still tries the unreachable IPv6 address. This plugin therefore uses
// node:https with a family:4-only DNS lookup instead of fetch.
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

import https from "node:https";
import dns from "node:dns";

type TgMessage = { message_id: number; chat?: { id: number } };

// Force IPv4 only: v2ray has no working global IPv6, and undici fetch
// stalls on the IPv6 address even when IPv4 works.
function lookup4(host: string, opts: any, cb: any): void {
  dns.lookup(host, { family: 4, all: !!opts.all }, (err: any, addr: any, fam: any) => {
    if (err) return cb(err);
    if (opts.all) return cb(null, addr);
    return cb(null, addr, fam);
  });
}

function outcomeOf(card: Card): string | null {
  const chosen = card.choice === null ? card.answer : card.options[card.choice];
  if (card.state === "decided") return `你选了「${chosen}」，已记录，等待处理。`;
  if (card.state === "done") return `你选了「${chosen}」。${card.result ? `已执行：${card.result}` : "已执行。"}`;
  if (card.state === "closed" && card.kind === "ask") return `不用决定了：${card.result ?? ""}`;
  return card.state === "closed" && card.result ? card.result : null;
}

function renderText(card: Card): string {
  const outcome = outcomeOf(card);
  const parts = [card.title, card.text];
  if (card.state === "open" && card.kind === "ask") {
    parts.push(card.options.map((o, i) => `${i + 1}. ${o}`).join("\n"));
  }
  if (outcome) parts.push(outcome);
  if (card.link) parts.push(card.link);
  const text = parts.filter(Boolean).join("\n\n");
  // Telegram message limit is 4096 characters; keep a margin for the outcome line.
  return text.length > 4000 ? text.slice(0, 3997) + "…" : text;
}

function keyboard(card: Card) {
  if (card.state !== "open" || card.kind !== "ask" || !card.options.length) return undefined;
  return {
    inline_keyboard: card.options.map((label, index) => [
      {
        text: card.recommend === index ? `★ ${label}` : label,
        callback_data: `${card.id}:${index}`,
      },
    ]),
  };
}

export default async function telegram({ hub, options, log, signal }: ChannelContext) {
  const token = options.botToken as string;
  const chatId = options.chatId as string;
  const userId = String(options.userId ?? "");
  const apiBase = (options.apiBase as string | undefined) ?? "https://api.telegram.org";
  if (!token || !chatId || !userId) {
    throw new Error("Telegram 通道要在 config.json 写 botToken、chatId、userId");
  }

  async function call(method: string, body: Record<string, unknown>): Promise<any> {
    const url = new URL(`${apiBase}/bot${token}/${method}`);
    const payload = JSON.stringify(body);
    const data: any = await new Promise((resolve, reject) => {
      const req = https.request(
        {
          hostname: url.hostname,
          port: url.port ? Number(url.port) : 443,
          path: url.pathname + url.search,
          method: "POST",
          headers: {
            "content-type": "application/json",
            "content-length": Buffer.byteLength(payload),
          },
          lookup: lookup4,
          timeout: 60_000,
        },
        (res) => {
          let text = "";
          res.on("data", (chunk) => (text += chunk));
          res.on("end", () => {
            try {
              resolve(JSON.parse(text));
            } catch {
              resolve({});
            }
          });
        }
      );
      req.on("timeout", () => req.destroy(new Error("telegram request timeout")));
      req.on("error", reject);
      req.write(payload);
      req.end();
    });
    if (!data.ok) {
      const err = new Error(`telegram ${method}: ${data.description ?? "request failed"}`);
      (err as any).tgDescription = data.description ?? "";
      throw err;
    }
    return data.result;
  }

  async function deliver() {
    while (!signal.aborted) {
      let card: Card | null;
      try {
        ({ card } = await hub.nextCard(50));
      } catch (error) {
        log(`couldn't reach the hub: ${error}`);
        await new Promise((r) => setTimeout(r, 10_000));
        continue;
      }
      if (!card) continue;
      try {
        const text = renderText(card);
        const reply_markup = keyboard(card);
        let ref = card.ref;
        if (ref) {
          try {
            await call("editMessageText", {
              chat_id: chatId, message_id: Number(ref), text,
              ...(reply_markup ? { reply_markup } : {}),
            });
            if (!reply_markup) {
              // Clear stale buttons when a card is no longer open.
              await call("editMessageReplyMarkup", {
                chat_id: chatId, message_id: Number(ref), reply_markup: { inline_keyboard: [] },
              }).catch(() => {});
            }
          } catch (error: any) {
            // Same text as before is not a failure; the card was already shown.
            if (!String(error?.tgDescription ?? "").includes("message is not modified")) throw error;
          }
        } else {
          const sent: TgMessage = await call("sendMessage", {
            chat_id: chatId, text, ...(reply_markup ? { reply_markup } : {}),
          });
          ref = String(sent.message_id);
        }
        await hub.delivered(card.id, card.version, ref);
      } catch (error) {
        log(`card ${card.id} not sent: ${error}`);
        await hub.failed(card.id, card.version, String(error)).catch(() => {});
      }
    }
  }

  async function listen() {
    let offset: number | undefined;
    while (!signal.aborted) {
      try {
        const result: any[] = await call("getUpdates", {
          offset, timeout: 50, allowed_updates: ["callback_query"],
        });
        for (const update of result ?? []) {
          offset = update.update_id + 1;
          const query = update.callback_query;
          if (!query) continue;
          const fromId = String(query.from?.id ?? "");
          const data = String(query.data ?? "");
          const match = /^(\d+):(\d+)$/.exec(data);
          if (fromId !== userId || !match) {
            await call("answerCallbackQuery", {
              callback_query_id: query.id, text: "只有配置的回答人可以回答这张卡片。",
            }).catch(() => {});
            continue;
          }
          const cardId = Number(match[1]);
          const choice = Number(match[2]);
          const messageId = query.message ? String(query.message.message_id) : "";
          try {
            const answer = await hub.answer(cardId, { choice, by: fromId, ref: messageId });
            await call("answerCallbackQuery", {
              callback_query_id: query.id,
              text: answer.changed ? "已记录。" : "这张卡片已经处理过了。",
            }).catch(() => {});
            log(`card ${cardId}: answered by ${fromId}, ${answer.changed ? "counted" : "already settled"}`);
          } catch (error) {
            await call("answerCallbackQuery", {
              callback_query_id: query.id, text: "回答未被中台接受，请在聊天里查看卡片状态。",
            }).catch(() => {});
            log(`card ${cardId}: answer not accepted: ${error}`);
          }
        }
      } catch (error) {
        log(`telegram getUpdates failed: ${error}`);
        await new Promise((r) => setTimeout(r, 10_000));
      }
    }
  }

  await Promise.all([deliver(), listen()]);
}
