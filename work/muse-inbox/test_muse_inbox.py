#!/usr/bin/env python3
"""Regression tests for Muse inbox decision cards.

Failure covered: a task completed as needs-decision used to produce only a
closed notice card, so Telegram and the panel had no decision buttons and a
user answer had no route back to the worker.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("muse_inbox.py")


class MuseInboxDecisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "tasks.json"
        self.context = Path(self.tmp.name) / "context.json"
        self.env = {
            **os.environ,
            "MUSE_INBOX_FILE": str(self.store),
            "MUSE_INBOX_NO_NOTIFY": "1",
            "AGENT_AUTOLOOP_CONTEXT": str(self.context),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, check=True):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=self.env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if check and result.returncode != 0:
            self.fail(f"CLI failed {result.returncode}: {result.stdout} {result.stderr}")
        return result

    def json_cli(self, *args):
        return json.loads(self.run_cli(*args).stdout)

    def seed_claimed(self):
        self.json_cli(
            "enqueue", "--id", "mt-test", "--assignee", "muse-noripchan4",
            "--title", "导入 AGENTS", "--detail", "原始任务",
            "--created-by", "muse-outlook",
        )
        claimed = self.json_cli("claim-next", "--assignee", "muse-noripchan4")
        self.assertTrue(claimed["claimed"])

    def test_complete_stores_specific_decision_options(self):
        self.seed_claimed()
        done = self.json_cli(
            "complete", "--id", "mt-test", "--assignee", "muse-noripchan4",
            "--status", "needs-decision", "--outcome", "被安全检查拦下",
            "--option", "先不导入", "--option", "只保存为参考文件",
            "--recommend", "0",
        )
        self.assertEqual(done["task"]["decision_options"],
                         ["先不导入", "只保存为参考文件"])
        self.assertEqual(done["task"]["decision_recommend"], 0)

    def test_complete_rejects_a_single_decision_option(self):
        self.seed_claimed()
        result = self.run_cli(
            "complete", "--id", "mt-test", "--assignee", "muse-noripchan4",
            "--status", "needs-decision", "--outcome", "需要决定",
            "--option", "只有一个", check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("2 到 5", result.stdout + result.stderr)

    def test_decision_event_emits_a_real_ask_receipt(self):
        payload = {
            "id": "mt-test", "title": "导入 AGENTS", "status": "needs-decision",
            "assignee": "muse-noripchan4", "claimed_by": "muse-noripchan4",
            "outcome": "追加全文被安全检查拦下，未导入",
            "decision_options": ["先不导入", "只保存为参考文件"],
            "decision_recommend": 0, "updated_at": 123,
        }
        self.context.write_text(json.dumps({
            "events": [{
                "type": "muse.task.decision-needed",
                "summary": "导入 AGENTS",
                "detail": json.dumps(payload, ensure_ascii=False),
            }],
            "answers": [],
        }, ensure_ascii=False))
        out = self.run_cli("notify-from-context").stdout
        self.assertIn("待你处理", out.splitlines()[0])
        receipt = json.loads(out.split("```agent-autoloop\n", 1)[1].split("\n```", 1)[0])
        self.assertEqual(len(receipt["ask"]), 1)
        ask = receipt["ask"][0]
        self.assertEqual(ask["options"], ["先不导入", "只保存为参考文件"])
        self.assertEqual(ask["recommend"], 0)
        self.assertEqual(ask["key"], "muse-decision-mt-test-123")
        about = json.loads(ask["about"])
        self.assertEqual(about["task_id"], "mt-test")
        self.assertEqual(about["claimed_by"], "muse-noripchan4")

    def test_answer_routes_back_once_and_marks_original_decided(self):
        self.seed_claimed()
        self.json_cli(
            "complete", "--id", "mt-test", "--assignee", "muse-noripchan4",
            "--status", "needs-decision", "--outcome", "未导入",
            "--option", "先不导入", "--option", "只保存为参考文件",
        )
        about = json.dumps({
            "task_id": "mt-test", "title": "导入 AGENTS",
            "assignee": "muse-noripchan4", "claimed_by": "muse-noripchan4",
            "outcome": "未导入",
        }, ensure_ascii=False)
        self.context.write_text(json.dumps({
            "events": [],
            "answers": [{
                "card": 275, "title": "需你决断：导入 AGENTS",
                "options": ["先不导入", "只保存为参考文件"],
                "choice": 1, "text": None, "about": about,
                "by": "owner", "at": "2026-12-14T13:30:00Z",
            }],
        }, ensure_ascii=False))
        first = self.run_cli("notify-from-context").stdout
        second = self.run_cli("notify-from-context").stdout
        self.assertIn("决断已派回", first)
        self.assertIn("决断已派回", second)
        tasks = json.loads(self.store.read_text())["tasks"]
        self.assertEqual(tasks["mt-test"]["status"], "decided")
        self.assertEqual(tasks["mt-test"]["decision_choice"], "只保存为参考文件")
        followups = [t for t in tasks.values() if t["id"] != "mt-test"]
        self.assertEqual(len(followups), 1)
        self.assertEqual(followups[0]["assignee"], "muse-noripchan4")
        self.assertIn("只保存为参考文件", followups[0]["detail"])

    def test_done_event_stays_a_plain_completion_summary(self):
        payload = {
            "id": "mt-done", "title": "普通任务", "status": "done",
            "assignee": "muse-outlook", "claimed_by": "muse-outlook",
            "outcome": "完成",
        }
        self.context.write_text(json.dumps({
            "events": [{
                "type": "muse.task.completed", "summary": "普通任务",
                "detail": json.dumps(payload, ensure_ascii=False),
            }],
            "answers": [],
        }, ensure_ascii=False))
        out = self.run_cli("notify-from-context").stdout
        self.assertIn("Muse 任务已完成", out)
        self.assertNotIn("```agent-autoloop", out)



    def test_site_down_patrol_event_enqueues_for_any_muse(self):
        self.context.write_text(json.dumps({
            "events": [{
                "id": 55979, "type": "site.down",
                "source": "website-watch-diaper", "subject": "diaper",
                "summary": "网站巡检发现异常",
                "detail": "连接、读取失败或超过 20 秒未完成",
                "link": "https://huasen-diaper.noripchan.dpdns.org/",
            }],
            "answers": [],
        }, ensure_ascii=False))
        out = self.run_cli("enqueue-from-context").stdout
        self.assertIn("已投递", out)
        tasks = json.loads(self.store.read_text())["tasks"]
        self.assertEqual(len(tasks), 1)
        task = next(iter(tasks.values()))
        self.assertEqual(task["assignee"], "any")
        self.assertIn("纸尿裤站", task["title"])
        self.assertIn("不要把这件巡检活转派给其他 AI Agent", task["detail"])
        # redelivery of the same event is idempotent
        out2 = self.run_cli("enqueue-from-context").stdout
        self.assertIn("重复投递已忽略", out2)
        self.assertEqual(len(json.loads(self.store.read_text())["tasks"]), 1)

    def test_p0_patrol_event_enqueues_for_any_muse_not_agy(self):
        self.context.write_text(json.dumps({
            "events": [{
                "id": "evt-p0-1", "type": "fault.p0", "source": "fault-watch",
                "subject": "oracle-new", "summary": "P0 故障",
                "detail": "docker 容器退出",
            }],
            "answers": [],
        }, ensure_ascii=False))
        self.run_cli("enqueue-from-context")
        tasks = json.loads(self.store.read_text())["tasks"]
        task = next(iter(tasks.values()))
        self.assertEqual(task["assignee"], "any")
        self.assertIn("P0 故障排查", task["title"])
        self.assertIn("docker 容器退出", task["detail"])


if __name__ == "__main__":
    unittest.main()
