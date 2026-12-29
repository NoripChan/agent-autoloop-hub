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


# --- noise governance 2026-12-16: component filter, batch fold, low-conf hold ---
# Three real false alarms must not hit; same-day true positives must.
assert not sentinel.is_log_hit(
    "2026-12-14T16:30:57+08:00 (none) PPOC/tunnelserver[1068]: STUN test failed")
assert not sentinel.is_log_hit(
    "2026-12-16T18:26:34+08:00 (none) /usr/sbin/uaq-agent: ctask_update_cb(369): "
    "get top-urls to popen failed or download empty task")
assert not sentinel.is_log_hit(
    "2026-12-16T19:37:51+08:00 (none) PPOC/mald[1068]: [MQTT ERROR 1797366287 "
    "/ma_mqtt_client.c:512]: Broker disconnected: The connection was lost.")
assert not sentinel.is_log_hit(
    "2026-12-16T19:37:51+08:00 (none) PPOC/mald[1068]: [MQTT ERROR 1797413555 "
    "/ma_get_server_config_task.c:56]: Unable to request server config: "
    "Failed connect to api.miwifi.com:80")
# sysapihttpd intentionally stopped 2026-12-27: its two exact
# TaskMonitor stop-failure lines are noise, other services still hit.
assert not sentinel.is_log_hit(
    "2026-12-27T03:00:01+08:00 (none) TaskMonitor[Tool]: [28184]: "
    "TaskMonitorServer return failed !")
assert not sentinel.is_log_hit(
    "2026-12-27T03:00:01+08:00 (none) TaskMonitor[Tool]: [28184]: "
    "TaskmonitorTool cmd(sysapihttpd  stop) return failed!!")
assert sentinel.is_log_hit(
    "2026-12-27T03:00:01+08:00 (none) TaskMonitor[Tool]: [28184]: "
    "TaskmonitorTool cmd(smbd stop) return failed!!")
for hard in ("dropbear[1]: authentication failure for root",
             "kernel: USB disconnect, device number 2",
             "EXT4-fs (loop0): Remounting filesystem read-only",
             "kernel: critical target error, sector 1409256",
             "kernel: Buffer I/O error on dev sda1",
             # HARD wins even inside a noise component line
             "PPOC/mald[1068]: authentication failure error"):
    assert sentinel.is_log_hit(hard), hard

# Buffered batch flush: 21 mald-style lines, one timestamp, folds small.
batch = []
for i in range(7):
    batch.append(f"2026-12-16T19:37:51+08:00 (none) svc: Broker disconnected {1000+i} error")
    batch.append(f"2026-12-16T19:37:51+08:00 (none) svc: VAS config saved error {2000+i}")
    batch.append(f"2026-12-16T19:37:51+08:00 (none) svc: connection lost error {3000+i}")
folded = sentinel.fold_hits(batch)
assert len(batch) == 21 and len(folded) <= 3, folded
# Distinct timestamps are not capped away.
modes = ["alpha", "bravo", "charlie", "delta", "echo",
         "foxtrot", "golf", "hotel", "india", "juliet"]
spread = [f"2026-12-16T19:{m:02d}:00+08:00 (none) svc: {modes[m]} failure"
          for m in range(10)]
assert len(sentinel.fold_hits(spread)) == 10

# Low-confidence single warning: held one round, escalates on repeat.
st = {}
prob, note = sentinel.classify_log_hits(["x failed"], ("warning", 0.53), st)
assert prob is None and note and st["lowconf_streak"] == 1
prob, note = sentinel.classify_log_hits(["x failed again"], ("warning", 0.53), st)
assert prob and st["lowconf_streak"] == 0
# Critical never held; noise and degraded paths unchanged.
prob, _ = sentinel.classify_log_hits(["x failed"], ("critical", 0.4), {})
assert prob
prob, note = sentinel.classify_log_hits(["x failed"], ("noise", 0.97), {})
assert prob is None and note
prob, _ = sentinel.classify_log_hits(["x failed"], None, {})
assert prob and "降级" in prob
# Batch problem text reports folded count.
prob, _ = sentinel.classify_log_hits(batch, ("warning", 0.97), {})
assert "21 条" in prob and "折叠后" in prob, prob
print("noise governance tests ok")


# --- telemetry guard monitor: baseline, resurrection, running banned ---
st = {}
assert sentinel.parse_telemetry({"GUARDLOG": ["2026-12-17 23:00:00 killed datacenter (111)"],
                                 "BANNED": []}, st) == [], st
assert st["guard_last_line"].endswith("(111)")
probs = sentinel.parse_telemetry(
    {"GUARDLOG": ["2026-12-17 23:00:00 killed datacenter (111)",
                  "2026-12-18 08:00:01 killed himan (222)",
                  "2026-12-18 08:00:01 removed autostart link S80himan.sh"],
     "BANNED": []}, st)
