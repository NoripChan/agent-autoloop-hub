#!/usr/bin/env python3
"""Muse task inbox: general task queue for the two Muse instances.

Lives on oracle-v2ray in ~/.agent-autoloop/work/muse-inbox/. Tasks arrive
as hub events muse.task.<assignee> (source=muse) and are enqueued by the
hub rule agent via `enqueue-from-context`. Each Muse's zero-token hook
SSHes here every 5 minutes and `claim-next`s: only tasks assigned to
itself (or assignee=any) are claimable, claiming is atomic under flock,
one fresh claimed task per Muse at a time, claimed older than TTL may be
taken over. The worker `complete`s the task when done.

Store: tasks.json next to this script (override MUSE_INBOX_FILE for
tests), flock on the sibling .lock, atomic replace, mode 600.

Commands (JSON out, except enqueue-from-context which prints a hub
receipt):
  enqueue-from-context
  enqueue --assignee muse-outlook|colleague-muse|any --title T
          [--detail D] [--created-by X] [--id ID]
  claim-next --assignee muse-outlook|colleague-muse [--ttl 7200]
  peek --assignee X          (dry-run: what claim-next would take)
  complete --id ID --assignee X --status done|needs-decision|failed
           [--outcome TEXT]
  status --id ID
  list [--status pending|claimed|done|needs-decision|failed]
"""
import argparse, fcntl, json, os, secrets, sys, time, urllib.request
from pathlib import Path

ASSIGNEES = {"muse-outlook", "colleague-muse"}
LABELS = {"muse-outlook": "Muse（本机）", "colleague-muse": "同事 Muse",
          "any": "任一 Muse"}
DEFAULT_TTL = 7200
MAX_DETAIL = 20000


def store_path():
    p = os.environ.get("MUSE_INBOX_FILE")
    return Path(p) if p else Path(__file__).resolve().parent / "tasks.json"


class LockedStore:
    def __enter__(self):
        self.path = store_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lockf = open(str(self.path) + ".lock", "a+")
        fcntl.flock(self.lockf, fcntl.LOCK_EX)
        try:
            self.data = json.loads(self.path.read_text())
            if not isinstance(self.data, dict):
                self.data = {}
        except Exception:
            self.data = {}
        self.data.setdefault("tasks", {})
        return self

    def save(self):
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def __exit__(self, *exc):
        fcntl.flock(self.lockf, fcntl.LOCK_UN)
        self.lockf.close()
        return False


def emit(obj, code=0):
    print(json.dumps(obj, ensure_ascii=False))
    return code


def new_id():
    return f"mt-{int(time.time())}-{secrets.token_hex(3)}"


def enqueue_task(s, task_id, assignee, title, detail, created_by):
    """Idempotent by task_id. Returns (task, created_bool)."""
    existing = s.data["tasks"].get(task_id)
    if existing:
        return existing, False
    now = int(time.time())
    task = {"id": task_id, "title": (title or "未命名任务")[:200],
            "detail": (detail or "")[:MAX_DETAIL], "assignee": assignee,
            "created_by": created_by or "", "created_at": now,
            "status": "pending", "claimed_by": None, "claimed_at": None,
            "updated_at": now, "outcome": ""}
    s.data["tasks"][task_id] = task
    s.save()
    return task, True


def cmd_enqueue(args):
    if args.assignee not in ASSIGNEES | {"any"}:
        return emit({"ok": False, "reason": "bad assignee"}, 2)
    with LockedStore() as s:
        task, created = enqueue_task(s, args.id or new_id(), args.assignee,
                                     args.title, args.detail, args.created_by)
    return emit({"ok": True, "created": created, "task": task})


