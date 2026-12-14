#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Add the morning-summary agent + daily-brief rule to rules.json atomically.
Usage: edit_rules.py <cron> <backup-suffix>
Asserts the old agent/rule are absent, writes a temp file, validates JSON,
then os.replace. Never overwrites rules.json directly.
"""
import json
import os
import shutil
import sys

CRON = sys.argv[1]
SUFFIX = sys.argv[2]
HOME = "/home/ubuntu/.agent-autoloop"
PATH = os.path.join(HOME, "rules.json")
BAK = PATH + ".bak." + SUFFIX
TMP = PATH + ".new"

with open(PATH, encoding="utf-8") as f:
    raw = f.read()
rules = json.loads(raw)

assert "morning-summary" not in rules["agents"], "agent already exists"
assert not any(r.get("name") == "每日早报" for r in rules["rules"]), "rule already exists"

rules["agents"]["morning-summary"] = {
    "name": "每日早报",
    "worker": "v2ray",
    "use": "command",
    "command": ["/usr/bin/python3", "{cwd}/morning_summary.py"],
}
rules["rules"].append({
    "name": "每日早报",
    "when": {"cron": CRON},
    "to": "morning-summary",
    "cwd": "/home/ubuntu/.agent-autoloop/work/morning-summary",
    "group": "morning-summary",
    "tell": "always",
})

with open(TMP, "w", encoding="utf-8") as f:
    f.write(json.dumps(rules, ensure_ascii=False, indent=1))
with open(TMP, encoding="utf-8") as f:
    json.load(f)  # validate before replacing
if not os.path.exists(BAK):
    shutil.copy2(PATH, BAK)
os.replace(TMP, PATH)
print("ok: agents=%d rules=%d cron=%s backup=%s" % (len(rules["agents"]), len(rules["rules"]), CRON, BAK))