assert len(probs) == 1 and "被自动拉起" in probs[0] and "2 次" in probs[0], probs
# same lines again: cursor moved, no repeat card
assert sentinel.parse_telemetry(
    {"GUARDLOG": ["2026-12-18 08:00:01 removed autostart link S80himan.sh"],
     "BANNED": []}, st) == []
probs = sentinel.parse_telemetry({"GUARDLOG": [], "BANNED": ["datacenter", "himan", "datacenter"]}, st)
assert len(probs) == 1 and "正在运行" in probs[0] and "datacenter" in probs[0], probs
print("telemetry guard tests OK")

tn = sentinel.telemetry_notice(["小米监控服务被自动拉起，guard 已拦截 2 次", "其他问题"])
assert tn and tn["title"].endswith("小米监控服务被拉起") and "其他问题" not in tn["text"], tn
assert sentinel.telemetry_notice(["连接失败（无输出）"]) is None
print("telemetry notice tests OK")


# --- standing public port allowlist (user decision 2026-12-22, no expiry) ---
assert sentinel.public_ports_allowed([(22, "SSH-2.0-OpenSSH_9.9")]) is True
assert sentinel.public_ports_allowed([(2222, "SSH-2.0-OpenSSH_9.9")]) is True
assert sentinel.public_ports_allowed([(22, "SSH-2.0-OpenSSH_9.9"), (2222, "SSH-2.0-OpenSSH_9.8")]) is True
assert sentinel.public_ports_allowed([(22, "SSH-2.0-dropbear_2022.83")]) is False
assert sentinel.public_ports_allowed([(2222, "SSH-2.0-dropbear_2022.83")]) is False
assert sentinel.public_ports_allowed([(22, "SSH-2.0-OpenSSH_9.9"), (21, "220 FTP")]) is False
assert sentinel.public_ports_allowed([(2222, "SSH-2.0-OpenSSH_9.9"), (21, "220 FTP")]) is False
assert sentinel.public_ports_allowed([(21, "220 FTP")]) is False
assert sentinel.public_ports_allowed([]) is False
assert sentinel.public_ports_allowed([(2222, "")]) is False
assert sentinel.public_ports_allowed([(22, "SSH-2.0-OpenSSH_9.9"), (22, "SSH-2.0-OpenSSH_9.9")]) is False
assert sentinel.public_ssh22_allowed is sentinel.public_ports_allowed
assert sentinel.public_ssh22_allowed([(22, "SSH-2.0-OpenSSH_9.9")]) is True
assert sentinel.public_ssh22_allowed([(2222, "SSH-2.0-OpenSSH_9.9")]) is True
assert not hasattr(sentinel, "DMZ_ALLOW_UNTIL")
print("standing public port allowlist tests OK")


# --- fail2ban removed 2026-12-25 (user uninstalled it on R2D):
# no F2B section must not alarm; DROPLOG/PUBIP/guard checks survive ---
_orig_ssh_run = sentinel.ssh_run
try:
    captured = {}

    def _mock_ssh_lan(r, cmd, *args, **kwargs):
        captured["cmd"] = cmd
        return (
            "---UPTIME---\n"
            "100000.0 90000.0\n"
            "---DF---\n"
            "Filesystem 1K-blocks Used Available Use% Mounted on\n"
            "/dev/sda1 1000 100 900 10% /data\n"
            "---LOG---\n"
            "kernel: harmless informational line\n"
            "---DROPLOG---\n"
            "auth succeeded for root from 192.168.31.5:1234\n"
            "---PUBIP---\n"
            "1.2.3.4\n"
            "---BANNED---\n"
            "---GUARDLOG---\n"
        )

    sentinel.ssh_run = _mock_ssh_lan
    problems, info, pubip = sentinel.check_router("r2d", sentinel.ROUTERS["r2d"], {}, {})
    assert problems == [], f"expected no problems, got: {problems}"
    assert pubip == "1.2.3.4", f"expected pubip 1.2.3.4, got: {pubip}"
    cmd = captured["cmd"]
    assert "---DROPLOG---" in cmd, f"missing ---DROPLOG--- in cmd: {cmd}"
    assert "---PUBIP---" in cmd, f"missing ---PUBIP--- in cmd: {cmd}"
    assert "telemetry-guard/guard.sh --report" in cmd, f"missing guard.sh --report in cmd: {cmd}"
    assert "fail2ban" not in cmd, f"unexpected fail2ban in cmd: {cmd}"
    assert "F2B" not in cmd, f"unexpected F2B in cmd: {cmd}"
    assert "f2b" not in cmd, f"unexpected f2b in cmd: {cmd}"

    def _mock_ssh_public(r, cmd, *args, **kwargs):
        return (
            "---UPTIME---\n"
            "100000.0 90000.0\n"
            "---DF---\n"
            "Filesystem 1K-blocks Used Available Use% Mounted on\n"
            "/dev/sda1 1000 100 900 10% /data\n"
            "---LOG---\n"
            "kernel: harmless informational line\n"
            "---DROPLOG---\n"
            "auth succeeded for root from 8.8.8.8:1234\n"
            "---PUBIP---\n"
            "1.2.3.4\n"
            "---BANNED---\n"
            "---GUARDLOG---\n"
        )

    sentinel.ssh_run = _mock_ssh_public
    problems, info, pubip = sentinel.check_router("r2d", sentinel.ROUTERS["r2d"], {}, {})
    assert len(problems) == 1, f"expected 1 problem, got: {problems}"
    assert "8.8.8.8" in problems[0] and "SSH 登录成功" in problems[0], f"unexpected problem: {problems[0]}"
