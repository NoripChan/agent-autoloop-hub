#!/usr/bin/env python3
"""工作台配额检查：每天一次，正常静默，异常才发通知卡。零 token。

部署位置：oracle-v2ray ~/.agent-autoloop/work/workbench/quota_check.py
源文件：云电脑派活 skill scripts/hub/quota_check.py。只读。
检查：总容量 20GB（16GB 提醒）、整盘可用（13G 告警/11G 严重）、
tasks/ 里超过 30 天未更新且未归档的任务。
WB_QUOTA_FORCE=1 时强制发一张测试通知（只用于手动验证发卡路径）。
"""
import json
import os
import shutil
from datetime import datetime, timezone

ROOT = os.path.expanduser("~/agent-workbench")
CAP = 20 * 1024**3
WARN = 16 * 1024**3
DISK_WARN = 13 * 1024**3
DISK_CRIT = 11 * 1024**3
STALE_DAYS = 30


def du(path):
    total = 0
    for dp, _dns, fns in os.walk(path):
        for fn in fns:
            try:
                total += os.path.getsize(os.path.join(dp, fn))
            except OSError:
                pass
    return total


def gb(n):
    return f"{n / 1024**3:.2f}GB"


problems = []
if not os.path.isdir(ROOT):
    problems.append("工作台目录 ~/agent-workbench 不存在")
    total, free, stale = 0, shutil.disk_usage(os.path.expanduser("~")).free, []
else:
    total = du(ROOT)
    free = shutil.disk_usage(os.path.expanduser("~")).free
    if total >= CAP:
        problems.append(f"工作台已达上限：{gb(total)} / 20GB")
    elif total >= WARN:
        problems.append(f"工作台超过 80%：{gb(total)} / 20GB，请归档清理")
    if free < DISK_CRIT:
        problems.append(f"整盘可用仅 {gb(free)}，低于 11GB，中台余量告急")
    elif free < DISK_WARN:
        problems.append(f"整盘可用 {gb(free)}，低于 13GB 告警线")
    stale = []
    now = datetime.now(timezone.utc)
    tasks_dir = os.path.join(ROOT, "tasks")
    if os.path.isdir(tasks_dir):
        for name in sorted(os.listdir(tasks_dir)):
            mpath = os.path.join(tasks_dir, name, "manifest.json")
            try:
                m = json.load(open(mpath))
                updated = datetime.fromisoformat(m["updated_at"])
            except Exception:
                continue
            age = (now - updated.astimezone(timezone.utc)).days
            if age > STALE_DAYS and m.get("status") != "archived":
                stale.append(f"{name}（{age} 天未更新，状态 {m.get('status')}）")
    if stale:
        problems.append(f"{len(stale)} 个任务超过 {STALE_DAYS} 天未动："
                        + "；".join(stale[:10]))

if os.environ.get("WB_QUOTA_FORCE") == "1":
    problems.append("手动强制测试通知（WB_QUOTA_FORCE=1），非真实异常")

summary = f"工作台 {gb(total)}/20GB，整盘可用 {gb(free)}"
if problems:
    print(f"做完了：工作台配额检查发现 {len(problems)} 项需注意（{summary}）")
    print("```agent-autoloop")
    print(json.dumps({"notice": [{
        "title": "工作台配额告警",
        "text": summary + "\n\n" + "\n".join("- " + p for p in problems),
    }]}, ensure_ascii=False))
    print("```")
else:
    print(f"做完了：工作台配额正常（{summary}，无超期任务）")
