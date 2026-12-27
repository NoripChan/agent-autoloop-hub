#!/usr/bin/env python3
"""AX3600 remote log watcher for zero-token 5-minute patrol."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

DEFAULT_LOG_PATH = "/var/log/ax3600/ax3600.log"
DEFAULT_STATE_PATH = str(Path(__file__).resolve().parent / "state.json")
DEFAULT_STALE_SECONDS = 900
COOLDOWN_SECONDS = 3600

ALERT_EVENT_TYPE = "ax3600.log.alert"
BANIP_EVENT_TYPE = "ax3600.banip.ban"
BANIP_SUBJECT = "banip-ban"
BANIP_MAX_DETAIL_ITEMS = 20

AUTH_FAILURE_PATTERNS = (
    "Failed password",
    "Invalid user",
    "authentication failure",
)
PASSWORD_LOGIN_PATTERNS = (
    "Accepted password",
    "Accepted keyboard-interactive",
)
PUBKEY_FAILURE_PATTERN = "Failed publickey"
FW_DROP_PATTERN = "drop wan in"

BANIP_ADD_RE = re.compile(
    r"\badd IP(?:\s+range)?\s+'([^']+)'\s*\(([^)]*)\)\s+to\s+blocklist\.v[46]\s+[Ss]et\b"
)
BANIP_CNT_RE = re.compile(r"\bcnt:\s*(\d+)")
BANIP_EXPIRY_RE = re.compile(r"\bexpiry:\s*([^,)\s]+)")

AUTH_FAILURE_THRESHOLD = 3
PUBKEY_FAILURE_THRESHOLD = 10
# 实测路由器防火墙丢弃日志限速 10 条/分钟，5 分钟日常公网扫描饱和约 49-52 条；
# 阈值须远高于饱和值才不会被日常扫描误触发。100 相当于 20 条/分钟，当前限速下实际不会触发，
# 真实洪泛不能靠限速后的日志计数判断；若日后调高路由器日志限速，此阈值才重新有意义。
FW_DROP_THRESHOLD = 100

ALERT_LABELS = {
    "stale": "日志停更或缺失",
    "password-login": "检测到密码登录成功",
    "auth-failure": "认证失败集中出现",
    "pubkey-failure": "公钥认证失败集中出现",
    "fw-drop-surge": "WAN 入站丢包激增",
    "test": "测试告警回执",
}


def load_state(state_path: Path) -> Dict[str, Any]:
    if not state_path.exists():
        return {"inode": None, "offset": 0, "last_alerts": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"inode": None, "offset": 0, "last_alerts": {}}
        last_alerts = data.get("last_alerts")
        if not isinstance(last_alerts, dict):
            last_alerts = {}
        inode = data.get("inode")
        offset = data.get("offset", 0)
        if not isinstance(offset, int) or offset < 0:
            offset = 0
        return {"inode": inode, "offset": offset, "last_alerts": last_alerts}
    except (OSError, json.JSONDecodeError, ValueError):
        return {"inode": None, "offset": 0, "last_alerts": {}}


def save_state_atomic(state_path: Path, state: Dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{state_path.name}.",
        suffix=".tmp",
        dir=str(state_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, state_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _date_hour(now_ts: float) -> str:
    return time.strftime("%Y%m%d%H", time.gmtime(now_ts))


def _date_minute(now_ts: float) -> str:
    return time.strftime("%Y%m%d%H%M", time.gmtime(now_ts))


def _is_in_cooldown(last_alerts: Dict[str, Any], kind: str, now_ts: float) -> bool:
    last_ts = last_alerts.get(kind)
    if not isinstance(last_ts, (int, float)):
        return False
    return (now_ts - float(last_ts)) < COOLDOWN_SECONDS


def _scan_lines(lines: Sequence[str]) -> Dict[str, int]:
    counts = {
        "password-login": 0,
        "auth-failure": 0,
        "pubkey-failure": 0,
        "fw-drop-surge": 0,
    }
    for line in lines:
        if any(p in line for p in PASSWORD_LOGIN_PATTERNS):
            counts["password-login"] += 1
        if any(p in line for p in AUTH_FAILURE_PATTERNS):
            counts["auth-failure"] += 1
        if PUBKEY_FAILURE_PATTERN in line:
            counts["pubkey-failure"] += 1
        if FW_DROP_PATTERN in line:
            counts["fw-drop-surge"] += 1
    return counts


def parse_banip_bans(lines: Sequence[str]) -> List[Dict[str, Optional[str]]]:
    """Extract unique banIP ban entries preserving first-seen order."""
    bans: List[Dict[str, Optional[str]]] = []
    seen = set()
    for line in lines:
        match = BANIP_ADD_RE.search(line)
        if not match:
            continue
        target = match.group(1).strip()
        if not target or target in seen:
            continue
        seen.add(target)
        meta = match.group(2)
        cnt_match = BANIP_CNT_RE.search(meta)
        expiry_match = BANIP_EXPIRY_RE.search(meta)
        bans.append({
            "target": target,
            "expiry": expiry_match.group(1).strip() if expiry_match else None,
            "cnt": cnt_match.group(1).strip() if cnt_match else None,
        })
    return bans


def _build_banip_event(
    bans: Sequence[Dict[str, Optional[str]]],
    now_ts: float,
) -> Dict[str, str]:
    targets = [str(item["target"]) for item in bans]
    digest_input = f"{now_ts:.6f}|" + ",".join(targets)
    short_hash = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()[:8]
    event_id = f"ax3600-banip-ban-{_date_minute(now_ts)}-{short_hash}"

    expiries = {item.get("expiry") for item in bans if item.get("expiry")}
    if len(expiries) == 1 and all(item.get("expiry") for item in bans):
        only_expiry = next(iter(expiries))
        summary = f"banIP 自动封禁 {len(bans)} 个 IP（{only_expiry}）"
    else:
        summary = f"banIP 自动封禁 {len(bans)} 个 IP"

    detail_lines: List[str] = []
    for item in bans[:BANIP_MAX_DETAIL_ITEMS]:
        parts: List[str] = [str(item["target"])]
        expiry = item.get("expiry")
        cnt = item.get("cnt")
        if expiry:
            parts.append(f"expiry: {expiry}")
        if cnt is not None:
            parts.append(f"cnt: {cnt}")
        if len(parts) == 1:
            detail_lines.append(parts[0])
        else:
            detail_lines.append(f"{parts[0]} ({', '.join(parts[1:])})")
    if len(bans) > BANIP_MAX_DETAIL_ITEMS:
        detail_lines.append(f"另有 {len(bans) - BANIP_MAX_DETAIL_ITEMS} 个")

    return {
        "id": event_id,
        "type": BANIP_EVENT_TYPE,
        "subject": BANIP_SUBJECT,
        "summary": summary,
        "detail": "\n".join(detail_lines),
        "link": "",
    }


def _build_event(kind: str, summary: str, detail: str, now_ts: float) -> Dict[str, str]:
    return {
        "id": f"ax3600-log-{kind}-{_date_hour(now_ts)}",
        "type": ALERT_EVENT_TYPE,
        "subject": kind,
        "summary": summary,
        "detail": detail,
        "link": "",
    }


def _emit_autoloop(
    events: List[Dict[str, str]],
    title: Optional[str] = None,
    text: Optional[str] = None,
) -> None:
    payload: Dict[str, Any] = {"events": events}
    if title is not None and text is not None:
        payload["notice"] = [
            {
                "title": title,
                "text": text,
            }
        ]
    print("```agent-autoloop")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print("```")


def _run_test_alert(now_ts: float) -> int:
    summary = "AX3600 日志巡视测试告警（测试）"
    detail = "这是 --test-alert 触发的模拟测试回执，未读取日志文件，未写入状态文件。"
    event = _build_event("test", summary, detail, now_ts)
    title = "AX3600 日志告警（测试）"
    text = "【测试】AX3600 日志巡视测试告警已生成，已派 Muse 排查（投递箱，任一 Muse 领取）。"
    print(f"做完了：已输出测试告警回执（测试，未读日志、未改状态）。")
    _emit_autoloop([event], title, text)
    return 0


def evaluate_alerts(
    log_path: Path,
    state: Dict[str, Any],
    now_ts: float,
    stale_seconds: int,
) -> Tuple[List[Dict[str, str]], Dict[str, Any], int]:
    """Return (events_to_emit, new_state, new_lines_scanned)."""
    last_alerts = dict(state.get("last_alerts") or {})
    triggered: List[Tuple[str, str, str]] = []
    banip_bans: List[Dict[str, Optional[str]]] = []
    scanned_count = 0

    if not log_path.exists():
        new_state = {
            "inode": state.get("inode"),
            "offset": int(state.get("offset") or 0),
            "last_alerts": last_alerts,
        }
        triggered.append((
            "stale",
            "AX3600 远程日志不存在",
            f"日志文件不存在，无法完成本轮巡视（阈值 {stale_seconds} 秒）。",
        ))
    else:
        st = log_path.stat()
        cur_inode = st.st_ino
        cur_size = st.st_size
        age_seconds = max(0, int(now_ts - st.st_mtime))

        if (now_ts - st.st_mtime) > stale_seconds:
            triggered.append((
                "stale",
                "AX3600 远程日志超时未更新",
                f"日志距今 {age_seconds} 秒未更新，超过阈值 {stale_seconds} 秒。",
            ))

        prev_inode = state.get("inode")
        prev_offset = int(state.get("offset") or 0)
        reset_to_eof = (
            prev_inode is None
            or prev_inode != cur_inode
            or cur_size < prev_offset
        )

        if reset_to_eof:
            new_offset = cur_size
        else:
            new_offset = prev_offset
            new_lines: List[str] = []
            if cur_size > prev_offset:
                with log_path.open("rb") as fh:
                    fh.seek(prev_offset)
                    chunk = fh.read()
                new_offset = prev_offset + len(chunk)
                text = chunk.decode("utf-8", errors="replace")
                new_lines = text.splitlines()
                scanned_count = len(new_lines)
            counts = _scan_lines(new_lines)
            banip_bans = parse_banip_bans(new_lines)
            if counts["password-login"] >= 1:
                triggered.append((
                    "password-login",
                    f"检测到密码登录成功 {counts['password-login']} 次",
                    f"新增日志中命中密码登录成功事件 {counts['password-login']} 次。",
                ))
            if counts["auth-failure"] >= AUTH_FAILURE_THRESHOLD:
                triggered.append((
                    "auth-failure",
                    f"认证失败 {counts['auth-failure']} 次",
                    f"新增日志中认证失败合计 {counts['auth-failure']} 次（阈值 {AUTH_FAILURE_THRESHOLD} 次）。",
                ))
            if counts["pubkey-failure"] >= PUBKEY_FAILURE_THRESHOLD:
                triggered.append((
                    "pubkey-failure",
                    f"公钥认证失败 {counts['pubkey-failure']} 次",
                    f"新增日志中公钥认证失败 {counts['pubkey-failure']} 次（阈值 {PUBKEY_FAILURE_THRESHOLD} 次）。",
                ))
            if counts["fw-drop-surge"] >= FW_DROP_THRESHOLD:
                triggered.append((
                    "fw-drop-surge",
                    f"WAN 入站丢包 {counts['fw-drop-surge']} 次",
                    f"新增日志中 WAN 入站丢包 {counts['fw-drop-surge']} 次（阈值 {FW_DROP_THRESHOLD} 次）。",
                ))

        new_state = {
            "inode": cur_inode,
            "offset": new_offset,
            "last_alerts": last_alerts,
        }

    events: List[Dict[str, str]] = []
    for kind, summary, detail in triggered:
        if _is_in_cooldown(last_alerts, kind, now_ts):
            continue
        events.append(_build_event(kind, summary, detail, now_ts))
        last_alerts[kind] = now_ts

    # banIP 封禁为自动处置，不走 1 小时冷却；每轮最多聚合 1 个事件
    if banip_bans:
        events.append(_build_banip_event(banip_bans, now_ts))

    new_state["last_alerts"] = last_alerts
    return events, new_state, scanned_count


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AX3600 remote log watcher")
    parser.add_argument("--log", default=DEFAULT_LOG_PATH, help="Path to AX3600 log file")
    parser.add_argument("--state", default=DEFAULT_STATE_PATH, help="Path to state.json")
    parser.add_argument("--now", type=float, default=None, help="Override current epoch seconds")
    parser.add_argument(
        "--stale-seconds",
        type=int,
        default=DEFAULT_STALE_SECONDS,
        help="Stale threshold in seconds",
    )
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="Emit a test alert receipt without reading log or writing state",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    now_ts = float(args.now) if args.now is not None else time.time()

    if args.test_alert:
        return _run_test_alert(now_ts)

    log_path = Path(args.log)
    state_path = Path(args.state)
    state = load_state(state_path)
    events, new_state, scanned_count = evaluate_alerts(
        log_path=log_path,
        state=state,
        now_ts=now_ts,
        stale_seconds=args.stale_seconds,
    )
    save_state_atomic(state_path, new_state)

    if not events:
        print(f"做完了：AX3600 日志巡视正常（扫描新行 {scanned_count} 条，无新告警）。")
        return 0

    normal_events = [ev for ev in events if ev.get("type") != BANIP_EVENT_TYPE]
    banip_events = [ev for ev in events if ev.get("type") == BANIP_EVENT_TYPE]

    if banip_events and not normal_events:
        # 仅 banIP 封禁事件：只输出 events，不输出 notice（由 notify_banip.py 发卡避免双卡）
        summary = banip_events[0].get("summary") or "banIP 自动封禁"
        print(f"做完了：{summary}。")
        _emit_autoloop(events)
        return 0

    kinds = [ev["subject"] for ev in normal_events]
    labels = [ALERT_LABELS.get(k, k) for k in kinds]
    summary_text = "、".join(labels)
    print(f"做完了：AX3600 日志巡视发现异常告警（{len(normal_events)} 项：{summary_text}）。")
    title = f"AX3600 日志告警：{summary_text}"
    text = (
        f"本轮巡视发现 {len(normal_events)} 项告警（{', '.join(kinds)}），"
        "已派 Muse 排查（投递箱，任一 Muse 领取）。"
    )
    _emit_autoloop(events, title, text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