finally:
    sentinel.ssh_run = _orig_ssh_run

# Empty-banner reread (Dot-written 2026-12-29, adapted to this file's
# importlib-loaded `sentinel` module): a confirmed port whose banner
# reads empty gets one extra probe before judging; still-empty,
# dropbear, or port 21 must still alarm. No real network or waiting.
from unittest.mock import patch, call

SSH = "SSH-2.0-OpenSSH_9.6"
DROPBEAR = "SSH-2.0-dropbear_2024.85"
RETEST = sentinel.PROBE_RETEST_DELAY
RETRY = sentinel.BANNER_RETRY_DELAY


def check_banner_retry(port, replies, expected_banner, allowed, sleeps):
    with patch.object(sentinel, "probe_port", side_effect=replies) as probe, \
            patch.object(sentinel.time, "sleep") as sleep:
        confirmed, transient = sentinel.confirm_open_ports("192.0.2.1", ports=(port,))
    assert confirmed == [(port, expected_banner)], confirmed
    assert transient == [], transient
    assert sentinel.public_ports_allowed(confirmed) is allowed
    assert probe.call_count == len(replies)
    assert probe.call_args_list == [call("192.0.2.1", port)] * len(replies)
    assert [args[0] for args, kwargs in sleep.call_args_list] == sleeps


# 1. Empty banner recovered by the extra read.
check_banner_retry(22, [(True, ""), (True, ""), (True, SSH)], SSH, True, [RETEST, RETRY])
# 2. Extra read still empty; must alert.
check_banner_retry(22, [(True, ""), (True, ""), (True, "")], "", False, [RETEST, RETRY])
# 3. Normal banner; no extra probe or sleep.
check_banner_retry(22, [(True, SSH), (True, SSH)], SSH, True, [RETEST])
# 4. First banner valid, retest empty; retain original.
check_banner_retry(22, [(True, SSH), (True, "")], SSH, True, [RETEST])
# 5. Extra read reveals dropbear; must alert.
check_banner_retry(2222, [(True, ""), (True, ""), (True, DROPBEAR)], DROPBEAR, False, [RETEST, RETRY])
# 6. Port 21 is forbidden even with an OpenSSH banner.
check_banner_retry(21, [(True, ""), (True, ""), (True, SSH)], SSH, False, [RETEST, RETRY])
# 7. Extra connection fails; keep confirmed empty and alert.
check_banner_retry(22, [(True, ""), (True, ""), (False, "")], "", False, [RETEST, RETRY])

# 8. Reproduce the 2026-12-29 three-port incident.
replies = [
    (True, ""), (True, ""), (True, SSH),   # 22: retry recovers banner
    (True, ""), (False, ""), (False, ""),  # 21: transient
    (True, SSH), (True, SSH),              # 2222
]
with patch.object(sentinel, "probe_port", side_effect=replies) as probe, \
        patch.object(sentinel.time, "sleep") as sleep:
    confirmed, transient = sentinel.confirm_open_ports("192.0.2.1", ports=(22, 21, 2222))
assert confirmed == [(22, SSH), (2222, SSH)], confirmed
assert transient == [(21, "")], transient
assert sentinel.public_ports_allowed(confirmed)
assert probe.call_count == len(replies)
assert [args[0] for args, kwargs in sleep.call_args_list] == [RETEST, RETRY, RETEST, RETEST, RETEST]

# 9. Closed port: no retest or banner retry.
with patch.object(sentinel, "probe_port", return_value=(False, "")) as probe, \
        patch.object(sentinel.time, "sleep") as sleep:
    confirmed, transient = sentinel.confirm_open_ports("192.0.2.1", ports=(22,))
assert confirmed == [] and transient == []
assert not sentinel.public_ports_allowed(confirmed)
assert probe.call_count == 1
sleep.assert_not_called()

print("banner retry tests OK")
print("fail2ban removal tests OK")
