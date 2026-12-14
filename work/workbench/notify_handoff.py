#!/usr/bin/env python3
"""工作台交接通知：把 workbench.handoff/alert 事件转成中台通知卡。

部署位置：oracle-v2ray ~/.agent-autoloop/work/workbench/notify_handoff.py
源文件：云电脑派活 skill scripts/hub/notify_handoff.py。只读，不碰生产。
"""
import json
import os

ctx_path = os.environ.get("AGENT_AUTOLOOP_CONTEXT", "")
title = "工作台交接"
text = "收到一条工作台事件，但上下文里没有事件详情。"
try:
    with open(ctx_path, encoding="utf-8") as f:
        ctx = json.load(f)
    events = ctx.get("events", [])
    if events:
        ev = events[0]
        subject = ev.get("subject", "未知任务")
        summary = ev.get("summary", "")
        detail = ev.get("detail", "")
        kind = "工作台告警" if ev.get("type") == "workbench.alert" else "工作台交接"
        title = f"{kind}：{subject}"
        text = (summary + "\n\n" + detail).strip()[:1500] or text
except Exception as e:
    text = "读取事件上下文失败：" + str(e)

print("做完了：工作台交接已通知")
print("```agent-autoloop")
print(json.dumps({"notice": [{"title": title, "text": text}]},
                 ensure_ascii=False))
print("```")
