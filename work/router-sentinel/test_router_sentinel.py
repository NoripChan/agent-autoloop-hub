#!/usr/bin/env python3
"""Tests for router-fault needs-decision -> hub decision card.

Run: python3 work/router-sentinel/test_router_sentinel.py
Uses a temp claims file; never touches production state.
"""
import importlib.util, json, os, sys, tempfile, types
from pathlib import Path

HERE = Path(__file__).resolve().parent
TMP = tempfile.mkdtemp(prefix="router-sentinel-test-")
CLAIMS_FILE = os.path.join(TMP, "claims.json")
os.environ["ROUTER_FAULT_CLAIMS_FILE"] = CLAIMS_FILE
os.environ["ROUTER_SENTINEL_STATE_FILE"] = os.path.join(TMP, "state.json")


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


claim = load("router_fault_claim")
sentinel = load("router_sentinel")


def args(**kw):
    return types.SimpleNamespace(**kw)


def read_claims():
    return json.loads(Path(CLAIMS_FILE).read_text())["claims"]


def seed(card="312", **entry):
    data = {"claims": {card: {"card": card, "assignee": "colleague-muse",
                               "router": "mini", "status": "needs-decision",
                               "claimed_at": 100, "updated_at": 200,
                               "outcome": "需用户批准重启Mini，未自行重启。",
                               **entry}}}
    Path(CLAIMS_FILE).write_text(json.dumps(data, ensure_ascii=False))
    return data["claims"]


def mini_state(**kw):
    return {"pending_muse": {"ask_card": 312, "at": 150,
                              "assignee": "colleague-muse",
                              "problems": ["/opt 已只读挂载"]},
            "last_problems": ["/opt 已只读挂载"], **kw}


# --- claim script: options validation + storage + decide ---
seed(status="claimed")
rc = claim.complete(args(card="312", assignee="colleague-muse",
                         status="needs-decision", outcome="需批准重启",
                         option=["批准重启 Mini", "先不重启"], recommend=0))
assert rc == 0
entry = read_claims()["312"]
assert entry["decision_options"] == ["批准重启 Mini", "先不重启"], entry
assert entry["decision_recommend"] == 0

assert claim.complete(args(card="312", assignee="colleague-muse",
                           status="needs-decision", outcome="x",
                           option=["只有一个"], recommend=None)) == 2
assert claim.complete(args(card="312", assignee="colleague-muse",
                           status="done", outcome="x",
                           option=["甲", "乙"], recommend=None)) == 2

assert claim.decide(args(card="312", decision="批准重启 Mini",
                         decision_card=999)) == 0
assert read_claims()["312"]["status"] == "decided"
assert claim.decide(args(card="312", decision="批准重启 Mini",
                         decision_card=999)) == 0  # idempotent
assert claim.decide(args(card="312", decision="别的",
                         decision_card=1000)) == 3
assert claim.try_claim(args(card="312", assignee="muse-outlook",
                            router="mini", ttl=7200)) == 0
assert read_claims()["312"]["status"] == "decided"  # not re-claimed

# --- sentinel: current Mini claim (no options) -> decision card, once ---
claims = seed()
st = mini_state()
ask = sentinel.maybe_decision_ask("mini", "Mini", st, claims, now=1000)
assert ask and ask["title"] == "路由器故障需你决断：Mini", ask
assert ask["options"][0] == "批准并交给 同事 Muse 执行", ask["options"]
assert ask["options"][1] == "批准并改交 Muse（本机） 执行"
assert ask["recommend"] == 0
assert "需用户批准重启Mini" in ask["text"] and "#312" in ask["text"]
assert json.loads(ask["about"])["claim_card"] == "312"
assert sentinel.maybe_decision_ask("mini", "Mini", st, claims, now=1001) is None

# custom options from executor are used verbatim
claims = seed(decision_options=["批准重启 Mini", "先不重启，继续观察"],
              decision_recommend=1)
