#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一加11反向 SSH 隧道告警发卡消费者（仅用标准库，兼容 Python 3.8+）。"""

import json
import os
import sys

MAX_TEXT_LEN = 1500
FIXED_NOTE = "这是自动通知、未派 Muse 排查（手机在用户手里，服务器端排查不了手机端）。"
RECOVERY_HINT = "恢复提示：看手机是否开机联网、打开 Termux 确认隧道在跑、必要时重启 Termux。"
VALID_TYPES = ("phone.tunnel.down", "phone.tunnel.up")


def load_events(context_path):
    """从上下文 JSON 文件读取 events 列表，失败返回 None。"""
    if not context_path or not os.path.exists(context_path):
        return None
    try:
        with open(context_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    events = data.get("events")
    if not isinstance(events, list):
        return None
    return [ev for ev in events if isinstance(ev, dict)]


def _truncate_text(text, limit=MAX_TEXT_LEN):
    """按字符数截断正文，保证不超过上限。"""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _is_simulated_event(ev):
    summary = str(ev.get("summary") or "")
    detail = str(ev.get("detail") or "")
    return ("模拟测试" in summary) or ("模拟测试" in detail)


def build_fallback_card():
    """无法读取事件详情时的兜底通知卡。"""
    text = (
        "未能读取一加11反向 SSH 隧道事件详情（上下文文件缺失、格式异常或无有效事件）。\n\n"
        + FIXED_NOTE
    )
    return {
        "title": "一加11隧道通知（未能读取详情）",
        "text": _truncate_text(text, MAX_TEXT_LEN),
    }


def build_notice_cards(events):
    """将隧道事件列表转换为通知卡列表。"""
    matched = [ev for ev in (events or []) if ev.get("type") in VALID_TYPES]
    if not matched:
        return [build_fallback_card()]

    cards = []
    for ev in matched:
        ev_type = ev.get("type")
        simulated = _is_simulated_event(ev)
        if ev_type == "phone.tunnel.down":
            title = "一加11隧道掉线"
        else:
            title = "一加11隧道已恢复"
        if simulated:
            title += "（模拟测试）"

        summary = str(ev.get("summary") or "").strip()
        detail = str(ev.get("detail") or "").strip()
        parts = []
        if summary:
            parts.append(summary)
        if detail:
            parts.append(detail)
        if ev_type == "phone.tunnel.down":
            parts.append(RECOVERY_HINT)
        parts.append(FIXED_NOTE)

        body = "\n\n".join(parts)
        cards.append(
            {
                "title": title,
                "text": _truncate_text(body, MAX_TEXT_LEN),
            }
        )
    return cards


def main():
    context_path = os.environ.get("AGENT_AUTOLOOP_CONTEXT", "").strip()
    events = load_events(context_path)
    cards = build_notice_cards(events)
    if events is None or not [
        ev for ev in events if ev.get("type") in VALID_TYPES
    ]:
        receipt = "做完了：未能读取隧道事件详情，已生成兜底通知卡。"
    else:
        receipt = "做完了：已将 {} 条一加11隧道事件转为通知卡。".format(len(cards))

    print(receipt)
    print("```agent-autoloop")
    print(json.dumps({"notice": cards}, ensure_ascii=False, indent=2))
    print("```")
    return 0


if __name__ == "__main__":
    sys.exit(main())
