#!/usr/bin/env python3
"""工作台自动清理：done/archived 任务的中间文件保留 30 天。

部署位置：oracle-v2ray ~/.agent-autoloop/work/workbench/cleanup.py
源文件：云电脑派活 skill scripts/hub/cleanup.py。
两段式：超 30 天先在 manifest 记 cleanup_warned_at 并发卡提醒，
再过 7 天宽限仍无人处理，才删该任务 20-work/ 内容（保留
30-output、HANDOFF、manifest、brief/input），manifest 同步
移除对应条目并记 history。active 任务永不自动删，只由配额卡提醒。
WB_CLEANUP_DRY=1 只报告不改动。
"""
import json
import os
import shutil
from datetime import datetime, timezone

ROOT = os.path.expanduser("~/agent-workbench")
RETAIN_DAYS = 30
GRACE_DAYS = 7
DRY = os.environ.get("WB_CLEANUP_DRY") == "1"


def du(path):
    total = 0
    for dp, _dns, fns in os.walk(path):
        for fn in fns:
            try:
                total += os.path.getsize(os.path.join(dp, fn))
            except OSError:
                pass
    return total


def parse(ts):
    return datetime.fromisoformat(ts).astimezone(timezone.utc)


def iter_tasks():
    for area in ("tasks", "archive"):
        base = os.path.join(ROOT, area)
        if not os.path.isdir(base):
            continue
        for dp, dns, fns in os.walk(base):
            if "manifest.json" in fns:
                yield dp
                dns[:] = []  # do not descend into a task


def main():
    now = datetime.now(timezone.utc)
    warned, cleaned = [], []
    for task_dir in iter_tasks():
        mpath = os.path.join(task_dir, "manifest.json")
        try:
            m = json.load(open(mpath))
        except Exception:
            continue
        if m.get("status") not in ("done", "archived"):
            continue
        try:
            age = (now - parse(m["updated_at"])).days
        except Exception:
            continue
        work = os.path.join(task_dir, "20-work")
        if age <= RETAIN_DAYS or not os.path.isdir(work) or du(work) == 0:
            continue
        task_id = m.get("task_id", os.path.basename(task_dir))
        warned_at = m.get("cleanup_warned_at")
        if not warned_at:
            warned.append(f"{task_id}（完成 {age} 天，20-work "
                          f"{du(work) / 1024:.1f}KB，{GRACE_DAYS} 天后清理）")
            if not DRY:
                m["cleanup_warned_at"] = now.astimezone().isoformat()
                m.setdefault("history", []).append({
                    "at": m["cleanup_warned_at"], "actor": "workbench-cleanup",
                    "action": "cleanup-warn",
                    "detail": f"20-work retained {RETAIN_DAYS}d, "
                              f"cleanup after {GRACE_DAYS}d grace"})
                with open(mpath, "w") as f:
                    json.dump(m, f, ensure_ascii=False, indent=2)
            continue
        if (now - parse(warned_at)).days < GRACE_DAYS:
            continue
        freed = du(work)
        cleaned.append(f"{task_id}（释放 {freed / 1024:.1f}KB）")
        if not DRY:
            for name in os.listdir(work):
                p = os.path.join(work, name)
                shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
            m["files"] = [f for f in m.get("files", [])
                          if not f["path"].startswith("20-work/")]
            m["cleanup_done_at"] = now.astimezone().isoformat()
            m.setdefault("history", []).append({
                "at": m["cleanup_done_at"], "actor": "workbench-cleanup",
                "action": "cleanup",
                "detail": f"deleted 20-work contents, freed {freed} bytes"})
            with open(mpath, "w") as f:
                json.dump(m, f, ensure_ascii=False, indent=2)
    parts = []
    if warned:
        parts.append(f"{len(warned)} 个任务已发清理提醒")
    if cleaned:
        parts.append(f"{len(cleaned)} 个任务已清理中间文件")
    print("做完了：工作台自动清理"
          + ("（dry-run）" if DRY else "")
          + ("，" + "，".join(parts) if parts else "，无到期任务"))
    if warned or cleaned:
        lines = []
        if warned:
            lines.append("将清理（宽限期内如需保留请更新任务）：\n- "
                         + "\n- ".join(warned))
        if cleaned:
            lines.append("已清理 20-work（30-output/HANDOFF/manifest 保留）：\n- "
                         + "\n- ".join(cleaned))
        print("```agent-autoloop")
        print(json.dumps({"notice": [{
            "title": "工作台自动清理", "text": "\n\n".join(lines),
        }]}, ensure_ascii=False))
        print("```")


if __name__ == "__main__":
    main()