ask = sentinel.maybe_decision_ask("mini", "Mini", mini_state(), claims, now=1000)
assert ask["options"] == ["批准重启 Mini", "先不重启，继续观察"]
assert ask["recommend"] == 1
assert json.loads(ask["about"])["custom_options"] is True

# mute suppresses; done claim produces nothing
assert sentinel.maybe_decision_ask(
    "mini", "Mini", mini_state(mute_until=2000), seed(), now=1000) is None
assert sentinel.maybe_decision_ask(
    "mini", "Mini", mini_state(), seed(status="done"), now=1000) is None

# --- answer routing: default options ---
def answer(choice=None, text=None, custom=False, card=999):
    opts = (["批准重启 Mini", "先不重启"] if custom
            else sentinel.default_decision_options("colleague-muse"))
    return {"title": sentinel.decision_title("Mini"), "card": card,
            "choice": choice, "text": text, "options": opts,
            "about": json.dumps({"router": "mini", "claim_card": "312",
                                  "assignee": "colleague-muse",
                                  "outcome": "需用户批准重启Mini",
                                  "options": opts,
                                  "custom_options": custom},
                                 ensure_ascii=False)}

claims = seed(); st = mini_state()
note, notice = sentinel.process_decision_answer(
    "mini", "Mini", st, answer(choice=0), claims, now=2000)
assert st["pending_muse"]["assignee"] == "colleague-muse"
assert st["pending_muse"]["ask_card"] == 999
assert st["pending_muse"]["parent_card"] == "312"
assert "用户已在决断卡 #999 批准" in st["pending_muse"]["problems"][0]
assert read_claims()["312"]["status"] == "decided"
assert notice and "派回同事 Muse" in notice["title"]

claims = seed(); st = mini_state()
sentinel.process_decision_answer("mini", "Mini", st, answer(choice=1),
                                 claims, now=2000)
assert st["pending_muse"]["assignee"] == "muse-outlook"

claims = seed(); st = mini_state()
sentinel.process_decision_answer("mini", "Mini", st, answer(choice=2),
                                 claims, now=2000)
assert st["pending_muse"] is None and st["snooze_until"] == 2000 + 7200

claims = seed(); st = mini_state()
sentinel.process_decision_answer("mini", "Mini", st, answer(choice=3),
                                 claims, now=2000)
assert st["pending_muse"] is None and st["mute_until"] == 2000 + 86400

# custom options / free text always route back to the executor
claims = seed(); st = mini_state()
sentinel.process_decision_answer("mini", "Mini", st,
                                 answer(choice=0, custom=True), claims, now=2000)
assert st["pending_muse"]["assignee"] == "colleague-muse"
assert st["pending_muse"]["decision"] == "批准重启 Mini"

claims = seed(); st = mini_state()
sentinel.process_decision_answer("mini", "Mini", st,
                                 answer(text="批准重启，顺便查硬盘线"),
                                 claims, now=2000)
assert st["pending_muse"]["decision"] == "批准重启，顺便查硬盘线"


# --- third Muse (2026-12-15): escalation + decision routing ---
assert "muse-noripchan4" in sentinel.ASSIGNEES
assert "muse-noripchan4" in claim.ASSIGNEES
st = mini_state(pending_muse=None, bad_streak=99, bad_since=1)
ask = sentinel.escalation_ask("mini", "Mini", st, ["磁盘满"], now=5000)
assert ask["options"][-1] == "交给第三台 Muse 处理"
assert ask["options"][3] == "交给同事 Muse 处理"
st = mini_state()
note, notice = sentinel.process_answer("Mini", st, 4, 777, now=5000)
assert st["pending_muse"]["assignee"] == "muse-noripchan4"
assert "第三台" in notice["title"]
opts = sentinel.default_decision_options("colleague-muse")
assert len(opts) == 5 and "第三台" in opts[4] and "Muse（本机）" in opts[1]
claims = seed(); st = mini_state()
sentinel.process_decision_answer("mini", "Mini", st, answer(choice=4),
                                 claims, now=2000)
assert st["pending_muse"]["assignee"] == "muse-noripchan4"

print("ALL TESTS PASSED")
