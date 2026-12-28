#!/usr/bin/env python3
"""Muse task inbox: general task queue for the three Muse instances.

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
  enqueue --assignee muse-outlook|colleague-muse|muse-noripchan4|any --title T
          [--detail D] [--created-by X] [--id ID]
  claim-next --assignee muse-outlook|colleague-muse|muse-noripchan4 [--ttl 7200]
  peek --assignee X          (dry-run: what claim-next would take)
  complete --id ID --assignee X --status done|needs-decision|failed
           [--outcome TEXT] [--option TEXT ...] [--recommend N]
  status --id ID
  list [--status pending|claimed|done|needs-decision|decided|failed]
"""
import argparse, fcntl, json, os, secrets, sys, time, urllib.request
from pathlib import Path

ASSIGNEES = {"muse-outlook", "colleague-muse", "muse-noripchan4"}
LABELS = {"muse-outlook": "Muse（本机）", "colleague-muse": "同事 Muse（Noripchan）",
          "muse-noripchan4": "第三台 Muse（noripchan4）",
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


PATROL_SITE_NAMES = {"diaper": "纸尿裤站", "shoe": "鞋材站"}

AX3600_ALERT_LABELS = {
    "stale": "日志停更或缺失",
    "password-login": "检测到密码登录成功",
    "pubkey-failure": "公钥认证失败集中出现",
    "fw-drop-surge": "WAN 入站丢包激增",
}


def patrol_task(ev):
    """Map a patrol anomaly event to an inbox task for any Muse.

    Returns (task_id, title, detail, created_by) or None when the event is
    not a patrol anomaly. Idempotent: the hub event id/key seeds the task
    id, so a redelivered event does not create a second task.
    """
    etype = str(ev.get("type", ""))
    source = str(ev.get("source", ""))
    subject = str(ev.get("subject", ""))
    summary = str(ev.get("summary", ""))
    detail = str(ev.get("detail", ""))
    link = str(ev.get("link", ""))
    seed = str(ev.get("id") or ev.get("key") or "")
    instructions = (
        "排查要求：先只读核实当前状态（站点/主机现在是否已恢复、异常是否"
        "仍在），以实测为准；已恢复就回写 done 说明是短暂抖动还是已自恢复；"
        "仍异常就查清原因。重启、改生产配置、删数据、停服等动作先回写 "
        "needs-decision 并带 2-5 个 --option 等用户批准，不要自行动手。"
        "不要把这件巡检活转派给其他 AI Agent（agy/codex 等），只在三台 "
        "Muse 之间处理。")
    if etype == "site.down" and source.startswith("website-watch"):
        name = PATROL_SITE_NAMES.get(subject, subject or "网站")
        title = f"网站巡检异常排查：{name}暂时无法正常访问"
        body = (f"自动巡检（每 5 分钟零 token 脚本探活）发现{name}异常，"
                f"按用户 2026-12-15 规则派给 Muse 同事排查。\n"
                f"巡检结论：{summary}；{detail}\n地址：{link}\n{instructions}")
        return (f"patrol-site-{subject}-{seed}"[:120] if seed else new_id(),
                title, body, source)
    if etype == "fault.p0":
        title = f"P0 故障排查：{subject or '主机巡视异常'}"
        body = (f"主机巡视上报 P0 故障，按用户 2026-12-15 规则派给 Muse "
                f"同事排查（不再派 agy 等其他 AI Agent）。\n"
                f"{summary}\n{detail}\n{instructions}"
                f"核实顺序参考：容器是否活着（docker ps）、关键容器日志最后 "
                f"50 行、磁盘和内存、站内地址是否 200、数据库探针 SELECT 1。")
        return (f"patrol-p0-{seed}"[:120] if seed else new_id(),
                title, body, source or "fault-watch")
    if etype in ("backup.failed", "backup.overdue") and source in ("backup-watch", "muse-colleague", "muse-noripchan4"):
        kind = "失败" if etype == "backup.failed" else "逾期未跑"
        title = f"备份异常排查：{subject or '备份任务'}{kind}"
        body = (f"备份巡视上报{kind}，按用户 2026-12-18 规则（成功失败都发卡、"
                f"失败派 Muse 排查）派给 Muse 同事排查。\n"
                f"{summary}\n{detail}\n{instructions}"
                f"核实顺序参考：先看对应机器备份日志尾部与 R2D 上最新备份文件"
                f"时间，确认是真失败/真逾期还是已自恢复；不要手动触发真实"
                f"备份去试，改脚本或生产配置先 needs-decision。")
        return (f"patrol-backup-{subject}-{seed}"[:120] if seed else new_id(),
                title, body, source)
    if etype == "ax3600.log.alert" and source == "ax3600-log-watch":
        # 2026-12-28 用户明确 auth-failure 不发卡不派单（banIP 自动封禁），
        # 防御旧事件重放，与 test 同等忽略。
        if subject in ("test", "auth-failure"):
            return None
        label = AX3600_ALERT_LABELS.get(subject) or summary or subject or "日志异常"
        title = f"AX3600 日志告警排查：{label}"
        extra = (
            "AX3600 专属只读核查指引："
            "先看中台机上 /var/log/ax3600/ax3600.log 对应时段原始行核对来源与时间；"
            "密码登录/公钥认证失败要核来源是否家人设备或三台 Muse；"
            "网关只经 Tailscale 内网只读查看；"
            "不改路由器防火墙/sshd/端口配置。"
        )
        parts = [p for p in (summary, detail, instructions, extra) if p]
        body = "\n".join(parts)
        task_id = f"patrol-ax3600-{subject}-{seed}"[:120] if seed else new_id()
        return (task_id, title, body, source)
    return None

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
            # Patrol rule (2026-12-15 user): every auto/website/host patrol
            # investigation goes to the three Muse instances (assignee=any,
            # whoever wakes first claims it), never to another AI agent.
            # The zero-token probe scripts only detect; Muse investigates.
            patrol = patrol_task(ev)
            if patrol:
                task_id, title, detail, created_by = patrol
                task, created = enqueue_task(
                    s, task_id, "any", title, detail, created_by)
                label = LABELS["any"]
                summaries.append(
                    f"{'已投递' if created else '重复投递已忽略'} {task['id']} 给{label}")
                if created:
                    notices.append({
                        "title": f"Muse 任务已投递：{task['title']}"[:120],
                        "text": (f"巡检异常已进投递箱，指派给{label}，"
                                 f"谁先醒谁领取排查。\n{task['detail'][:600]}")[:900]})
                continue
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


def clean_decision_options(options, recommend=None):
    """Validate the 2-5 options a hub ask card can carry."""
    cleaned = [str(option).strip()[:200] for option in (options or [])
               if str(option).strip()]
    if not cleaned:
        if recommend is not None:
            return None, None, "没有决断选项时不能指定 recommend"
        return [], None, None
    if len(cleaned) < 2 or len(cleaned) > 5 or len(set(cleaned)) != len(cleaned):
        return None, None, "决断选项要有 2 到 5 个不重复的选项"
    if recommend is not None and not 0 <= recommend < len(cleaned):
        return None, None, "recommend 必须是决断选项的序号"
    return cleaned, recommend, None


def decision_options_for(payload):
    options, recommend, error = clean_decision_options(
        payload.get("decision_options"), payload.get("decision_recommend"))
    if options and not error:
        return options, recommend
    if (payload.get("claimed_by") or payload.get("assignee")) == "muse-outlook":
        return ["继续处理", "先不处理", "改派其他 Muse 处理"], 0
    return ["按结果中的建议继续", "先不处理", "交给 muse-outlook 处理"], 2


def decision_ask(payload, title):
    """Build a real hub ask card; notice cards have no decision buttons."""
    options, recommend = decision_options_for(payload)
    task_id = str(payload.get("id") or "")
    who = LABELS.get(payload.get("claimed_by") or payload.get("assignee"), "")
    outcome = str(payload.get("outcome") or "执行者需要你决定下一步。")
    text = f"{outcome}\n\n执行者：{who}\n任务：{task_id}"[:4000]
    about = json.dumps({
        "task_id": task_id,
        "title": title[:200],
        "assignee": payload.get("assignee"),
        "claimed_by": payload.get("claimed_by"),
        "outcome": outcome[:1800],
        "options": options,
    }, ensure_ascii=False)[:4000]
    ask = {
        "title": f"需你决断：{title}"[:200],
        "text": text,
        "options": options,
        "about": about,
        "key": f"muse-decision-{task_id}-{payload.get('updated_at', '')}"[:100],
    }
    if recommend is not None:
        ask["recommend"] = recommend
    return ask


def route_decision_answer(answer):
    """Route a clicked ask-card answer back to the worker as a follow-up."""
    card = answer.get("card")
    options = answer.get("options") or []
    choice = answer.get("choice")
    if answer.get("text"):
        decision = str(answer["text"])
    elif isinstance(choice, int) and 0 <= choice < len(options):
        decision = str(options[choice])
    else:
        decision = "未记录具体选项"
    try:
        about = json.loads(answer.get("about") or "")
        if not isinstance(about, dict):
            about = {}
    except Exception:
        about = {}
    task_id = str(about.get("task_id") or "")
    title = str(about.get("title") or answer.get("title") or "未命名任务")
    assignee = about.get("claimed_by")
    if assignee not in ASSIGNEES:
        assignee = about.get("assignee")
    if assignee not in ASSIGNEES:
        assignee = "muse-outlook"
    followup_id = f"mt-decision-{card}" if card else f"mt-decision-{task_id or 'unknown'}"
    detail = (
        f"用户已在中台决断卡 #{card} 作出决定：{decision}\n\n"
        f"原任务：{title}（{task_id}）\n"
        f"原结果：{about.get('outcome', '')}\n\n"
        "请按这个决定继续处理；不要重做已经完成的部分。"
        "若决定是先不处理，只核对无需动作后 complete done。"
        "若决定涉及删数据、停服、发邮件、花钱或改生产配置，仍按原授权边界先确认。"
    )[:MAX_DETAIL]
    now = int(time.time())
    with LockedStore() as store:
        followup, _created = enqueue_task(
            store, followup_id, assignee, f"决断后续：{title}"[:200], detail,
            f"hub-decision-card-{card}")
        original = store.data["tasks"].get(task_id)
        if original:
            original.update({
                "status": "decided",
                "decision_choice": decision,
                "decision_card": card,
                "decision_at": now,
                "followup_id": followup["id"],
                "updated_at": now,
            })
        store.save()
    return f"决断已派回{LABELS[assignee]}：{title}，选择「{decision}」"[:400]


def notify_hub(task):
    """Best-effort hub event for a completed task.

    Done/failed use the tell=always completion rule (fyi notice).
    Needs-decision uses a separate tell=needed rule so the notify agent can
    emit a real ask card with buttons instead of another closed notice.
    Runs on oracle-v2ray; reads the local source key server-side, never
    prints it. Skipped in tests and never fails the complete."""
    if os.environ.get("MUSE_INBOX_FILE") or os.environ.get("MUSE_INBOX_NO_NOTIFY"):
        return False
    try:
        cfg = json.loads((Path.home() / ".agent-autoloop/config.json").read_text())
        key = cfg["source"]["key"]
        decision = task["status"] == "needs-decision"
        body = {"id": f"{task['id']}:completed:{task['status']}:{task['updated_at']}",
                "type": "muse.task.decision-needed" if decision else "muse.task.completed",
                "subject": (f"muse-task-{task['assignee']}-{task['id']}" if decision
                            else f"muse-task-{task['assignee']}"),
                "summary": task["title"][:200],
                "detail": json.dumps(
                    {"id": task["id"], "title": task["title"],
                     "status": task["status"], "assignee": task["assignee"],
                     "claimed_by": task["claimed_by"],
                     "outcome": task["outcome"],
                     "decision_options": task.get("decision_options") or [],
                     "decision_recommend": task.get("decision_recommend"),
                     "updated_at": task["updated_at"]}, ensure_ascii=False)}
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
    options, recommend, error = clean_decision_options(
        getattr(args, "option", []), getattr(args, "recommend", None))
    if error:
        return emit({"ok": False, "reason": "bad-decision-options",
                     "error": error}, 2)
    if args.status != "needs-decision" and options:
        return emit({"ok": False, "reason": "bad-decision-options",
                     "error": "只有 needs-decision 才能带决断选项"}, 2)
    now = int(time.time())
    with LockedStore() as s:
        task = s.data["tasks"].get(args.id)
        if not task:
            return emit({"ok": False, "reason": "not-found", "id": args.id}, 3)
        if task.get("claimed_by") not in (None, args.assignee):
            return emit({"ok": False, "reason": "not-owner", "id": args.id,
                         "owner": task.get("claimed_by")}, 3)
        task.update({"status": args.status, "claimed_by": args.assignee,
                     "updated_at": now, "outcome": (args.outcome or "")[:2000],
                     "decision_options": options,
                     "decision_recommend": recommend})
        s.save()
        task = dict(task)
    notified = notify_hub(task)
    return emit({"ok": True, "notified": notified, "task": task})


def cmd_notify_from_context(args):
    """Hub agent entry for completion and decision events.

    Done/failed summaries become fyi cards through the tell=always rule.
    Needs-decision events emit ask receipts (real decision cards with
    buttons). Answers to those cards are routed back into the inbox as
    follow-up tasks for the original worker."""
    try:
        ctx = json.loads(Path(os.environ["AGENT_AUTOLOOP_CONTEXT"]).read_text())
        events = ctx.get("events", [])
        answers = ctx.get("answers", [])
    except Exception as e:
        print(f"没跑成：读不到事件上下文 {e}")
        return 0
    labels = {"done": "已完成", "needs-decision": "需你决断", "failed": "失败"}
    summaries, asks = [], []
    for answer in answers:
        summaries.append(route_decision_answer(answer))
    for ev in events:
        try:
            payload = json.loads(ev.get("detail", ""))
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}
        status = payload.get("status", "done")
        title = payload.get("title") or ev.get("summary", "")
        who = LABELS.get(payload.get("claimed_by") or payload.get("assignee"), "")
        if status == "needs-decision":
            asks.append(decision_ask(payload, title))
            summaries.append(
                f"已生成决断卡：{title}（{who}，{payload.get('id', '')}）"[:400])
        else:
            summaries.append(
                f"Muse 任务{labels.get(status, status)}：{title}"
                f"（{who}，{payload.get('id', '')}）结果：{payload.get('outcome', '')}"[:400])
    prefix = "待你处理：" if asks and not answers else "做完了："
    print(prefix + ("；".join(summaries) if summaries else "无事件"))
    if asks:
        print("```agent-autoloop")
        print(json.dumps({"ask": asks[:5]}, ensure_ascii=False))
        print("```")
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
    p.add_argument("--option", action="append", default=[],
                   help="needs-decision 的决断选项，可重复 2 到 5 次")
    p.add_argument("--recommend", type=int, default=None,
                   help="推荐选项序号，从 0 开始")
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
