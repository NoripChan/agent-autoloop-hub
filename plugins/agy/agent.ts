// Antigravity CLI (agy) print-mode agent plugin — DRAFT, not yet validated
// against a real agy run. Status 2026-11-04:
//  - Verified read-only on 4 VPS: agy 1.4.5 (GCP), 1.5.0 (v2ray, only host
//    with `acp`), 1.4.9 (Oracle New), 1.4.7 (AWS); all have -p/--print,
//    --output-format text/json/stream-json, --mode plan/accept-edits/auto,
//    --model, --agent, --effort low|medium|high|xhigh|max, --continue/-c,
//    --conversation <ID>, --add-dir, --sandbox, --print-timeout.
//  - NOT verified: the real json/stream-json output fields (session id,
//    last message, usage). Until one harmless read-only print run on a
//    real host is approved and its output is read, this plugin uses
//    --output-format text and is STATELESS: each run is a new conversation,
//    resume is not relied on. Do not enable session resume for agy rules
//    until that validation lands.
//  - NEVER use --dangerously-skip-permissions. It bypasses approval and
//    conflicts with askFirst. access mapping is plan / accept-edits / auto.
//  - Non-interactive SSH PATH has no agy; login shell resolves it, and
//    findProgram falls back to the per-host absolute paths below.
//  - Local plugins must not import from the engine's worker/ tree (that
//    path only exists for built-in plugins in the repo); types and
//    findProgram are defined inline, as in examples/plugins/hello-agent.
import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";

type Turn = {
  prompt: string; session: string; resume: string | null; cwd: string;
  model?: string; effort?: string; access: "read" | "edit" | "full";
  command?: string[]; contextFile: string; folder: string;
};
type Reading = { text?: string; session?: string; usage?: object; error?: string; finished?: boolean };

const MODE = { read: "plan", edit: "accept-edits", full: "auto" } as const;
const FALLBACK_BINARIES = [
  "/home/ubuntu/.local/bin/agy",
  "/home/norip/.local/bin/agy",
];

function findProgram(name: string): string | null {
  try {
    const printed = execFileSync(process.env.SHELL ?? "/bin/sh", ["-lc", `command -v ${name}`], {
      encoding: "utf8", timeout: 15_000, stdio: ["ignore", "pipe", "ignore"],
    });
    const onPath = printed.trim().split("\n").at(-1) || null;
    if (onPath) return onPath;
  } catch {}
  return FALLBACK_BINARIES.find(existsSync) ?? null;
}

const tail = (text: string, length = 300) => text.trim().slice(-length);

export default {
  command: (turn: Turn): string[] => {
    const program = findProgram("agy");
    if (!program) throw new Error("找不到 agy：先装好并登录");
    return [
      program,
      "-p", turn.prompt,
      "--output-format", "text",
      // agy default print-timeout is 0 = wait forever; a plugin must set one.
      // 600s is a draft; tune it to the rule's timeout once real runs are measured.
      "--print-timeout", "600s",
      "--mode", MODE[turn.access],
      ...(turn.model ? ["--model", turn.model] : []),
      ...(turn.effort ? ["--effort", turn.effort] : []),
      // Stateless draft: resume/conversation are deliberately NOT passed
      // until the real output format is validated (see header).
      "--add-dir", turn.folder,
    ];
  },
  read(stdout: string, code: number | null, stderr: string): Reading {
    if (code === null) return {};
    if (code !== 0) return { error: tail(stderr || stdout) || `agy 退出码 ${code}`, finished: true };
    const text = stdout.trim();
    if (!text) return { error: "agy 没有留下结果", finished: true };
    return { text, finished: true };
  },
  check(): string | null {
    try {
      const program = findProgram("agy");
      if (!program) return "agy 没有装好或不在 PATH：先装好并登录";
      // `agy models` proves model access without running a prompt or burning quota.
      // There is no `agy auth status` subcommand; do not invent one.
      execFileSync(program, ["models"], { encoding: "utf8", timeout: 20_000, stdio: ["ignore", "pipe", "pipe"] });
      return null;
    } catch (error) {
      return `agy 用不了：${(error as Error).message.split("\n")[0]}`;
    }
  },
};
