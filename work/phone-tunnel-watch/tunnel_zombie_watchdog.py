#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一加11反向隧道僵尸会话静默自愈看门狗（零 token，仅标准库）。

背景（2026-12-31 / 2027-01-01 两次实踩）：
手机网络切换后，oracle-v2ray 上旧隧道 sshd 会话成僵尸占住
127.0.0.1:18022；手机新隧道每约 14 秒重连都 bind Address already
in use，转发无 SSH banner，必须人工杀僵尸才恢复。服务器侧
ClientAliveInterval=0 不回收死会话；隧道与普通登录共用 ubuntu
账号，sshd Match 无法只圈隧道会话，故用本看门狗自愈。

判定（全部满足才杀，防误杀健康隧道）：
1. 18022 有监听进程；
2. banner 探针连续两次失败（间隔 REPROBE_DELAY 秒）；
3. auth.log 最近 BIND_WINDOW 秒内有 >=2 条 18022 bind 失败
   （证明手机正在重试、被现有监听挡住；健康隧道不会有此证据，
   手机 sshd 单独挂掉时也不会有，不会误杀）。

动作：只杀占用 18022 的那个 sshd 会话进程（校验属主与 cmdline，
绝不杀 sshd 主监听），静默记日志，不发任何告警卡
（用户 2026-12-28 已删隧道掉线告警，不要恢复）。
手机侧隧道循环会在约 10 秒后重连绑回。
"""

import datetime
import fcntl
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time

HOST = os.environ.get("TUNNEL_WATCH_HOST", "127.0.0.1")
PORT = int(os.environ.get("TUNNEL_WATCH_PORT", "18022"))
AUTH_LOG = os.environ.get("TUNNEL_WATCH_AUTH_LOG", "/var/log/auth.log")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get(
    "TUNNEL_WATCH_STATE", os.path.join(BASE_DIR, "zombie-watchdog-state.json")
)
LOG_FILE = os.environ.get(
    "TUNNEL_WATCH_LOG", os.path.join(BASE_DIR, "zombie-watchdog.log")
)
LOCK_FILE = os.environ.get(
    "TUNNEL_WATCH_LOCK", os.path.join(BASE_DIR, "zombie-watchdog.lock")
)
PROBE_TIMEOUT = float(os.environ.get("TUNNEL_WATCH_PROBE_TIMEOUT", "8"))
REPROBE_DELAY = float(os.environ.get("TUNNEL_WATCH_REPROBE_DELAY", "20"))
BIND_WINDOW = int(os.environ.get("TUNNEL_WATCH_BIND_WINDOW", "180"))
BIND_MIN = int(os.environ.get("TUNNEL_WATCH_BIND_MIN", "2"))
# 测试注入：跳过 /proc 属主/cmdline 校验（仅模拟测试用，生产勿设）
SKIP_PROC_CHECK = os.environ.get("TUNNEL_WATCH_SKIP_PROC_CHECK") == "1"


def log(msg):
    line = "{} {}".format(
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg
    )
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line)


def probe_banner(host, port, timeout=PROBE_TIMEOUT):
    """连接并读 SSH banner，SSH- 开头为健康。"""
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
        if data.startswith(b"SSH-"):
            return True, data.decode("utf-8", "replace").splitlines()[0].strip()
        return False, "no-banner:{!r}".format(data[:40])
    except OSError as exc:
        return False, "probe-error:{}".format(exc)
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def parse_listener_pid(ss_output, port):
    """从 `ss -tlnp` 输出里找监听指定端口的 pid。"""
    for line in ss_output.splitlines():
        if ":{0} ".format(port) not in line and ":{0}\t".format(port) not in line:
            # ss 列对齐用空格，本地地址列形如 127.0.0.1:18022
            if not re.search(r":{0}\s".format(port), line):
                continue
        m = re.search(r'users:\(\("[^"]+",pid=(\d+),', line)
        if m:
            return int(m.group(1))
    return None


def listener_pid(port):
    # sshd 会话进程清了 dumpable，普通 ss 看不到它的 pid（2027-01-01
    # 模拟实测），必须 sudo ss；ubuntu 有免密 sudo。无 sudo 时回退普通 ss。
    for cmd in (["sudo", "-n", "ss", "-tlnp"], ["ss", "-tlnp"]):
        try:
            out = subprocess.run(
                cmd, capture_output=True, text=True, timeout=10
            ).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        pid = parse_listener_pid(out, port)
        if pid is not None:
            return pid
    return None


_MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}

_BIND_RE = re.compile(
    r"^([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{2}):(\d{2}):(\d{2})\s+\S+\s+"
    r"sshd\[\d+\]: error: bind \[127\.0\.0\.1\]:(\d+): Address already in use"
)


def count_recent_bind_failures(lines, port, now_epoch, window=BIND_WINDOW):
    """统计窗口内指定端口的 bind 失败条数（auth.log 传统时间戳，无年份）。"""
    now = datetime.datetime.fromtimestamp(now_epoch)
    count = 0
    for line in lines:
        m = _BIND_RE.match(line)
        if not m or int(m.group(6)) != int(port):
            continue
        month = _MONTHS.get(m.group(1))
        if not month:
            continue
        try:
            ts = datetime.datetime(
                now.year, month, int(m.group(2)),
                int(m.group(3)), int(m.group(4)), int(m.group(5)),
            )
        except ValueError:
            continue
        # 跨年：解析结果比现在超前超过一天，说明是去年的日志
        if (ts - now).total_seconds() > 86400:
            ts = ts.replace(year=now.year - 1)
        age = (now - ts).total_seconds()
        if 0 <= age <= window:
            count += 1
    return count


def recent_bind_failures(port, now_epoch):
    try:
        size = os.path.getsize(AUTH_LOG)
        with open(AUTH_LOG, "rb") as f:
            if size > 2 * 1024 * 1024:
                f.seek(size - 2 * 1024 * 1024)
                f.readline()
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return 0
    return count_recent_bind_failures(text.splitlines(), port, now_epoch)


def proc_ok_to_kill(pid):
    """只允许杀本用户属主的 sshd 会话进程，绝不杀主监听。"""
    if SKIP_PROC_CHECK:
        return True, "skip-proc-check(test)"
    try:
        with open("/proc/{}/cmdline".format(pid), "rb") as f:
            cmdline = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        with open("/proc/{}/status".format(pid), encoding="utf-8") as f:
            status = f.read()
    except OSError as exc:
        return False, "proc-read-failed:{}".format(exc)
    uid_m = re.search(r"^Uid:\s+(\d+)", status, re.M)
    if not uid_m or int(uid_m.group(1)) != os.getuid():
        return False, "uid-mismatch:{}".format(uid_m.group(1) if uid_m else "?")
    if "sshd" not in cmdline:
        return False, "not-sshd:{}".format(cmdline[:80])
    if "[listener]" in cmdline or " -D" in cmdline:
        return False, "main-listener-refused"
    return True, cmdline.strip()[:80]


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def kill_zombie(pid):
    os.kill(pid, signal.SIGTERM)
    for _ in range(30):
        time.sleep(0.1)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "term"
        except PermissionError:
            break
    # SIGSTOP 模拟/真僵尸可能不处理 TERM，补 KILL
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return "term"
    return "kill"


def decide(banner_ok, pid, bind_count):
    """纯判定函数，便于单测。返回动作字符串。"""
    if banner_ok:
        return "healthy"
    if pid is None:
        return "no-listener"
    if bind_count < BIND_MIN:
        return "wait-no-bind-evidence"
    return "reprobe-then-kill"


def main():
    lock_fd = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # 上一轮还在跑
    now = time.time()
    state = load_state()
    ok, info = probe_banner(HOST, PORT)
    if ok:
        state.update({"last_check": now, "status": "healthy", "banner": info,
                      "consecutive_failures": 0})
        save_state(state)
        return 0
    pid = listener_pid(PORT)
    bind_count = recent_bind_failures(PORT, now) if pid else 0
    action = decide(ok, pid, bind_count)
    state.update({"last_check": now, "status": action, "probe": info,
                  "listener_pid": pid, "bind_failures_recent": bind_count,
                  "consecutive_failures": state.get("consecutive_failures", 0) + 1})
    if action != "reprobe-then-kill":
        save_state(state)
        return 0
    # 第二次探针确认，防单次探针抖动误杀
    time.sleep(REPROBE_DELAY)
    ok2, info2 = probe_banner(HOST, PORT)
    pid2 = listener_pid(PORT)
    if ok2 or pid2 != pid:
        state.update({"status": "recovered-before-kill", "probe2": info2,
                      "listener_pid2": pid2, "consecutive_failures": 0})
        save_state(state)
        log("banner 恢复或监听已变更，不杀 pid={} probe2={}".format(pid, info2))
        return 0
    allowed, why = proc_ok_to_kill(pid)
    if not allowed:
        state.update({"status": "kill-refused", "reason": why})
        save_state(state)
        log("拒绝杀 pid={} 原因={} bind_failures={}".format(pid, why, bind_count))
        return 0
    how = kill_zombie(pid)
    state.update({"status": "killed-zombie", "last_kill_at": time.time(),
                  "last_killed_pid": pid, "kill_method": how,
                  "consecutive_failures": 0})
    save_state(state)
    log("已杀僵尸隧道会话 pid={} method={} bind_failures_recent={} "
        "probe={} probe2={} proc={}".format(pid, how, bind_count, info, info2, why))
    return 0


if __name__ == "__main__":
    sys.exit(main())
