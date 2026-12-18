#!/usr/bin/env python3
"""Run a backup command and report its real result to the hub.

Replaces the old hub agent command shape
    backup.sh >> log 2>&1; echo '做完了…'
which swallowed the exit code, so the hub always saw success and a failed
backup was invisible (found 2026-12-18, fleet backup hub integration).

Usage:
    run_backup_report.py --name <显示名> --subject <slug> --log <日志路径> -- <命令...>

Behaviour:
  - runs the command, appends its combined output to --log (if given);
  - success (exit 0 and no 没跑成 marker in output): first stdout line is
    「做完了：<名>备份成功 …」with the package/size/MD5 lines lifted from
    the output tail, exit 0. With rule tell=always this becomes the card.
  - failure (non-zero exit, or the command printed 没跑成 but exited 0 —
    Mac backup_pull.py does that): first line 「没跑成：<名>备份失败
    退出码=N」, then log tail, then a hub receipt emitting a
    backup.failed event (rule must declare emits backup-watch /
    backup.failed) so the inbox rule dispatches a Muse to investigate.
    Exits with the command's exit code (1 if it exited 0 but said 没跑成).
"""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

SUMMARY_RE = re.compile(
    r"(Backup completed|OK[: (]|做完了|integrity verified|MD5|md5|"
    r"备份镜像完成|rotation done)", re.IGNORECASE)


def summarise(output, limit=3):
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    hits = [ln for ln in lines if SUMMARY_RE.search(ln)]
    picked = hits[-limit:] if hits else lines[-limit:]
    # Strip leading [timestamp] so the card line stays readable.
    picked = [re.sub(r"^\[[0-9: -]+\]\s*", "", ln) for ln in picked]
    return "；".join(picked)[:500]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--subject", required=True)
    ap.add_argument("--log", default="")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        print(f"没跑成：{args.name}备份失败，未给出备份命令")
        return 2
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        output = (proc.stdout or "") + (proc.stderr or "")
        rc = proc.returncode
    except Exception as e:  # command missing, not executable, ...
        output = f"启动备份命令失败：{e}"
        rc = 127
    if args.log:
        try:
            with open(args.log, "a", encoding="utf-8") as f:
                f.write(output)
                if output and not output.endswith("\n"):
                    f.write("\n")
        except OSError as e:
            output += f"\n(写日志 {args.log} 失败：{e})"
    said_failed = "没跑成" in output
    if rc == 0 and not said_failed:
        detail = summarise(output)
        print(f"做完了：{args.name}备份成功" + (f"，{detail}" if detail else ""))
        return 0
    exit_code = rc if rc != 0 else 1
    tail = "\n".join(output.splitlines()[-20:])[-1500:]
    print(f"没跑成：{args.name}备份失败 退出码={exit_code}")
    if tail:
        print(tail)
    event = {
        "id": f"backup-failed-{args.subject}-{int(time.time())}",
        "type": "backup.failed",
        "subject": args.subject,
        "summary": f"{args.name}备份失败（退出码 {exit_code}）",
        "detail": tail or "无输出，详见备份日志 " + (args.log or "（未配置）"),
        "link": "",
    }
    print("```agent-autoloop")
    print(json.dumps({"events": [event]}, ensure_ascii=False))
    print("```")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
