#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一加11 Termux 反向 SSH 隧道探活与防抖告警脚本（零 token，仅用标准库，兼容 Python 3.8+）。"""

import datetime
import json
import os
import socket
import sys
import tempfile
import time

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18022
DEFAULT_TIMEOUT = 5.0
DEFAULT_STATE_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "state.json"
)
# Asia/Shanghai 固定 UTC+8，兼容未内置 zoneinfo 的 Python 3.8
SHANGHAI_TZ = datetime.timezone(datetime.timedelta(hours=8))

INITIAL_STATE = {
    "status": "unknown",
    "consecutive_failures": 0,
    "down_since": None,
    "last_check": None,
    "last_error": None,
}


def format_ts_shanghai(epoch_ts):
    """将 epoch 秒格式化为 Asia/Shanghai 人读时间。"""
    dt = datetime.datetime.fromtimestamp(float(epoch_ts), tz=SHANGHAI_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def format_event_id_stamp(epoch_ts):
    """生成用于事件 ID 的时间戳（仅数字与连字符）。"""
    dt = datetime.datetime.fromtimestamp(float(epoch_ts), tz=SHANGHAI_TZ)
    return dt.strftime("%Y%m%d-%H%M")


def format_duration(seconds):
    """将秒数格式化为中文人读时长。"""
    total = max(0, int(round(seconds)))
    if total < 60:
        return "不到 1 分钟"
    minutes, _ = divmod(total, 60)
    hours, rem_minutes = divmod(minutes, 60)
    days, rem_hours = divmod(hours, 24)
    parts = []
    if days > 0:
        parts.append("{} 天".format(days))
    if rem_hours > 0:
        parts.append("{} 小时".format(rem_hours))
    if rem_minutes > 0:
        parts.append("{} 分钟".format(rem_minutes))
    if days == 0 and rem_hours == 0:
        return "约 {} 分钟".format(rem_minutes)
    return " ".join(parts)


def probe(host, port, timeout=DEFAULT_TIMEOUT):
    """TCP 连接目标并读取 SSH banner，以 SSH- 开头判定为连通。"""
    sock = None
    try:
        sock = socket.create_connection((host, int(port)), timeout=timeout)
        sock.settimeout(timeout)
        data = b""
        while len(data) < 256:
            chunk = sock.recv(256 - len(data))
            if not chunk:
                break
            data += chunk
            if b"\n" in chunk:
                break
        if not data:
            return False, "连接成功但未收到 SSH banner"
        banner = data.decode("utf-8", errors="replace").splitlines()[0].strip()
        if banner.startswith("SSH-"):
            return True, banner
        return False, "banner 异常: {}".format(banner[:80])
    except socket.timeout:
        return False, "连接或读取超时（{} 秒）".format(timeout)
    except OSError as exc:
        return False, "连接失败: {}".format(exc)
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def load_state(path):
    """读取状态文件；缺失或损坏时容错返回初始状态。"""
    if not path or not os.path.exists(path):
        return dict(INITIAL_STATE)
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return dict(INITIAL_STATE)
        status = raw.get("status", "unknown")
        if status not in ("up", "down", "unknown"):
            status = "unknown"
        failures = raw.get("consecutive_failures", 0)
        if not isinstance(failures, int) or isinstance(failures, bool) or failures < 0:
            failures = 0
        down_since = raw.get("down_since")
        if down_since is not None and (
            isinstance(down_since, bool) or not isinstance(down_since, (int, float))
        ):
            down_since = None
        last_check = raw.get("last_check")
        if last_check is not None and (
            isinstance(last_check, bool) or not isinstance(last_check, (int, float))
        ):
            last_check = None
        last_error = raw.get("last_error")
        if last_error is not None and not isinstance(last_error, str):
            last_error = str(last_error)
        return {
            "status": status,
            "consecutive_failures": failures,
            "down_since": down_since,
            "last_check": last_check,
            "last_error": last_error,
        }
    except (OSError, ValueError, TypeError):
        return dict(INITIAL_STATE)


def save_state_atomic(path, state):
    """原子写入状态文件（同目录临时文件 + fsync + os.replace）。"""
    target_dir = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def evaluate(state, ok, error, now_ts, simulated=False, target=None):
    """纯函数防抖状态机：返回 (events, new_state)。"""
    prev_status = state.get("status", "unknown")
    if prev_status not in ("up", "down", "unknown"):
        prev_status = "unknown"
    prev_failures = state.get("consecutive_failures", 0)
    if not isinstance(prev_failures, int) or isinstance(prev_failures, bool) or prev_failures < 0:
        prev_failures = 0
    prev_down_since = state.get("down_since")

    target_label = target or "{}:{}".format(DEFAULT_HOST, DEFAULT_PORT)
    sim_prefix = "【模拟测试】" if simulated else ""
    sim_suffix = "-sim" if simulated else ""
    stamp = format_event_id_stamp(now_ts)
    events = []

    if ok:
        if prev_status == "down":
            down_start = prev_down_since if prev_down_since is not None else now_ts
            duration_text = format_duration(now_ts - down_start)
            summary = "{}一加11反向 SSH 隧道已恢复（掉线{}）".format(
                sim_prefix, duration_text
            )
            detail_lines = []
            if simulated:
                detail_lines.append("模拟测试：本事件由测试模式触发，非真实故障。")
            detail_lines.extend(
                [
                    "恢复时间（Asia/Shanghai）：{}".format(format_ts_shanghai(now_ts)),
                    "首次掉线时间（Asia/Shanghai）：{}".format(
                        format_ts_shanghai(down_start)
                    ),
                    "掉线时长：{}".format(duration_text),
                    "探活目标：{}".format(target_label),
                ]
            )
            events.append(
                {
                    "id": "phone-tunnel-up-{}{}".format(stamp, sim_suffix),
                    "type": "phone.tunnel.up",
                    "subject": "phone-tunnel-up",
                    "summary": summary,
                    "detail": "\n".join(detail_lines),
                    "link": "",
                }
            )
        new_state = {
            "status": "up",
            "consecutive_failures": 0,
            "down_since": None,
            "last_check": now_ts,
            "last_error": None,
        }
        return events, new_state

    # 探活失败路径
    failures = prev_failures + 1
    if prev_failures == 0 or prev_down_since is None:
        first_fail_ts = now_ts
    else:
        first_fail_ts = prev_down_since

    if prev_status != "down" and failures >= 2:
        summary = "{}一加11反向 SSH 隧道持续掉线（连续失败 {} 次）".format(
            sim_prefix, failures
        )
        detail_lines = []
        if simulated:
            detail_lines.append("模拟测试：本事件由测试模式触发，非真实故障。")
        detail_lines.extend(
            [
                "连续失败次数：{}".format(failures),
                "首次失败时间（Asia/Shanghai）：{}".format(
                    format_ts_shanghai(first_fail_ts)
                ),
                "探活目标：{}".format(target_label),
                "本次错误：{}".format(error or "未知错误"),
                "可能原因：手机关机或重启中、Termux 被系统杀掉、手机网络切换或代理断开。",
                "补充说明：手机重启后 Shizuku 未启动不影响隧道，隧道恢复不依赖 Shizuku。",
            ]
        )
        events.append(
            {
                "id": "phone-tunnel-down-{}{}".format(stamp, sim_suffix),
                "type": "phone.tunnel.down",
                "subject": "phone-tunnel-down",
                "summary": summary,
                "detail": "\n".join(detail_lines),
                "link": "",
            }
        )
        new_status = "down"
    elif prev_status == "down":
        # 持续掉线期间不重复告警
        new_status = "down"
    else:
        # 首次失败（且此前不是 down），防抖静默
        new_status = prev_status

    new_state = {
        "status": new_status,
        "consecutive_failures": failures,
        "down_since": first_fail_ts,
        "last_check": now_ts,
        "last_error": error or "未知错误",
    }
    return events, new_state


def main():
    host = os.environ.get("PHONE_TUNNEL_HOST", DEFAULT_HOST).strip() or DEFAULT_HOST
    raw_port = os.environ.get("PHONE_TUNNEL_PORT", str(DEFAULT_PORT)).strip()
    try:
        port = int(raw_port)
    except ValueError:
        port = DEFAULT_PORT
    state_path = (
        os.environ.get("PHONE_TUNNEL_STATE", DEFAULT_STATE_FILE).strip()
        or DEFAULT_STATE_FILE
    )
    simulated = os.environ.get("PHONE_TUNNEL_SIMULATED", "").strip() == "1"

    target = "{}:{}".format(host, port)
    now_ts = time.time()
    state = load_state(state_path)
    ok, info = probe(host, port, timeout=DEFAULT_TIMEOUT)
    error = None if ok else info
    events, new_state = evaluate(
        state, ok, error, now_ts, simulated=simulated, target=target
    )

    try:
        save_state_atomic(state_path, new_state)
    except OSError as exc:
        # 状态写入失败不应导致巡视脚本返回非 0 退出码
        state_warn = "（状态写入失败：{}）".format(exc)
    else:
        state_warn = ""

    if events:
        ev = events[0]
        if ev["type"] == "phone.tunnel.down":
            receipt = "做完了：一加11隧道连续失败 {} 次，已生成掉线告警事件{}。".format(
                new_state["consecutive_failures"], state_warn
            )
        else:
            receipt = "做完了：一加11隧道已恢复，已生成恢复通知事件{}。".format(state_warn)
        print(receipt)
        print("```agent-autoloop")
        print(json.dumps({"events": events}, ensure_ascii=False, indent=2))
        print("```")
    else:
        if ok:
            print("做完了：一加11隧道探活正常（{}），无异常事件{}。".format(target, state_warn))
        elif new_state["status"] == "down":
            print(
                "做完了：一加11隧道仍处于掉线状态（连续失败 {} 次），已防抖静默{}。".format(
                    new_state["consecutive_failures"], state_warn
                )
            )
        else:
            print(
                "做完了：一加11隧道首次探活失败（{}），已记录并等待下轮确认{}。".format(
                    error, state_warn
                )
            )

    return 0


if __name__ == "__main__":
    sys.exit(main())
