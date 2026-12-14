#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Daily morning brief for the Agent-Autoloop hub.
Reads hub.db read-only, counts the last 24h of runs/events/cards and prints
ONE line to stdout. The hub records that first line as the round summary
(the receipt parser takes only the first line, capped at 500 chars), and
with tell:always it becomes the Telegram card text. Always exits 0 and
always starts the line with the finished-work marker, so a DB hiccup is
reported in the card itself instead of failing the round.

Stuck decision cards: an open ask card older than 24h is expanded in the
same line as "滞留 #id「title」(N天) 选1…/选2…", oldest first, at most 3.
Anything beyond that is counted as "另有 N 张滞留未列出". The line is
kept under SUMMARY_LIMIT by first dropping options, then whole cards.

Usage: morning_summary.py [db-path]  (db-path defaults to the live hub.db;
passing a path is only for offline tests against a synthetic copy.)
"""
import json
import sqlite3
import sys
from datetime import datetime, timedelta

DB = sys.argv[1] if len(sys.argv) > 1 else "/home/ubuntu/.agent-autoloop/hub.db"
CST = timedelta(hours=8)
STUCK_AFTER = timedelta(hours=24)
MAX_STUCK_SHOWN = 3
SUMMARY_LIMIT = 480
TITLE_LEN = 24
OPTION_LEN = 16


def parse_ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ")
    except Exception:
        try:
            return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            return None


def trunc(s, n):
    s = s or ""
    return s if len(s) <= n else s[:n] + "…"


def options_of(card):
    opts = card.get("options", [])
    if isinstance(opts, str):
        try:
            opts = json.loads(opts)
        except Exception:
            opts = []
    return [str(o) for o in opts] if isinstance(opts, list) else []


def main():
    now_utc = datetime.utcnow()
    now_cst = now_utc + CST
    today = now_cst.strftime("%m-%d")
    cutoff = now_utc - timedelta(hours=24)
    cutoff_iso = cutoff.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=10)
        cur = con.cursor()

        def first_id(coll, field):
            # ids grow with time; binary-search the first id inside the window
            # via point lookups, then step back a safety margin and let the
            # exact timestamp filter in SQL decide.
            row = cur.execute(
                "SELECT MAX(json_extract(data,'$.id')) FROM projections WHERE collection=?",
                (coll,),
            ).fetchone()
            hi = (row[0] or 0) + 1
            lo = 1
            while lo < hi:
                mid = (lo + hi) // 2
                r = cur.execute(
                    "SELECT json_extract(data,?) FROM projections WHERE collection=? AND key=?",
                    ("$." + field, coll, str(mid)),
                ).fetchone()
                if r and r[0] and r[0] >= cutoff_iso:
                    hi = mid
                else:
                    lo = mid + 1
            return max(1, lo - 2000)

        run_from = first_id("runs", "created_at")
        runs = [
            {"state": s, "rule": rule, "summary": summary, "created_at": created}
            for s, rule, summary, created in cur.execute(
                "SELECT json_extract(data,'$.state'), json_extract(data,'$.rule'),"
                " json_extract(data,'$.summary'), json_extract(data,'$.created_at')"
                " FROM projections WHERE collection='runs'"
                " AND json_extract(data,'$.id')>=?"
                " AND json_extract(data,'$.created_at')>=?",
                (run_from, cutoff_iso),
            )
        ]
        event_from = first_id("events", "received_at")
        p0_count = cur.execute(
            "SELECT COUNT(*) FROM projections WHERE collection='events'"
            " AND json_extract(data,'$.id')>=?"
            " AND json_extract(data,'$.type')='fault.p0'"
            " AND json_extract(data,'$.received_at')>=?",
            (event_from, cutoff_iso),
        ).fetchone()[0]
        ask_open = []
        for (data,) in cur.execute(
            "SELECT data FROM projections WHERE collection='cards'"
            " AND json_extract(data,'$.state')='open'"
            " AND json_extract(data,'$.kind')='ask'"
        ):
            try:
                ask_open.append(json.loads(data))
            except Exception:
                pass
        con.close()
    except Exception:
        print("做完了：中台早报 %s：账本暂读不到，hub 进程在跑，请看日志。" % today)
        return

    done = sum(1 for r in runs if r.get("state") == "done")
    # Only terminal bad states count as failed. Runs still claimed/queued are
    # in flight at counting time (watchdog fires every 2 min, so there is
    # almost always one) and must not be reported as failures.
    failed = [r for r in runs if r.get("state") in ("failed", "unknown", "cancelled")]
    inflight = [r for r in runs if r.get("state") in ("claimed", "queued")]
    p0 = [None] * p0_count
    site = {}
    for rule in ("检查鞋材站", "检查纸尿裤站"):
        rs = [r for r in runs if r.get("rule") == rule]
        rs.sort(key=lambda r: r.get("created_at", ""))
        if rs:
            site[rule] = rs[-1].get("summary", "")

    if failed:
        run_part = "共 %d 轮，成功 %d 轮、失败 %d 轮" % (len(runs), done, len(failed))
    elif inflight:
        run_part = "共 %d 轮，成功 %d 轮、另有 %d 轮进行中" % (len(runs), done, len(inflight))
    else:
        run_part = "共 %d 轮，全部成功" % len(runs)
    p0_part = ("P0 故障 %d 起" % len(p0)) if p0 else "无 P0 故障"
    if site and all("200" in (s or "") for s in site.values()):
        site_part = "两站巡检正常"
    elif site:
        site_part = "巡检见日志"
    else:
        site_part = "24 小时内无巡检记录"

    # Stuck decision cards: open ask cards older than STUCK_AFTER.
    stuck = []
    for c in ask_open:
        created = parse_ts(c.get("created_at", ""))
        if created and now_utc - created >= STUCK_AFTER:
            stuck.append(c)
    stuck.sort(key=lambda c: c.get("created_at", ""))

    def stuck_lines(count, with_options):
        lines = []
        for c in stuck[:count]:
            created = parse_ts(c.get("created_at", "")) or now_utc
            days = max(1, int((now_utc - created).total_seconds() // 86400))
            title = trunc(c.get("title", ""), TITLE_LEN)
            if with_options:
                opts = options_of(c)
                if opts:
                    opt_text = "/".join(
                        "选%d%s" % (i + 1, trunc(o, OPTION_LEN)) for i, o in enumerate(opts)
                    )
                    lines.append("#%s「%s」(%d天) %s" % (c.get("id"), title, days, opt_text))
                    continue
            lines.append("#%s「%s」(%d天)" % (c.get("id"), title, days))
        return lines

    def build_line(count, with_options):
        if ask_open and stuck:
            ask_part = "待决断 %d 张" % len(ask_open)
        elif ask_open:
            ask_part = "待决断 %d 张（%s）" % (len(ask_open), "、".join(c.get("title", "")[:12] for c in ask_open[:2]))
        else:
            ask_part = "无待决断"
        parts = [run_part, p0_part, ask_part]
        if stuck and count > 0:
            seg = "滞留：" + "；".join(stuck_lines(count, with_options))
            hidden = len(stuck) - count
            if hidden > 0:
                seg += "；另有%d张滞留未列出" % hidden
            parts.append(seg)
        parts.append(site_part)
        return "做完了：中台早报 %s：过去 24 小时%s。" % (today, "；".join(parts))

    line = None
    if stuck:
        # Prefer showing every stuck card; drop options first, then cards.
        for with_options, count in ((True, 3), (False, 3), (True, 2), (False, 2), (True, 1), (False, 1)):
            cand = build_line(count, with_options)
            if len(cand) <= SUMMARY_LIMIT:
                line = cand
                break
        if line is None:
            line = build_line(0, False)
    else:
        line = build_line(0, False)
    print(line)


if __name__ == "__main__":
    main()
