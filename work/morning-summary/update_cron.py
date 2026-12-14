#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Change only the cron of the 每日早报 rule, atomically.
Usage: update_cron.py <cron> <backup-suffix>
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
    rules = json.load(f)

targets = [r for r in rules["rules"] if r.get("name") == "每日早报"]
assert len(targets) == 1, "expected exactly one 每日早报 rule, got %d" % len(targets)
old = targets[0]["when"]["cron"]
targets[0]["when"]["cron"] = CRON

with open(TMP, "w", encoding="utf-8") as f:
    f.write(json.dumps(rules, ensure_ascii=False, indent=1))
with open(TMP, encoding="utf-8") as f:
    json.load(f)
if not os.path.exists(BAK):
    shutil.copy2(PATH, BAK)
os.replace(TMP, PATH)
print("ok: cron %s -> %s backup=%s" % (old, CRON, BAK))