def cmd_enqueue_from_context(args):
    """Hub agent entry: read events from AGENT_AUTOLOOP_CONTEXT, enqueue,
    print receipt first line + notice card."""
    try:
        ctx = json.loads(Path(os.environ["AGENT_AUTOLOOP_CONTEXT"]).read_text())
        events = ctx.get("events", [])
    except Exception as e:
        print(f"没跑成：读不到事件上下文 {e}")
        return 0
    notices, summaries = [], []
    with LockedStore() as s:
        for ev in events:
            etype = str(ev.get("type", ""))
            assignee = etype.rsplit(".", 1)[-1] if etype.startswith("muse.task.") else ""
            if assignee not in ASSIGNEES | {"any"}:
                summaries.append(f"忽略未知类型 {etype}")
                continue
            title, detail, created_by = ev.get("summary", ""), ev.get("detail", ""), ""
            try:
                payload = json.loads(detail)
                if isinstance(payload, dict):
                    title = payload.get("title") or title
                    created_by = payload.get("created_by", "")
                    detail = payload.get("detail", "")
            except Exception:
                pass
            task, created = enqueue_task(
                s, str(ev.get("id") or new_id()), assignee, title, detail,
                created_by or str(ev.get("source", "")))
            label = LABELS[assignee]
            summaries.append(
                f"{'已投递' if created else '重复投递已忽略'} {task['id']} 给{label}")
            if created:
                notices.append({
                    "title": f"Muse 任务已投递：{task['title']}"[:120],
                    "text": (f"任务 {task['id']} 已进投递箱，指派给{label}，"
                             f"最迟约 5 分钟内被领取。\n{task['detail'][:600]}")[:900]})
    print("做完了：" + "；".join(summaries or ["无事件"]))
    if notices:
        print("```agent-autoloop")
        print(json.dumps({"notice": notices}, ensure_ascii=False))
        print("```")
    return 0


def pick_next(tasks, assignee, now, ttl):
    """Oldest claimable task for assignee, or (None, reason)."""
    mine_fresh = [t for t in tasks.values()
                  if t.get("status") == "claimed"
                  and t.get("claimed_by") == assignee
                  and now - int(t.get("claimed_at") or 0) < ttl]
    if mine_fresh:
        return None, "busy"
    candidates = []
    for t in tasks.values():
        if t.get("status") == "pending" and t.get("assignee") in (assignee, "any"):
            candidates.append((t.get("created_at", 0), t, "new"))
        elif (t.get("status") == "claimed"
              and now - int(t.get("claimed_at") or 0) >= ttl):
            # Stale claim: assignee may be down; either Muse may take over.
            candidates.append((t.get("created_at", 0), t, "takeover-stale"))
    if not candidates:
        return None, "empty"
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1], candidates[0][2]


def cmd_claim_next(args):
    if args.assignee not in ASSIGNEES:
        return emit({"claimed": False, "reason": "bad assignee"}, 2)
    now = int(time.time())
    with LockedStore() as s:
        task, reason = pick_next(s.data["tasks"], args.assignee, now, args.ttl)
        if not task:
            return emit({"claimed": False, "reason": reason})
        prev = task.get("claimed_by")
        task.update({"status": "claimed", "claimed_by": args.assignee,
                     "claimed_at": now, "updated_at": now})
        s.save()
        return emit({"claimed": True, "reason": reason,
                     "previous_owner": prev, "task": task})


def cmd_peek(args):
    if args.assignee not in ASSIGNEES:
        return emit({"would_claim": False, "reason": "bad assignee"}, 2)
    now = int(time.time())
    with LockedStore() as s:
        task, reason = pick_next(s.data["tasks"], args.assignee, now, args.ttl)
    if not task:
        return emit({"would_claim": False, "reason": reason})
    return emit({"would_claim": True, "reason": reason,
                 "task": {k: task.get(k) for k in
                          ("id", "title", "assignee", "created_by")}})


