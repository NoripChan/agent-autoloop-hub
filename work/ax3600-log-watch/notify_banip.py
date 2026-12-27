#!/usr/bin/env python3
"""Agent-Autoloop consumer that converts ax3600.banip.ban events into one notice card."""

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence

BANIP_EVENT_TYPE = "ax3600.banip.ban"
NOTICE_TITLE = "AX3600 banIP 自动封禁"
FOOTER_TEXT = (
    "这是自动处置通知，未派 Muse 排查。若是你自己的设备被误封，"
    "告诉任一 Muse 解封，或等封禁到期自动恢复。"
)
MAX_TEXT_LEN = 1500
FALLBACK_BODY = "检测到 banIP 自动封禁事件，但未能读取到封禁详情。"


def build_notice(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    ban_events = [
        ev for ev in events
        if isinstance(ev, dict) and ev.get("type") == BANIP_EVENT_TYPE
    ]
    if not ban_events:
        body = FALLBACK_BODY
        text = f"{body}\n\n{FOOTER_TEXT}"
    else:
        sections: List[str] = []
        for ev in ban_events:
            summary = str(ev.get("summary") or "").strip()
            detail = str(ev.get("detail") or "").strip()
            if summary and detail:
                sections.append(f"{summary}\n{detail}")
            elif summary:
                sections.append(summary)
            elif detail:
                sections.append(detail)
        body = "\n\n".join(sections) if sections else FALLBACK_BODY
        suffix = f"\n\n{FOOTER_TEXT}"
        max_body_len = max(0, MAX_TEXT_LEN - len(suffix))
        if len(body) > max_body_len:
            if max_body_len > 1:
                body = body[: max_body_len - 1].rstrip() + "…"
            else:
                body = body[:max_body_len]
        text = f"{body}{suffix}"

    if len(text) > MAX_TEXT_LEN:
        text = text[:MAX_TEXT_LEN]

    return {
        "notice": [
            {
                "title": NOTICE_TITLE,
                "text": text,
            }
        ]
    }


def _load_events_from_context() -> List[Dict[str, Any]]:
    ctx_path = os.environ.get("AGENT_AUTOLOOP_CONTEXT", "").strip()
    if not ctx_path:
        return []
    try:
        raw = Path(ctx_path).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    events = data.get("events")
    if not isinstance(events, list):
        return []
    return [ev for ev in events if isinstance(ev, dict)]


def main() -> int:
    events = _load_events_from_context()
    payload = build_notice(events)
    print("做完了：AX3600 banIP 封禁已通知")
    print("```agent-autoloop")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print("```")
    return 0


if __name__ == "__main__":
    sys.exit(main())
