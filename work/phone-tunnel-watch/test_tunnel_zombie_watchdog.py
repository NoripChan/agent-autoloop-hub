#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tunnel_zombie_watchdog 单元测试（标准库 unittest）。"""

import datetime
import os
import socket
import threading
import unittest

os.environ.setdefault("TUNNEL_WATCH_REPROBE_DELAY", "0")
import tunnel_zombie_watchdog as w


class _BannerServer:
    def __init__(self, payload):
        self.payload = payload
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        self._t = threading.Thread(target=self._serve, daemon=True)
        self._t.start()

    def _serve(self):
        while not self._stop:
            try:
                self.sock.settimeout(0.5)
                conn, _ = self.sock.accept()
            except OSError:
                continue
            if self.payload:
                conn.sendall(self.payload)
            conn.close()

    def close(self):
        self._stop = True
        self.sock.close()


class ZombieWatchdogTest(unittest.TestCase):
    def test_probe_healthy(self):
        srv = _BannerServer(b"SSH-2.0-OpenSSH_10.6\r\n")
        try:
            ok, info = w.probe_banner("127.0.0.1", srv.port, timeout=2)
            self.assertTrue(ok)
            self.assertIn("OpenSSH", info)
        finally:
            srv.close()

    def test_probe_no_banner(self):
        srv = _BannerServer(b"")
        try:
            ok, _ = w.probe_banner("127.0.0.1", srv.port, timeout=2)
            self.assertFalse(ok)
        finally:
            srv.close()

    def test_parse_listener_pid(self):
        ss = (
            "LISTEN 0 128 0.0.0.0:22 0.0.0.0:* "
            'users:(("sshd",pid=1047,fd=3))\n'
            "LISTEN 0 128 127.0.0.1:18022 0.0.0.0:* "
            'users:(("sshd",pid=3578752,fd=10))\n'
        )
        self.assertEqual(w.parse_listener_pid(ss, 18022), 3578752)
        self.assertEqual(w.parse_listener_pid(ss, 22), 1047)
        self.assertIsNone(w.parse_listener_pid(ss, 18023))

    def test_count_bind_failures_window(self):
        now = datetime.datetime(2027, 1, 1, 0, 40, 0)
        lines = [
            "Jan  1 00:39:30 v2ray sshd[111]: error: bind [127.0.0.1]:18022: Address already in use",
            "Jan  1 00:38:00 v2ray sshd[112]: error: bind [127.0.0.1]:18022: Address already in use",
            "Jan  1 00:30:00 v2ray sshd[113]: error: bind [127.0.0.1]:18022: Address already in use",
            "Jan  1 00:39:40 v2ray sshd[114]: error: bind [127.0.0.1]:9999: Address already in use",
            "Jan  1 00:39:50 v2ray sshd[115]: Accepted publickey for ubuntu",
        ]
        self.assertEqual(
            w.count_recent_bind_failures(lines, 18022, now.timestamp(), 180), 2
        )

    def test_count_bind_failures_year_rollover(self):
        now = datetime.datetime(2027, 1, 1, 0, 1, 0)
        lines = [
            "Dec 31 23:59:30 v2ray sshd[111]: error: bind [127.0.0.1]:18022: Address already in use",
        ]
        self.assertEqual(
            w.count_recent_bind_failures(lines, 18022, now.timestamp(), 180), 1
        )

    def test_decide_matrix(self):
        self.assertEqual(w.decide(True, 123, 5), "healthy")
        self.assertEqual(w.decide(False, None, 5), "no-listener")
        # banner 失败但无 bind 证据：不杀（防误杀健康隧道/手机 sshd 单独故障）
        self.assertEqual(w.decide(False, 123, 0), "wait-no-bind-evidence")
        self.assertEqual(w.decide(False, 123, 1), "wait-no-bind-evidence")
        self.assertEqual(w.decide(False, 123, 2), "reprobe-then-kill")


if __name__ == "__main__":
    unittest.main()