def notify_hub(task):
    """Best-effort completion event to the hub so a fyi card pushes to
    Telegram + Bark + Slack. Runs on oracle-v2ray; reads the local source
    key from hub config server-side, never prints it. Skipped in tests
    (MUSE_INBOX_FILE override) and never fails the complete."""
    if os.environ.get("MUSE_INBOX_FILE") or os.environ.get("MUSE_INBOX_NO_NOTIFY"):
        return False
    try:
        cfg = json.loads((Path.home() / ".agent-autoloop/config.json").read_text())
        key = cfg["source"]["key"]
        body = {"id": f"{task['id']}:completed:{task['status']}:{task['updated_at']}",
                "type": "muse.task.completed",
                "subject": f"muse-task-{task['assignee']}",
                "summary": task["title"][:200],
                "detail": json.dumps(
                    {"id": task["id"], "title": task["title"],
                     "status": task["status"], "assignee": task["assignee"],
                     "claimed_by": task["claimed_by"],
                     "outcome": task["outcome"]}, ensure_ascii=False)}
        req = urllib.request.Request(
            "http://127.0.0.1:3350/v1/events",
            data=json.dumps(body, ensure_ascii=False).encode(), method="POST",
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    except Exception:
        return False


def cmd_complete(args):
    now = int(time.time())
    with LockedStore() as s:
        task = s.data["tasks"].get(args.id)
        if not task:
            return emit({"ok": False, "reason": "not-found", "id": args.id}, 3)
        if task.get("claimed_by") not in (None, args.assignee):
            return emit({"ok": False, "reason": "not-owner", "id": args.id,
                         "owner": task.get("claimed_by")}, 3)
        task.update({"status": args.status, "claimed_by": args.assignee,
                     "updated_at": now, "outcome": (args.outcome or "")[:2000]})
        s.save()
        task = dict(task)
    notified = notify_hub(task)
    return emit({"ok": True, "notified": notified, "task": task})


def cmd_notify_from_context(args):
    """Hub agent entry for muse.task.completed: emit an fyi notice card
    (born closed, delivered to Telegram/Bark/Slack within 24h)."""
    try:
        ctx = json.loads(Path(os.environ["AGENT_AUTOLOOP_CONTEXT"]).read_text())
        events = ctx.get("events", [])
    except Exception as e:
        print(f"没跑成：读不到事件上下文 {e}")
        return 0
    # Rule tell=always turns this summary into an fyi card pushed to
    # Telegram+Bark+Slack; receipt notices cannot carry fyi.
    labels = {"done": "已完成", "needs-decision": "需你决断", "failed": "失败"}
    summaries = []
    for ev in events:
        try:
            p = json.loads(ev.get("detail", ""))
        except Exception:
            p = {}
        status = p.get("status", "done")
        title = p.get("title") or ev.get("summary", "")
        who = LABELS.get(p.get("claimed_by") or p.get("assignee"), "")
        summaries.append(
            f"Muse 任务{labels.get(status, status)}：{title}"
            f"（{who}，{p.get('id', '')}）结果：{p.get('outcome', '')}"[:400])
    print("做完了：" + ("；".join(summaries) if summaries else "无事件"))
    return 0


def cmd_status(args):
    with LockedStore() as s:
        return emit({"id": args.id, "task": s.data["tasks"].get(args.id)})


def cmd_list(args):
    with LockedStore() as s:
        tasks = [t for t in s.data["tasks"].values()
                 if not args.status or t.get("status") == args.status]
    tasks.sort(key=lambda t: t.get("created_at", 0))
    return emit({"tasks": [{k: t.get(k) for k in
                            ("id", "title", "assignee", "status", "claimed_by",
                             "created_by", "created_at")} for t in tasks]})


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("enqueue-from-context")
    sub.add_parser("notify-from-context")
    p = sub.add_parser("enqueue")
    p.add_argument("--assignee", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--detail", default="")
    p.add_argument("--created-by", default="")
    p.add_argument("--id", default="")
    for name in ("claim-next", "peek"):
        p = sub.add_parser(name)
        p.add_argument("--assignee", required=True)
        p.add_argument("--ttl", type=int, default=DEFAULT_TTL)
    p = sub.add_parser("complete")
    p.add_argument("--id", required=True)
    p.add_argument("--assignee", required=True)
    p.add_argument("--status", required=True,
                   choices=["done", "needs-decision", "failed"])
    p.add_argument("--outcome", default="")
    p = sub.add_parser("status")
    p.add_argument("--id", required=True)
    p = sub.add_parser("list")
    p.add_argument("--status", default="")
    args = ap.parse_args()
    return {"enqueue-from-context": cmd_enqueue_from_context,
            "notify-from-context": cmd_notify_from_context,
            "enqueue": cmd_enqueue, "claim-next": cmd_claim_next,
            "peek": cmd_peek, "complete": cmd_complete,
            "status": cmd_status, "list": cmd_list}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
