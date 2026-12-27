#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""phone_tunnel_watch.py 与 notify_phone_tunnel.py 的单元测试。"""

import json
import os
import socket
import tempfile
import threading
import unittest

import notify_phone_tunnel as notifier
import phone_tunnel_watch as watcher


class _FakeBannerServer:
    """本地临时 TCP 服务，返回指定 banner。"""

    def __init__(self, payload):
        self.payload = payload
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        try:
            conn, _ = self.sock.accept()
            try:
                if self.payload:
                    conn.sendall(self.payload)
            finally:
                conn.close()
        except OSError:
            pass

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def _get_unused_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class PhoneTunnelWatchTest(unittest.TestCase):
    def test_probe_success_ssh_banner(self):
        with _FakeBannerServer(b"SSH-2.0-OpenSSH_9.6\r\n") as srv:
            ok, info = watcher.probe("127.0.0.1", srv.port, timeout=2.0)
        self.assertTrue(ok)
        self.assertTrue(info.startswith("SSH-2.0-OpenSSH_9.6"))

    def test_probe_failure_closed_port(self):
        port = _get_unused_port()
        ok, info = watcher.probe("127.0.0.1", port, timeout=1.0)
        self.assertFalse(ok)
        self.assertTrue(bool(info))

    def test_probe_failure_abnormal_banner(self):
        with _FakeBannerServer(b"HTTP/1.1 200 OK\r\n\r\n") as srv:
            ok, info = watcher.probe("127.0.0.1", srv.port, timeout=2.0)
        self.assertFalse(ok)
        self.assertIn("banner 异常", info)

    def test_debounce_first_failure_silent(self):
        events, state = watcher.evaluate(
            dict(watcher.INITIAL_STATE), False, "refused", 1000.0, False
        )
        self.assertEqual(events, [])
        self.assertEqual(state["status"], "unknown")
        self.assertEqual(state["consecutive_failures"], 1)
        self.assertEqual(state["down_since"], 1000.0)

    def test_second_failure_emits_down(self):
        _, s1 = watcher.evaluate(
            dict(watcher.INITIAL_STATE), False, "err1", 1000.0, False
        )
        events, s2 = watcher.evaluate(s1, False, "err2", 1300.0, False)
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["type"], "phone.tunnel.down")
        self.assertEqual(ev["subject"], "phone-tunnel-down")
        self.assertEqual(ev["link"], "")
        self.assertIn("Shizuku", ev["detail"])
        self.assertIn("Termux", ev["detail"])
        self.assertIn("2", ev["detail"])
        self.assertEqual(s2["status"], "down")
        self.assertEqual(s2["consecutive_failures"], 2)
        self.assertEqual(s2["down_since"], 1000.0)

    def test_continuous_down_does_not_repeat_alert(self):
        _, s1 = watcher.evaluate(
            dict(watcher.INITIAL_STATE), False, "err1", 1000.0, False
        )
        _, s2 = watcher.evaluate(s1, False, "err2", 1300.0, False)
        events, s3 = watcher.evaluate(s2, False, "err3", 1600.0, False)
        self.assertEqual(events, [])
        self.assertEqual(s3["status"], "down")
        self.assertEqual(s3["consecutive_failures"], 3)
        self.assertEqual(s3["down_since"], 1000.0)

    def test_recovery_emits_up_with_duration(self):
        _, s1 = watcher.evaluate(
            dict(watcher.INITIAL_STATE), False, "err1", 1000.0, False
        )
        _, s2 = watcher.evaluate(s1, False, "err2", 1300.0, False)
        events, s3 = watcher.evaluate(s2, True, None, 1720.0, False)
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["type"], "phone.tunnel.up")
        self.assertEqual(ev["subject"], "phone-tunnel-up")
        self.assertIn("约 12 分钟", ev["summary"])
        self.assertIn("约 12 分钟", ev["detail"])
        self.assertEqual(s3["status"], "up")
        self.assertEqual(s3["consecutive_failures"], 0)
        self.assertIsNone(s3["down_since"])

    def test_normal_up_success_is_silent(self):
        up_state = {
            "status": "up",
            "consecutive_failures": 0,
            "down_since": None,
            "last_check": 1000.0,
            "last_error": None,
        }
        events, new_state = watcher.evaluate(up_state, True, None, 1300.0, False)
        self.assertEqual(events, [])
        self.assertEqual(new_state["status"], "up")

    def test_corrupt_state_file_tolerance_and_atomic_save(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "state.json")
            with open(state_path, "w", encoding="utf-8") as f:
                f.write("{not valid json")
            loaded = watcher.load_state(state_path)
            self.assertEqual(loaded, watcher.INITIAL_STATE)

            new_state = {
                "status": "up",
                "consecutive_failures": 0,
                "down_since": None,
                "last_check": 1234.0,
                "last_error": None,
            }
            watcher.save_state_atomic(state_path, new_state)
            self.assertEqual(watcher.load_state(state_path), new_state)

    def test_simulated_marker_in_events(self):
        _, s1 = watcher.evaluate(
            dict(watcher.INITIAL_STATE), False, "err1", 1000.0, True
        )
        down_events, s2 = watcher.evaluate(s1, False, "err2", 1300.0, True)
        self.assertIn("模拟测试", down_events[0]["summary"])
        self.assertIn("模拟测试", down_events[0]["detail"])

        up_events, _ = watcher.evaluate(s2, True, None, 1600.0, True)
        self.assertIn("模拟测试", up_events[0]["summary"])
        self.assertIn("模拟测试", up_events[0]["detail"])

    def test_notify_cards_down_up_simulated_and_fallback(self):
        _, s1 = watcher.evaluate(
            dict(watcher.INITIAL_STATE), False, "err1", 1000.0, False
        )
        down_events, s2 = watcher.evaluate(s1, False, "err2", 1300.0, False)
        up_events, _ = watcher.evaluate(s2, True, None, 5200.0, False)

        down_cards = notifier.build_notice_cards(down_events)
        self.assertEqual(down_cards[0]["title"], "一加11隧道掉线")
        self.assertIn("未派 Muse 排查", down_cards[0]["text"])
        self.assertIn("重启 Termux", down_cards[0]["text"])

        up_cards = notifier.build_notice_cards(up_events)
        self.assertEqual(up_cards[0]["title"], "一加11隧道已恢复")
        self.assertIn("未派 Muse 排查", up_cards[0]["text"])
        self.assertIn("1 小时 10 分钟", up_cards[0]["text"])

        sim_events, _ = watcher.evaluate(
            {
                "status": "unknown",
                "consecutive_failures": 1,
                "down_since": 1000.0,
                "last_check": 1000.0,
                "last_error": "e",
            },
            False,
            "e2",
            1300.0,
            True,
        )
        sim_cards = notifier.build_notice_cards(sim_events)
        self.assertEqual(sim_cards[0]["title"], "一加11隧道掉线（模拟测试）")

        fallback_cards = notifier.build_notice_cards(None)
        self.assertEqual(len(fallback_cards), 1)
        self.assertIn("未能读取", fallback_cards[0]["text"])

        with tempfile.TemporaryDirectory() as tmpdir:
            bad_ctx = os.path.join(tmpdir, "bad.json")
            with open(bad_ctx, "w", encoding="utf-8") as f:
                f.write("broken")
            self.assertIsNone(notifier.load_events(bad_ctx))

            good_ctx = os.path.join(tmpdir, "good.json")
            long_event = dict(down_events[0])
            long_event["detail"] = "长" * 2000
            with open(good_ctx, "w", encoding="utf-8") as f:
                json.dump({"events": [long_event]}, f, ensure_ascii=False)
            loaded = notifier.load_events(good_ctx)
            truncated_cards = notifier.build_notice_cards(loaded)
            self.assertLessEqual(len(truncated_cards[0]["text"]), notifier.MAX_TEXT_LEN)


if __name__ == "__main__":
    unittest.main()
