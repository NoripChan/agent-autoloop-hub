#!/usr/bin/env python3
"""P0 故障通知：把事件详情转成一张中台通知卡。只读，不碰生产。"""
import json, os, sys

ctx_path = os.environ.get("AGENT_AUTOLOOP_CONTEXT", "")
title = "P0 故障通知"
text = "收到一条 P0 故障事件，但上下文里没有事件详情。"
try:
    with open(ctx_path, encoding="utf-8") as f:
        ctx = json.load(f)
    events = ctx.get("events", [])
    if events:
        ev = events[0]
        subject = ev.get("subject", "未知")
        summary = ev.get("summary", "")
        detail = ev.get("detail", "")
        title = "P0 故障通知：" + str(subject)
        text = (summary + "\n\n" + detail).strip()[:1500] if (summary or detail) else text
except Exception as e:
    text = "读取事件上下文失败：" + str(e)

print("做完了：P0 故障已通知")
print("```agent-autoloop")
print(json.dumps({"notice": [{"title": title, "text": text}]}, ensure_ascii=False))
print("```")
