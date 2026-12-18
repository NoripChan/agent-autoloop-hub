#!/usr/bin/env python3
"""Tests for run_backup_report / backup_freshness_check / patrol mapping."""
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fresh = load("backup_freshness_check", HERE / "backup_freshness_check.py")
inbox = load("muse_inbox", HERE.parent / "muse-inbox" / "muse_inbox.py")
WRAPPER = str(HERE / "run_backup_report.py")


def run_wrapper(cmd, log):
    return subprocess.run(
        [sys.executable, WRAPPER, "--name", "测试机", "--subject", "test-host",
         "--log", log, "--"] + cmd,
        capture_output=True, text=True)


class WrapperTest(unittest.TestCase):
    def test_success(self):
        with tempfile.TemporaryDirectory() as d:
            log = str(Path(d) / "b.log")
            r = run_wrapper(
                [sys.executable, "-c",
                 "print('Success: Integrity verified! Remote MD5 matches: abc');"
                 "print('=== Backup completed: test [inc] -> x/test_inc_1.tar.gz.enc (66M) ===')"],
                log)
            self.assertEqual(r.returncode, 0)
            self.assertTrue(r.stdout.startswith("做完了：测试机备份成功"), r.stdout)
            self.assertIn("66M", r.stdout)
            self.assertIn("Backup completed", Path(log).read_text())

    def test_failure_exit_code_and_event(self):
        with tempfile.TemporaryDirectory() as d:
            log = str(Path(d) / "b.log")
            r = run_wrapper(
                [sys.executable, "-c",
                 "import sys; print('Fatal: upload failed'); sys.exit(3)"], log)
            self.assertEqual(r.returncode, 3)
            self.assertTrue(r.stdout.startswith("没跑成：测试机备份失败 退出码=3"),
                            r.stdout)
            receipt = json.loads(
                r.stdout.split("```agent-autoloop\n")[1].split("\n```")[0])
            ev = receipt["events"][0]
            self.assertEqual(ev["type"], "backup.failed")
            self.assertEqual(ev["subject"], "test-host")
            self.assertIn("Fatal", ev["detail"])

    def test_said_failed_but_exit_zero(self):
        # Mac backup_pull.py prints 没跑成 yet exits 0.
        with tempfile.TemporaryDirectory() as d:
            r = run_wrapper(
                [sys.executable, "-c", "print('没跑成：工作台备份镜像失败：x')"],
                str(Path(d) / "b.log"))
            self.assertEqual(r.returncode, 1)
            self.assertIn("backup.failed", r.stdout)


class FreshnessTest(unittest.TestCase):
    def entries(self, now, **ages_h):
        out = {}
        for _label, subject, _d, _g, _m in fresh.CHECKS:
            age = ages_h.get(subject, 1)
            out[subject] = (None, "") if age is None else (
                int(now - age * 3600), f"{subject}.tar.gz.enc")
        return out

    def test_all_fresh(self):
        now = int(time.time())
        ok, overdue = fresh.evaluate(self.entries(now), now)
        self.assertEqual(len(ok), len(fresh.CHECKS))
        self.assertEqual(overdue, [])

    def test_overdue_and_missing(self):
        now = int(time.time())
        ok, overdue = fresh.evaluate(
            self.entries(now, **{"muse-cloud-incr": 40,
                                 "google-vps": 10 * 24,
                                 "ax3600-config": None}), now)
        subjects = {s for s, _l, _ln in overdue}
        self.assertEqual(subjects,
                         {"muse-cloud-incr", "google-vps", "ax3600-config"})
        self.assertEqual(len(ok), len(fresh.CHECKS) - 3)


class PatrolTest(unittest.TestCase):
    def test_backup_failed_maps_to_any_task(self):
        task = inbox.patrol_task({
            "type": "backup.failed", "source": "backup-watch",
            "subject": "google-vps", "summary": "google-vps备份失败（退出码 1）",
            "detail": "Fatal: upload failed", "id": "backup-failed-google-vps-1"})
        self.assertIsNotNone(task)
        task_id, title, detail, _src = task
        self.assertIn("备份异常排查", title)
        self.assertIn("needs-decision", detail)
        self.assertIn("不要把这件巡检活转派给其他 AI", detail)

    def test_backup_overdue_maps(self):
        task = inbox.patrol_task({
            "type": "backup.overdue", "source": "backup-watch",
            "subject": "muse-cloud-incr", "summary": "云电脑日增量逾期未备份",
            "detail": "最新文件 40 小时前", "id": "backup-overdue-x-20261218"})
        self.assertIsNotNone(task)
        self.assertIn("逾期", task[1])

    def test_colleague_source_backup_failed_maps(self):
        for source in ("muse-colleague", "muse-noripchan4"):
            task = inbox.patrol_task({
                "type": "backup.failed", "source": source,
                "subject": source, "summary": "备份失败",
                "detail": "rsync failed", "id": f"backup-failed-{source}-1"})
            self.assertIsNotNone(task, source)

    def test_wrong_source_ignored(self):
        self.assertIsNone(inbox.patrol_task({
            "type": "backup.failed", "source": "someone-else",
            "subject": "x", "summary": "y", "detail": "z", "id": "1"}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
