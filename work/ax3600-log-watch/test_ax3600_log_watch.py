import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

import ax3600_log_watch as watcher
import notify_banip


def _extract_autoloop_payload(output: str):
    match = re.search(r"```agent-autoloop\s*\n(.*?)\n```", output, re.DOTALL)
    if not match:
        return None
    return json.loads(match.group(1))


class Ax3600LogWatchTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.log_path = self.root / "ax3600.log"
        self.state_path = self.root / "state.json"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run(self, now_ts: float, extra_args=None):
        argv = [
            "--log",
            str(self.log_path),
            "--state",
            str(self.state_path),
            "--now",
            str(now_ts),
        ]
        if extra_args:
            argv.extend(extra_args)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = watcher.main(argv)
        return code, buf.getvalue()

    def _write_log(self, content: str, mtime: float, mode: str = "w"):
        with self.log_path.open(mode, encoding="utf-8") as fh:
            fh.write(content)
        os.utime(self.log_path, (mtime, mtime))

    def test_first_run_does_not_backfill_history(self):
        now_ts = 1_760_000_000
        self._write_log(
            "Accepted password for root from 192.168.31.5 port 12345 ssh2\n"
            "Failed password for admin from 1.2.3.4 port 22 ssh2\n"
            "Failed password for admin from 1.2.3.4 port 22 ssh2\n"
            "Failed password for admin from 1.2.3.4 port 22 ssh2\n",
            mtime=now_ts,
        )
        code, out = self._run(now_ts)
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("做完了："))
        self.assertIsNone(_extract_autoloop_payload(out))
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["offset"], self.log_path.stat().st_size)

    def test_stale_missing_and_outdated(self):
        now_ts = 1_760_000_000
        code, out = self._run(now_ts)
        self.assertEqual(code, 0)
        payload = _extract_autoloop_payload(out)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["events"][0]["subject"], "stale")
        self.assertEqual(payload["events"][0]["type"], "ax3600.log.alert")
        self.assertEqual(payload["events"][0]["link"], "")
        self.assertIn("已派 Muse 排查（投递箱，任一 Muse 领取）", payload["notice"][0]["text"])

        now_ts2 = now_ts + 4000
        self._write_log("ok\n", mtime=now_ts2 - 901)
        code2, out2 = self._run(now_ts2)
        self.assertEqual(code2, 0)
        payload2 = _extract_autoloop_payload(out2)
        self.assertIsNotNone(payload2)
        self.assertEqual(payload2["events"][0]["subject"], "stale")

    def test_password_login_alert_redacts_sensitive_fields(self):
        now_ts = 1_760_000_000
        self._write_log("boot ok\n", mtime=now_ts)
        self._run(now_ts)

        now_ts2 = now_ts + 60
        raw_line = "Accepted password for root from 203.0.113.10 aa:bb:cc:dd:ee:ff ssh2\n"
        self._write_log(raw_line, mtime=now_ts2, mode="a")
        code, out = self._run(now_ts2)
        self.assertEqual(code, 0)
        payload = _extract_autoloop_payload(out)
        self.assertIsNotNone(payload)
        self.assertEqual([e["subject"] for e in payload["events"]], ["password-login"])
        notice_text = payload["notice"][0]["text"]
        self.assertNotIn("203.0.113.10", notice_text)
        self.assertNotIn("aa:bb:cc:dd:ee:ff", notice_text)
        self.assertNotIn(raw_line.strip(), notice_text)
        self.assertIn("已派 Muse 排查（投递箱，任一 Muse 领取）", notice_text)

    def test_auth_failure_is_silent(self):
        # 2026-12-28 用户明确：auth-failure 不发卡不派单，banIP 自动封禁。
        now_ts = 1_760_000_000
        self._write_log("start\n", mtime=now_ts)
        self._run(now_ts)

        now_ts2 = now_ts + 60
        self._write_log(
            "Failed password for a\n"
            "Invalid user b\n"
            "authentication failure\n"
            "Failed password for c\n"
            "Invalid user d\n"
            "authentication failure\n"
            "Failed password for e\n"
            "Invalid user f\n"
            "authentication failure\n"
            "Failed password for g\n",
            mtime=now_ts2,
            mode="a",
        )
        code, out = self._run(now_ts2)
        self.assertEqual(code, 0)
        self.assertIsNone(_extract_autoloop_payload(out))
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["offset"], self.log_path.stat().st_size)

    def test_auth_failure_and_password_login_same_round(self):
        now_ts = 1_760_000_000
        self._write_log("start\n", mtime=now_ts)
        self._run(now_ts)

        now_ts2 = now_ts + 60
        self._write_log(
            "Failed password for a\n"
            "Invalid user b\n"
            "authentication failure\n"
            "Accepted password for root\n",
            mtime=now_ts2,
            mode="a",
        )
        code, out = self._run(now_ts2)
        self.assertEqual(code, 0)
        payload = _extract_autoloop_payload(out)
        self.assertIsNotNone(payload)
        self.assertEqual([e["subject"] for e in payload["events"]], ["password-login"])
        self.assertNotIn("认证失败", payload["notice"][0]["title"])
        self.assertNotIn("auth-failure", payload["notice"][0]["text"])

    def test_pubkey_failure_is_silent(self):
        # 2026-12-28 用户选定：公钥认证失败卡也停掉，banIP 封禁通知保留。
        now_ts = 1_760_000_000
        self._write_log("start\n", mtime=now_ts)
        self._run(now_ts)

        now_ts2 = now_ts + 60
        lines = "".join(
            f"Failed publickey for user{i} from 203.0.113.7 port 22 ssh2\n"
            for i in range(15)
        )
        self._write_log(lines, mtime=now_ts2, mode="a")
        code, out = self._run(now_ts2)
        self.assertEqual(code, 0)
        self.assertIsNone(_extract_autoloop_payload(out))
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["offset"], self.log_path.stat().st_size)

    def test_banip_and_pubkey_failure_same_round(self):
        now_ts = 1_760_000_000
        self._write_log("boot ok\n", mtime=now_ts)
        self._run(now_ts)

        t1 = now_ts + 60
        lines = "".join(
            f"Failed publickey for user{i} from 35.212.152.115 port 22 ssh2\n"
            for i in range(10)
        ) + (
            "Dec 28 11:01:20 ax3600 ax3600: banIP-2.0.1-r2[29146]: "
            "add IP '35.212.152.115' (cnt: 5, expiry: 6h) to blocklist.v4 Set\n"
        )
        self._write_log(lines, mtime=t1, mode="a")
        code, out = self._run(t1)
        self.assertEqual(code, 0)
        payload = _extract_autoloop_payload(out)
        self.assertIsNotNone(payload)
        self.assertEqual([e["type"] for e in payload["events"]], ["ax3600.banip.ban"])
        self.assertNotIn("notice", payload)

    def test_pubkey_failure_and_password_login_same_round(self):
        now_ts = 1_760_000_000
        self._write_log("start\n", mtime=now_ts)
        self._run(now_ts)

        now_ts2 = now_ts + 60
        lines = "".join(
            f"Failed publickey for user{i} from 203.0.113.7 port 22 ssh2\n"
            for i in range(10)
        ) + "Accepted password for root\n"
        self._write_log(lines, mtime=now_ts2, mode="a")
        code, out = self._run(now_ts2)
        self.assertEqual(code, 0)
        payload = _extract_autoloop_payload(out)
        self.assertIsNotNone(payload)
        self.assertEqual([e["subject"] for e in payload["events"]], ["password-login"])
        self.assertNotIn("公钥", payload["notice"][0]["title"])
        self.assertNotIn("pubkey-failure", payload["notice"][0]["text"])

    def test_cooldown_suppresses_repeat_but_advances_offset(self):
        now_ts = 1_760_000_000
        self._write_log("init\n", mtime=now_ts)
        self._run(now_ts)

        t1 = now_ts + 60
        self._write_log("Accepted password for root\n", mtime=t1, mode="a")
        _, out1 = self._run(t1)
        self.assertIsNotNone(_extract_autoloop_payload(out1))

        t2 = t1 + 300
        self._write_log("Accepted keyboard-interactive for root\n", mtime=t2, mode="a")
        _, out2 = self._run(t2)
        self.assertIsNone(_extract_autoloop_payload(out2))
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["offset"], self.log_path.stat().st_size)

        t3 = t1 + 3600
        self._write_log("Accepted password for root\n", mtime=t3, mode="a")
        _, out3 = self._run(t3)
        payload3 = _extract_autoloop_payload(out3)
        self.assertIsNotNone(payload3)
        self.assertEqual([e["subject"] for e in payload3["events"]], ["password-login"])

    def test_incremental_offset_and_truncation_reset(self):
        now_ts = 1_760_000_000
        self._write_log("line1\n", mtime=now_ts)
        self._run(now_ts)
        first_size = self.log_path.stat().st_size

        t1 = now_ts + 30
        self._write_log("line2\n", mtime=t1, mode="a")
        self._run(t1)
        state1 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertGreater(state1["offset"], first_size)
        self.assertEqual(state1["offset"], self.log_path.stat().st_size)

        t2 = now_ts + 60
        self._write_log(
            "Accepted password for root\n",
            mtime=t2,
            mode="w",
        )
        _, out2 = self._run(t2)
        self.assertIsNone(_extract_autoloop_payload(out2))
        state2 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state2["offset"], self.log_path.stat().st_size)

    def test_test_alert_does_not_read_log_or_write_state(self):
        now_ts = 1_760_000_000
        code, out = self._run(now_ts, extra_args=["--test-alert"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("做完了："))
        self.assertFalse(self.state_path.exists())
        payload = _extract_autoloop_payload(out)
        self.assertIsNotNone(payload)
        self.assertIn("测试", payload["notice"][0]["title"])
        self.assertIn("测试", payload["notice"][0]["text"])
        self.assertIn("已派 Muse 排查（投递箱，任一 Muse 领取）", payload["notice"][0]["text"])

    def test_fw_drop_daily_scan_saturation_does_not_alert(self):
        now_ts = 1_760_000_000
        self._write_log("boot ok\n", mtime=now_ts)
        self._run(now_ts)

        t1 = now_ts + 60
        lines = "".join(f"kernel: drop wan in packet {i}\n" for i in range(52))
        self._write_log(lines, mtime=t1, mode="a")
        code, out = self._run(t1)
        self.assertEqual(code, 0)
        self.assertIsNone(_extract_autoloop_payload(out))

    def test_fw_drop_at_new_threshold_alerts(self):
        now_ts = 1_760_000_000
        self._write_log("boot ok\n", mtime=now_ts)
        self._run(now_ts)

        t1 = now_ts + 60
        lines = "".join(f"kernel: drop wan in packet {i}\n" for i in range(100))
        self._write_log(lines, mtime=t1, mode="a")
        code, out = self._run(t1)
        self.assertEqual(code, 0)
        payload = _extract_autoloop_payload(out)
        self.assertIsNotNone(payload)
        self.assertEqual([e["subject"] for e in payload["events"]], ["fw-drop-surge"])

    def test_banip_single_ban_emits_event_without_notice(self):
        now_ts = 1_760_000_000
        self._write_log("boot ok\n", mtime=now_ts)
        self._run(now_ts)

        t1 = now_ts + 60
        line = (
            "Dec 27 12:31:35 ax3600 ax3600: banIP-2.0.1-r2[29146]: "
            "add IP '35.212.152.115' (cnt: 5, expiry: 6h) to blocklist.v4 Set\n"
        )
        self._write_log(line, mtime=t1, mode="a")
        code, out = self._run(t1)
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("做完了："))
        payload = _extract_autoloop_payload(out)
        self.assertIsNotNone(payload)
        self.assertNotIn("notice", payload)
        self.assertEqual(len(payload["events"]), 1)
        ev = payload["events"][0]
        self.assertEqual(ev["type"], "ax3600.banip.ban")
        self.assertEqual(ev["subject"], "banip-ban")
        self.assertEqual(ev["link"], "")
        self.assertRegex(ev["id"], r"^ax3600-banip-ban-\d{12}-[0-9a-f]{8}$")
        self.assertIn("6h", ev["summary"])
        self.assertIn("35.212.152.115", ev["detail"])
        self.assertIn("6h", ev["detail"])

    def test_banip_multiple_dedup_ipv4_ipv6_and_range(self):
        now_ts = 1_760_000_000
        self._write_log("boot ok\n", mtime=now_ts)
        self._run(now_ts)

        t1 = now_ts + 60
        lines = (
            "Dec 27 12:31:35 ax3600 ax3600: banIP-2.0.1-r2[29146]: "
            "add IP '35.212.152.115' (cnt: 5, expiry: 6h) to blocklist.v4 Set\n"
            "Dec 27 12:31:36 ax3600 ax3600: banIP-2.0.1-r2[29146]: "
            "add IP '240e:378:xxxx::1' (cnt: 5, expiry: 6h) to blocklist.v6 Set\n"
            "Dec 27 12:31:37 ax3600 ax3600: banIP-2.0.1-r2[29146]: "
            "add IP range '203.0.113.0-203.0.113.255' (source: example, expiry: 6h) to blocklist.v4 set\n"
            "Dec 27 12:31:38 ax3600 ax3600: banIP-2.0.1-r2[29146]: "
            "add IP '35.212.152.115' (cnt: 6, expiry: 6h) to blocklist.v4 Set\n"
        )
        self._write_log(lines, mtime=t1, mode="a")
        code, out = self._run(t1)
        self.assertEqual(code, 0)
        payload = _extract_autoloop_payload(out)
        self.assertIsNotNone(payload)
        self.assertNotIn("notice", payload)
        self.assertEqual(len(payload["events"]), 1)
        ev = payload["events"][0]
        self.assertIn("3 个 IP", ev["summary"])
        detail_lines = ev["detail"].splitlines()
        self.assertEqual(len(detail_lines), 3)
        self.assertTrue(detail_lines[0].startswith("35.212.152.115"))
        self.assertTrue(detail_lines[1].startswith("240e:378:xxxx::1"))
        self.assertTrue(detail_lines[2].startswith("203.0.113.0-203.0.113.255"))

    def test_banip_non_ban_lines_ignored(self):
        now_ts = 1_760_000_000
        self._write_log("boot ok\n", mtime=now_ts)
        self._run(now_ts)

        t1 = now_ts + 60
        lines = (
            "Dec 27 12:30:01 ax3600 banIP-2.0.1-r2[100]: add IPv4 interface 'wan' to config\n"
            "Dec 27 12:30:01 ax3600 banIP-2.0.1-r2[100]: add IPv6 interface 'wan_6' to config\n"
            "Dec 27 12:30:02 ax3600 banIP-2.0.1-r2[100]: add uplink '59.60.25.64' to local allowlist\n"
            "Dec 27 12:30:02 ax3600 banIP-2.0.1-r2[100]: initialize banIP nftables namespace\n"
            "Dec 27 12:30:03 ax3600 banIP-2.0.1-r2[100]: start banIP log service\n"
        )
        self._write_log(lines, mtime=t1, mode="a")
        code, out = self._run(t1)
        self.assertEqual(code, 0)
        self.assertIsNone(_extract_autoloop_payload(out))

    def test_banip_and_auth_failure_same_round(self):
        now_ts = 1_760_000_000
        self._write_log("boot ok\n", mtime=now_ts)
        self._run(now_ts)

        t1 = now_ts + 60
        lines = (
            "Failed password for a\n"
            "Invalid user b\n"
            "authentication failure\n"
            "Dec 27 12:31:35 ax3600 ax3600: banIP-2.0.1-r2[29146]: "
            "add IP '35.212.152.115' (cnt: 5, expiry: 6h) to blocklist.v4 Set\n"
        )
        self._write_log(lines, mtime=t1, mode="a")
        code, out = self._run(t1)
        self.assertEqual(code, 0)
        payload = _extract_autoloop_payload(out)
        self.assertIsNotNone(payload)
        types = [e["type"] for e in payload["events"]]
        self.assertEqual(types, ["ax3600.banip.ban"])
        self.assertNotIn("notice", payload)

    def test_banip_second_round_no_new_lines_no_repeat(self):
        now_ts = 1_760_000_000
        self._write_log("boot ok\n", mtime=now_ts)
        self._run(now_ts)

        t1 = now_ts + 60
        line = (
            "Dec 27 12:31:35 ax3600 ax3600: banIP-2.0.1-r2[29146]: "
            "add IP '35.212.152.115' (cnt: 5, expiry: 6h) to blocklist.v4 Set\n"
        )
        self._write_log(line, mtime=t1, mode="a")
        _, out1 = self._run(t1)
        self.assertIsNotNone(_extract_autoloop_payload(out1))

        t2 = t1 + 60
        _, out2 = self._run(t2)
        self.assertIsNone(_extract_autoloop_payload(out2))

    def test_banip_no_cooldown_for_new_ip_within_hour(self):
        now_ts = 1_760_000_000
        self._write_log("boot ok\n", mtime=now_ts)
        self._run(now_ts)

        t1 = now_ts + 60
        self._write_log(
            "Dec 27 12:31:35 ax3600 ax3600: banIP-2.0.1-r2[29146]: "
            "add IP '35.212.152.115' (cnt: 5, expiry: 6h) to blocklist.v4 Set\n",
            mtime=t1,
            mode="a",
        )
        _, out1 = self._run(t1)
        p1 = _extract_autoloop_payload(out1)
        self.assertIsNotNone(p1)

        t2 = t1 + 300
        self._write_log(
            "Dec 27 12:36:35 ax3600 ax3600: banIP-2.0.1-r2[29146]: "
            "add IP '198.51.100.7' (cnt: 5, expiry: 6h) to blocklist.v4 Set\n",
            mtime=t2,
            mode="a",
        )
        _, out2 = self._run(t2)
        p2 = _extract_autoloop_payload(out2)
        self.assertIsNotNone(p2)
        self.assertNotEqual(p1["events"][0]["id"], p2["events"][0]["id"])
        self.assertIn("198.51.100.7", p2["events"][0]["detail"])

    def test_notify_banip_build_notice_normal_and_fallback(self):
        events = [
            {
                "id": "ax3600-banip-ban-202612271231-deadbeef",
                "type": "ax3600.banip.ban",
                "subject": "banip-ban",
                "summary": "banIP 自动封禁 1 个 IP（6h）",
                "detail": "35.212.152.115 (expiry: 6h, cnt: 5)",
                "link": "",
            }
        ]
        card = notify_banip.build_notice(events)
        self.assertEqual(card["notice"][0]["title"], "AX3600 banIP 自动封禁")
        text = card["notice"][0]["text"]
        self.assertIn("35.212.152.115", text)
        self.assertIn("这是自动处置通知，未派 Muse 排查", text)
        self.assertLessEqual(len(text), 1500)

        fallback = notify_banip.build_notice([])
        self.assertEqual(fallback["notice"][0]["title"], "AX3600 banIP 自动封禁")
        self.assertIn("未能读取到封禁详情", fallback["notice"][0]["text"])
        self.assertIn("这是自动处置通知，未派 Muse 排查", fallback["notice"][0]["text"])


if __name__ == "__main__":
    unittest.main()
