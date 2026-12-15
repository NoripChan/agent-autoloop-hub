#!/usr/bin/env python3
"""Shared claim lock for router-fault handoffs to the two Muse instances.

Lives on oracle-new next to router_sentinel.py. Both Muse hooks SSH here
and try-claim before waking their worker, so the same ask_card can only be
claimed once even if both hooks poll the same pending_muse entry.

Store: ~/.ai_ops/router_fault_claims.json (override with
ROUTER_FAULT_CLAIMS_FILE for tests), guarded by an flock on the sibling
.lock file; writes are atomic (tmp file + os.replace), mode 600.

Commands (all print one JSON object):
  try-claim --card N --assignee muse-outlook|colleague-muse|muse-noripchan4 [--router r2d|mini] [--ttl 7200]
  complete  --card N --assignee X --status done|needs-decision [--outcome TEXT]
            [--option TEXT ...] [--recommend N]   (needs-decision only;
            the sentinel turns these into a hub decision card for the user)
  decide    --card N --decision TEXT --decision-card M
            (record the user's click on that decision card)
  status    --card N
"""
import argparse, fcntl, json, os, sys, time
from pathlib import Path

ASSIGNEES = {"muse-outlook", "colleague-muse", "muse-noripchan4"}
DEFAULT_TTL = 7200  # claimed older than this may be taken over (worker died)


def store_path():
    p = os.environ.get("ROUTER_FAULT_CLAIMS_FILE")
    return Path(p) if p else Path.home() / ".ai_ops/router_fault_claims.json"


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
        self.data.setdefault("claims", {})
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


def clean_decision_options(options, recommend=None):
    """Validate the 2-5 options a hub ask card can carry (same rules as
    the Muse inbox, so both needs-decision paths behave alike)."""
    cleaned = [str(o).strip()[:200] for o in (options or []) if str(o).strip()]
    if not cleaned:
        if recommend is not None:
            return None, None, "没有决断选项时不能指定 recommend"
        return [], None, None
    if len(cleaned) < 2 or len(cleaned) > 5 or len(set(cleaned)) != len(cleaned):
        return None, None, "决断选项要有 2 到 5 个不重复的选项"
    if recommend is not None and not 0 <= recommend < len(cleaned):
        return None, None, "recommend 必须是决断选项的序号"
    return cleaned, recommend, None


def emit(obj, code=0):
    print(json.dumps(obj, ensure_ascii=False))
    return code


def try_claim(args):
    now = int(time.time())
    with LockedStore() as s:
        entry = s.data["claims"].get(args.card)
        if entry and entry.get("status") in ("done", "needs-decision", "decided"):
            return emit({"claimed": False, "reason": "finished",
                         "card": args.card, "owner": entry.get("assignee"),
                         "status": entry.get("status")})
        if entry and entry.get("status") == "claimed":
            age = now - int(entry.get("claimed_at", 0))
            if age < args.ttl:
                reason = ("already-claimed-by-self"
                          if entry.get("assignee") == args.assignee
                          else "claimed-by-other")
                return emit({"claimed": False, "reason": reason,
                             "card": args.card, "owner": entry.get("assignee"),
                             "age_sec": age})
            prev = entry.get("assignee")
            entry.update({"assignee": args.assignee, "router": args.router,
                          "claimed_at": now, "updated_at": now})
            s.save()
            return emit({"claimed": True, "reason": "takeover-stale",
                         "card": args.card, "owner": args.assignee,
                         "previous_owner": prev, "age_sec": age})
        s.data["claims"][args.card] = {
            "card": args.card, "assignee": args.assignee,
            "router": args.router, "status": "claimed",
            "claimed_at": now, "updated_at": now}
        s.save()
        return emit({"claimed": True, "reason": "new",
                     "card": args.card, "owner": args.assignee})


def complete(args):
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
        entry = s.data["claims"].get(args.card)
        if entry and entry.get("assignee") not in (None, args.assignee):
            return emit({"ok": False, "reason": "not-owner",
                         "card": args.card, "owner": entry.get("assignee")}, 3)
        if not entry:
            entry = {"card": args.card, "claimed_at": now}
            s.data["claims"][args.card] = entry
        entry.update({"assignee": args.assignee, "status": args.status,
                      "updated_at": now, "outcome": (args.outcome or "")[:500],
                      "decision_options": options,
                      "decision_recommend": recommend})
        s.save()
        return emit({"ok": True, "card": args.card,
                     "owner": args.assignee, "status": args.status})


def decide(args):
    """Record the user's decision-card click. Idempotent for the same
    decision card; only a needs-decision claim can be decided."""
    now = int(time.time())
    with LockedStore() as s:
        entry = s.data["claims"].get(args.card)
        if not entry:
            return emit({"ok": False, "reason": "not-found",
                         "card": args.card}, 3)
        if entry.get("status") == "decided":
            same = str(entry.get("decision_card")) == str(args.decision_card)
            return emit({"ok": same, "reason": "already-decided",
                         "card": args.card, "claim": entry}, 0 if same else 3)
        if entry.get("status") != "needs-decision":
            return emit({"ok": False, "reason": "not-needs-decision",
                         "card": args.card, "status": entry.get("status")}, 3)
        entry.update({"status": "decided",
                      "decision_choice": (args.decision or "")[:500],
                      "decision_card": args.decision_card,
                      "decision_at": now, "updated_at": now})
        s.save()
        return emit({"ok": True, "card": args.card, "claim": entry})


def status(args):
    with LockedStore() as s:
        return emit({"card": args.card,
                     "claim": s.data["claims"].get(args.card)})


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("try-claim", "complete", "decide", "status"):
        p = sub.add_parser(name)
        p.add_argument("--card", required=True)
        if name in ("try-claim", "complete"):
            p.add_argument("--assignee", required=True, choices=sorted(ASSIGNEES))
        if name == "try-claim":
            p.add_argument("--router", default="")
            p.add_argument("--ttl", type=int, default=DEFAULT_TTL)
        if name == "complete":
            p.add_argument("--status", required=True,
                           choices=["done", "needs-decision"])
            p.add_argument("--outcome", default="")
            p.add_argument("--option", action="append", default=[],
                           help="needs-decision 的决断选项，可重复 2 到 5 次")
            p.add_argument("--recommend", type=int, default=None)
        if name == "decide":
            p.add_argument("--decision", required=True)
            p.add_argument("--decision-card", required=True)
    args = ap.parse_args()
    if not str(args.card).isdigit():
        return emit({"ok": False, "reason": "card must be numeric"}, 2)
    return {"try-claim": try_claim, "complete": complete,
            "decide": decide, "status": status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
