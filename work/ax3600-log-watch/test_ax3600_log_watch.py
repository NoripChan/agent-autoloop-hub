import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

import ax3600_log_watch as watcher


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

    def test_auth_failure_threshold(self):
        now_ts = 1_760_000_000
        self._write_log("start\n", mtime=now_ts)
        self._run(now_ts)

        now_ts2 = now_ts + 60
        self._write_log(
            "Failed password for a\nInvalid user b\n",
            mtime=now_ts2,
            mode="a",
        )
        code1, out1 = self._run(now_ts2)
        self.assertEqual(code1, 0)
        self.assertIsNone(_extract_autoloop_payload(out1))

        now_ts3 = now_ts + 120
        self._write_log(
            "Failed password for a\nInvalid user b\nauthentication failure\n",
            mtime=now_ts3,
            mode="a",
        )
        code2, out2 = self._run(now_ts3)
        self.assertEqual(code2, 0)
        payload = _extract_autoloop_payload(out2)
        self.assertIsNotNone(payload)
        self.assertEqual([e["subject"] for e in payload["events"]], ["auth-failure"])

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


if __name__ == "__main__":
    unittest.main()
