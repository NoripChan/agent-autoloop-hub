#!/usr/bin/env python3
"""Router sentinel (R2D + Mini), one-shot, run by hub rule every 5 min.

Lives in ~/.agent-autoloop/work/router-sentinel/ -- NOT in ~/Ops, which is
rsync --delete synced hourly from GCP and would delete this file.
State: ~/.ai_ops/router_sentinel_v2_state.json
"""
import fcntl, hashlib, json, os, re, socket, subprocess, sys, time, urllib.request
from pathlib import Path

HOME = Path.home()
STATE = Path(os.environ.get("ROUTER_SENTINEL_STATE_FILE")
             or HOME / ".ai_ops/router_sentinel_v2_state.json")
CLAIMS = Path(os.environ.get("ROUTER_FAULT_CLAIMS_FILE")
              or HOME / ".ai_ops/router_fault_claims.json")
ENVF = HOME / ".ai_ops/.env"
KEYWORD = re.compile(r"error|failed|failure|denied|panic|segfault|out of memory|"
                     r"i/o error|read-only file system|no space left|authentication failure|"
                     r"USB disconnect|Remounting filesystem read-only|critical target error", re.I)
# Xiaomi cloud-component noise, filtered by component not keyword
# (governance user-approved 2026-12-16 after STUN 12-14, uaq-agent and
# PPOC/mald MQTT false alarms on 12-16; all three services also disabled
# on R2D). HARD hits below always alarm, even from a noise component,
# so this filter can never swallow a real fault.
# 2026-12-27: sysapihttpd intentionally left stopped by owner and its
# daily 03:00 restart cron removed; only its two exact TaskMonitor
# stop-failure lines are noise, other TaskMonitor failures still hit.
NOISE = re.compile(r"datacenter|callMiServer|STUN test failed|stun\.miwifi\.com|"
                   r"uaq-agent|PPOC/mald|messagingagent|PPOC/tunnelserver|filetunnel|"
                   r"TaskMonitorServer return failed\s*!|"
                   r"TaskmonitorTool cmd\(sysapihttpd\s+stop\) return failed", re.I)
HARD = re.compile(r"authentication failure|USB disconnect|read-only|"
                  r"Remounting filesystem read-only|critical target error|i/o error|"
                  r"panic|segfault|out of memory|no space left", re.I)
LOWCONF = 0.6   # Jev warning below this, single unique line: hold one round
DISK_MIN_MB = 10
ASK_AFTER_STREAK = 3      # consecutive abnormal rounds (~15 min) before a decision card
SNOOZE_SEC = 2 * 3600     # "继续观察": ask again after 2h if still bad
MUTE_SEC = 24 * 3600      # "不用管": no notices/asks for this router for 24h
# Standing public port allowlist (user decision 2026-12-22, no expiry):
# Public 22 -> Mac mini SSH; Public 2222 -> AX3600 gateway sshd (App
# key-only, restricted account, whitelist gateway). Allow only non-empty
# subsets of {22, 2222} (no duplicates) where every banner contains
# "OpenSSH". Port 21, dropbear, empty banners, or any other confirmed
# port/combination alarms; port 3000 is not probed here.
# Xiaomi telemetry/monitoring services user ordered stopped on R2D
# 2026-12-17 (items 1-17 + autostart-only group). R2D guard script
# /data/telemetry-guard/guard.sh kills them within a minute and logs to
# guard.log; sentinel cards via hub if they ever resurrect (guard log
# new lines) or are found running (guard itself dead).
# Banned list lives in guard.sh --report: sentinel SSH command must stay
# short, dropbear rejects long exec commands (2026-12-17: 1151 chars
# got "exec request failed on channel 0", sentinel reported no output).

# fail2ban was uninstalled by the user on 2026-12-25; do not check it.
# extra covers dropbear log, public IP, and telemetry guard report.
ROUTERS = {
    "r2d": dict(name="R2D", host="mi-router-r2d-22.noripchan.dpdns.org", user="root",
                key=str(HOME / ".ssh/id_rsa_r2d"), log="/data/usr/log/messages",
                disks=["/", "/data"], extra=True),
    "mini": dict(name="Mini", host="router-mini-ssh.noripchan.dpdns.org", user="admin",
                 key=str(HOME / "Ops/keys/xioami-router-mini-ssh-key/id_rsa_192.168.31.222"),
                 log="/tmp/syslog.log", disks=["/tmp"], extra=False),
}

def load_env():
    env = {}
    try:
        for ln in ENVF.read_text().splitlines():
            if "=" in ln and not ln.strip().startswith("#"):
                k, v = ln.split("=", 1); env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env

def ssh_run(r, cmd, timeout=45):
    args = ["ssh", "-p", "22", "-i", r["key"],
            "-o", "KexAlgorithms=+diffie-hellman-group14-sha1",
            "-o", "HostKeyAlgorithms=+ssh-rsa",
            "-o", "PubkeyAcceptedKeyTypes=+ssh-rsa",
            "-o", "ProxyCommand=/usr/local/bin/cloudflared access ssh --hostname %h",
            "-F", "/dev/null", "-o", "StrictHostKeyChecking=no",
            "-o", "ConnectTimeout=20", f"{r['user']}@{r['host']}", cmd]
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return p.stdout

def tail_after(lines, cursor):
    if cursor and cursor in lines:
        return lines[lines.index(cursor) + 1:]
    return [] if cursor else lines[-50:]


def is_log_hit(line):
    """Keyword hit unless Xiaomi cloud-component noise; HARD always hits."""
    return bool(KEYWORD.search(line) and (HARD.search(line) or not NOISE.search(line)))

_TS = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d|[A-Z][a-z]{2} +\d+ \d\d:\d\d:\d\d)")

def fold_hits(hits):
    """Collapse a buffered batch flush before Jev grading.

    mald flushed 47 buffered lines in one second on 2026-12-16 (21 error
    hits covering ~15h), and the sheer count pushed Jev to 0.97. Dedupe
    digit-normalised lines and cap representatives per timestamp second,
    so Jev judges content, not volume.
    """
    seen, per_ts, out = set(), {}, []
    for h in hits:
        norm = re.sub(r"\d+", "#", h)
        if norm in seen:
            continue
        m = _TS.match(h)
        ts = m.group(1) if m else ""
        if ts and per_ts.get(ts, 0) >= 3:
            continue
        seen.add(norm)
        per_ts[ts] = per_ts.get(ts, 0) + 1
        out.append(h)
    return out

def classify_log_hits(hits, g, st):
    """(problem, info) for graded log hits; g = jev_grade result or None.

    A lone low-confidence warning is held for one round (uaq-agent 0.53
    on 2026-12-16 self-cleared); a second consecutive round escalates.
    """
    folded = fold_hits(hits)
    count = f"{len(hits)} 条" + (f"（折叠后 {len(folded)} 类）" if len(folded) < len(hits) else "")
    if g is None:
        return f"日志新增 {count}异常关键词（Jev 不可用，已降级），如：{hits[0][:160]}", None
    if g[0] == "noise":
        st["lowconf_streak"] = 0
        return None, f"Jev 判噪声 {count}（置信 {g[1]:.2f}）"
    if g[0] == "warning" and g[1] < LOWCONF and len(folded) == 1:
        st["lowconf_streak"] = st.get("lowconf_streak", 0) + 1
        if st["lowconf_streak"] < 2:
            return None, f"Jev 临界警告置信 {g[1]:.2f} 单条，先观察一轮不发卡：{hits[0][:120]}"
    st["lowconf_streak"] = 0
    grade = "严重" if g[0] == "critical" else "警告"
    return f"日志异常 Jev 定级{grade}（置信 {g[1]:.2f}）{count}，如：{hits[0][:160]}", None

def jev_grade(env, hits):
    key = env.get("TYPESAFE_API_KEY", "")
    if not key:
        return None
    body = {"model": "jev-1.16.0",
            "state": {"log_lines": [h[:200] for h in hits[:20]]},
            "questions": {"grade": {"type": "choice",
                "instructions": "给路由器日志异常行定级。同秒批量出现的行可能是缓冲日志攒批刷出（实际跨数小时），按内容不按条数判断。例行云噪声、局域网一两次登录失败=噪声；"
                                "反复登录失败、服务反复报错=警告；入侵迹象、OOM、panic、磁盘耗尽、只读文件系统=严重。",
                "criteria": {"noise": "噪声，无需告警", "warning": "警告，需要提醒",
                             "critical": "严重，立即告警"}}}}
    try:
        req = urllib.request.Request("https://api.typesafe.ai/v1/systemone",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            ans = json.loads(resp.read().decode()).get("answers", {}).get("grade", {})
        return str(ans.get("choice", "warning")), float(ans.get("confidence", 0))
    except Exception:
        return None

def tg_send(env, which, text):
    token = env.get(f"TELEGRAM_BOT_TOKEN_{which.upper()}", "")
    chat = env.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        return False
    try:
        data = json.dumps({"chat_id": chat, "text": text}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
            data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception:
        return False

def sig_of(problems):
    norm = re.sub(r"\d+", "#", "|".join(sorted(problems)))
    return hashlib.sha256(norm.encode()).hexdigest()[:16]

def load_context():
    try:
        return json.loads(Path(os.environ["AGENT_AUTOLOOP_CONTEXT"]).read_text())
    except Exception:
        return {}

def load_open_cards():
    """Open cards in this run's hub context (same group/source, built before claim)."""
    return load_context().get("open", [])

def ask_title(name):
    return f"路由器故障持续未消除：{name} 要你决断"

# The three Muse instances that can take a handoff (third added
# 2026-12-15 by user order; the old two-only restriction is abolished).
# pending_muse.assignee carries one of these ids; a missing assignee
# (pre-2026-12-14 entries) means muse-outlook, the original claimant.
ASSIGNEE_ORDER = ["muse-outlook", "colleague-muse", "muse-noripchan4"]
ASSIGNEES = {"muse-outlook": "Muse（本机）", "colleague-muse": "同事 Muse",
             "muse-noripchan4": "第三台 Muse"}

def decision_title(name):
    return f"路由器故障需你决断：{name}"

def decision_transfer_title(name, assignee):
    return f"路由器故障决断已派回{ASSIGNEES.get(assignee, assignee)}：{name}"

def other_assignees(assignee):
    return [a for a in ASSIGNEE_ORDER if a != assignee]

def other_assignee(assignee):
    return other_assignees(assignee)[0]

def default_decision_options(assignee):
    """Used when the executor wrote needs-decision without --option.
    Choice order is load-bearing: process_decision_answer maps
    0=executor, 1=first other Muse, 2=snooze, 3=mute, and the second
    other Muse is appended last (choice 4) so buttons on older
    4-option cards keep their meaning."""
    others = other_assignees(assignee)
    return [f"批准并交给 {ASSIGNEES.get(assignee, assignee)} 执行",
            f"批准并改交 {ASSIGNEES[others[0]]} 执行",
            "先不执行，继续观察（2 小时后再问）",
            "不用管（24 小时不再提醒）",
            f"批准并改交 {ASSIGNEES[others[1]]} 执行"]

def load_claims():
    try:
        d = json.loads(CLAIMS.read_text())
        return d.get("claims", {}) if isinstance(d, dict) else {}
    except Exception:
        return {}

def update_claim(card, fields):
    """Merge fields into one claim entry under the same flock the claim
    script uses, so a concurrent complete is not clobbered."""
    CLAIMS.parent.mkdir(parents=True, exist_ok=True)
    with open(str(CLAIMS) + ".lock", "a+") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        try:
            try:
                data = json.loads(CLAIMS.read_text())
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            data.setdefault("claims", {})
            entry = data["claims"].setdefault(str(card), {"card": str(card)})
            entry.update(fields)
            tmp = CLAIMS.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False))
            os.chmod(tmp, 0o600)
            os.replace(tmp, CLAIMS)
            return entry
        finally:
            fcntl.flock(lockf, fcntl.LOCK_UN)

def maybe_decision_ask(key, name, st, claims, now):
    """A needs-decision claim must surface as a real hub decision card
    (panel + Telegram buttons), exactly like a Muse-inbox task.
    Sent once per claim write (marker in state); the ask key also
    dedups hub-side. Returns the ask dict or None."""
    pending = st.get("pending_muse") or {}
    claim = claims.get(str(pending.get("ask_card") or ""))
    if not claim or claim.get("status") != "needs-decision":
        return None
    if now < st.get("mute_until", 0):
        return None
    marker = f"{claim.get('card')}:{claim.get('updated_at')}"
    if st.get("decision_ask_sent") == marker:
        return None
    custom = claim.get("decision_options") or []
    options = custom or default_decision_options(claim.get("assignee"))
    recommend = claim.get("decision_recommend") if custom else 0
    if not (isinstance(recommend, int) and 0 <= recommend < len(options)):
        recommend = None
    st["decision_ask_sent"] = marker
    outcome = claim.get("outcome") or "执行者需要你决定下一步。"
    who = ASSIGNEES.get(claim.get("assignee"), claim.get("assignee") or "")
    problems = pending.get("problems") or st.get("last_problems", [])
    ask = {"title": decision_title(name),
           "text": (f"{outcome}\n\n执行者：{who}\n故障：{'；'.join(problems)}"
                    f"\n原决断卡：#{claim.get('card')}")[:4000],
           "options": options,
           "about": json.dumps(
               {"router": key, "claim_card": claim.get("card"),
                "assignee": claim.get("assignee"), "outcome": outcome[:1800],
                "options": options, "custom_options": bool(custom)},
               ensure_ascii=False)[:4000],
           "key": f"router-{key}-decision-{claim.get('card')}-{claim.get('updated_at')}"[:100]}
    if recommend is not None:
        ask["recommend"] = recommend
    return ask

def process_decision_answer(key, name, st, ans, claims, now):
    """Route the user's click on a decision card back to an executor.
    Returns (note, notice|None). The decision text is also prepended to
    pending_muse.problems, which every hook version already passes to
    its worker, so an older hook still sees the approval."""
    try:
        about = json.loads(ans.get("about") or "")
        if not isinstance(about, dict):
            about = {}
    except Exception:
        about = {}
    claim_card = str(about.get("claim_card") or "")
    claim = claims.get(claim_card, {})
    options = ans.get("options") or about.get("options") or []
    choice = ans.get("choice")
    if ans.get("text"):
        decision = str(ans["text"])
    elif isinstance(choice, int) and 0 <= choice < len(options):
        decision = str(options[choice])
    else:
        decision = "未记录具体选项"
    executor = claim.get("assignee") or about.get("assignee") or "muse-outlook"
    update_claim(claim_card, {"status": "decided",
                              "decision_choice": decision[:500],
                              "decision_card": ans.get("card"),
                              "decision_at": now, "updated_at": now})
    if not about.get("custom_options") and not ans.get("text"):
        if choice == 2:
            st["snooze_until"] = now + SNOOZE_SEC
            st["pending_muse"] = None
            st["ask_episode"] = None
            return f"已按你的决断先不执行 {name} 故障处理，继续观察 2 小时", None
        if choice == 3:
            st["mute_until"] = now + MUTE_SEC
            st["pending_muse"] = None
            return f"已按你的决断不再提醒 {name} 本次故障（24 小时）", None
        others = other_assignees(executor)
        if choice == 1:
            assignee = others[0]
        elif choice == 4:
            assignee = others[1]
        else:
            assignee = executor
    else:
        assignee = executor
    label = ASSIGNEES.get(assignee, assignee)
    outcome = claim.get("outcome") or about.get("outcome", "")
    problems = st.get("last_problems", [])
    approval = (f"用户已在决断卡 #{ans.get('card')} 批准/决定：{decision}。"
                f"原执行者反馈：{outcome}")
    st["pending_muse"] = {"ask_card": ans.get("card"), "at": now,
                          "assignee": assignee,
                          "problems": [approval] + list(problems),
                          "decision": decision, "outcome": outcome,
                          "parent_card": claim_card}
    notice = {"title": decision_transfer_title(name, assignee),
              "text": (f"你已决断：{decision}。已派回 {label} 执行，"
                       f"故障：{'；'.join(problems)}。")[:480]}
    return f"已按你的决断把 {name} 故障派回 {label} 执行：{decision}", notice

def transfer_title(name, assignee="muse-outlook"):
    if assignee == "colleague-muse":
        return f"路由器故障已转交同事 Muse 处理：{name}"
    if assignee == "muse-noripchan4":
        return f"路由器故障已转交第三台 Muse 处理：{name}"
    return f"路由器故障已转交 Muse 处理：{name}"

def resolves_for(open_cards, normal):
    """normal: {router display name: info text}. Close that router's open anomaly
    cards once a round verifies it is back to normal, so they don't hang open."""
    out = []
    for c in open_cards:
        for name, info in normal.items():
            titles = {f"路由器哨兵：{name} 异常", ask_title(name), decision_title(name),
                      transfer_title(name), transfer_title(name, "colleague-muse"),
                      transfer_title(name, "muse-noripchan4"),
                      decision_transfer_title(name, "muse-outlook"),
                      decision_transfer_title(name, "colleague-muse"),
                      decision_transfer_title(name, "muse-noripchan4")}
            if c.get("title") in titles and isinstance(c.get("card"), int):
                out.append({"card": c["card"],
                            "reason": f"{name} 已恢复正常，哨兵本轮核实：{info}"[:200]})
    return out

def escalation_ask(key, name, st, problems, now):
    """Decision card once a fault survives ASK_AFTER_STREAK rounds, once per episode."""
    if st.get("bad_streak", 0) < ASK_AFTER_STREAK or st.get("pending_muse"):
        return None
    if now < st.get("snooze_until", 0) or now < st.get("mute_until", 0):
        return None
    if st.get("ask_episode") == st.get("bad_since"):
        return None
    st["ask_episode"] = st.get("bad_since")
    mins = st["bad_streak"] * 5
    return {"title": ask_title(name),
            "text": (f"{name} 已连续 {st['bad_streak']} 轮（约 {mins} 分钟）异常未消除："
                     + "；".join(problems))[:480],
            # Colleague/third options appended last so buttons on old
            # cards keep their meaning (1=snooze, 2=mute, 3=colleague).
            "options": ["交给 Muse 处理（本机）", "继续观察（2 小时后再问）",
                        "不用管（24 小时不再提醒）", "交给同事 Muse 处理",
                        "交给第三台 Muse 处理"],
            "recommend": 0,
            "about": f"router={key} episode={st.get('bad_since')} problems={'；'.join(problems)}"[:480],
            "key": f"router-{key}-persistent"}

def process_answer(name, st, choice, card, now):
    """Apply the user's decision on an escalation card. Returns (note, notice|None).

    choice: 0 = hand to this Muse (muse-outlook), 1 = snooze, 2 = mute,
    3 = colleague Muse, 4 = third Muse (muse-noripchan4, added
    2026-12-15). Each Muse's hook only claims tasks whose assignee
    matches itself, and the shared claim lock (router_fault_claim.py on
    oracle-new) prevents double-claiming.
    """
    if choice in (0, 3, 4):
        assignee = {0: "muse-outlook", 3: "colleague-muse",
                    4: "muse-noripchan4"}[choice]
        label = ASSIGNEES[assignee]
        st["pending_muse"] = {"ask_card": card, "at": now, "assignee": assignee,
                              "problems": st.get("last_problems", [])}
        notice = {"title": transfer_title(name, assignee),
                  "text": (f"你已决断交给{label}处理。故障：{'；'.join(st.get('last_problems', []))}。"
                           f"{label}每 5 分钟用零 token 钩子领一次任务，处理完会消掉这张卡和故障卡。")[:480]}
        return f"已按你的决断把 {name} 故障转交{label}处理", notice
    if choice == 1:
        st["snooze_until"] = now + SNOOZE_SEC
        st["ask_episode"] = None
        return f"已按你的决断继续观察 {name}，2 小时后还没消除再问", None
    st["mute_until"] = now + MUTE_SEC
    st["pending_muse"] = None
    return f"已按你的决断不再提醒 {name} 本次故障（24 小时）", None

def parse_telemetry(sec, st):
    """Problems if stopped Xiaomi telemetry services resurrect on R2D.

    sec BANNED: one running banned process name per line.
    sec GUARDLOG: tail of /data/telemetry-guard/guard.log. First sight
    only sets the cursor (baseline, no card for history); new guard
    action lines after that mean something was pulled back up and the
    guard had to kill/remove it again.
    """
    problems = []
    banned = sorted({ln.strip() for ln in sec.get("BANNED", []) if ln.strip()})
    if banned:
        problems.append("小米监控服务正在运行（应已停用，guard 可能已失效）："
                        + "、".join(banned))
    glines = [ln for ln in sec.get("GUARDLOG", []) if ln.strip()]
    if "guard_last_line" not in st:
        st["guard_last_line"] = glines[-1] if glines else ""
    else:
        gnew = tail_after(glines, st["guard_last_line"])
        if glines:
            st["guard_last_line"] = glines[-1]
        actions = [ln for ln in gnew
                   if re.search(r"killed|removed autostart|uci .*enabled|removed banned cron", ln)]
        if actions:
            problems.append(f"小米监控服务被自动拉起，guard 已拦截 {len(actions)} 次，"
                            f"如：{actions[0][-140:]}")
    return problems


def telemetry_notice(problems):
    """Distinct hub notice for telemetry resurrection, bypassing mute.

    User ordered 2026-12-17: if stopped Xiaomi services are pulled back
    up, card via hub -- even if R2D generic alerts are muted 24h by an
    earlier decision card, and with its own title so hub dedupe against
    a generic R2D card cannot swallow it.
    """
    hits = [x for x in problems if x.startswith("小米监控服务")]
    if not hits:
        return None
    return {"title": "路由器哨兵：R2D 小米监控服务被拉起",
            "text": "；".join(hits)[:480]}


def check_router(key, r, st, env):
    problems, info = [], []
    disks = " ".join(r["disks"])
    extra = ""
    if r["extra"]:
        extra = ("echo ---DROPLOG---; tail -n 100 /data/usr/log/dropbear.log 2>/dev/null; "
                 "echo ---PUBIP---; curl -s -m 8 http://ip.3322.net; echo; "
                 "/data/telemetry-guard/guard.sh --report")
    # mini flashless since 2026-12-17: no USB disk, cf-probe retired,
    # so no /opt or probe checks for mini.
    cmd = (f"echo ---UPTIME---; cat /proc/uptime; echo ---DF---; df -m {disks} 2>/dev/null; "
           f"echo ---LOG---; tail -n 300 {r['log']} 2>/dev/null; {extra}")
    try:
        out = ssh_run(r, cmd)
    except Exception as e:
        return [f"连接失败（{type(e).__name__}）"], info, None
    if "---UPTIME---" not in out:
        return ["连接失败（无输出）"], info, None
    sec, cur = {}, None
    for ln in out.splitlines():
        m = re.match(r"---(\w+)---", ln)
        if m:
            cur = m.group(1); sec[cur] = []
        elif cur:
            sec[cur].append(ln)
    try:
        up = float(sec["UPTIME"][0].split()[0])
        if st.get("uptime") and up < st["uptime"] - 60:
            problems.append(f"路由器重启过（uptime 回退到 {up/3600:.1f} 小时）")
        st["uptime"] = up
        info.append(f"uptime {up/86400:.1f}天")
    except Exception:
        pass
    for ln in sec.get("DF", [])[1:]:
        parts = ln.split()
        if len(parts) >= 6 and parts[3].isdigit():
            free, mount = int(parts[3]), parts[5]
            info.append(f"{mount} 余 {free}MB")
            if free < DISK_MIN_MB:
                problems.append(f"磁盘 {mount} 只剩 {free}MB")
    lines = [l for l in sec.get("LOG", []) if l.strip()]
    new = tail_after(lines, st.get("last_line", ""))
    if lines:
        st["last_line"] = lines[-1]
    hits = [l for l in new if is_log_hit(l)]
    if hits:
        problem, note = classify_log_hits(hits, jev_grade(env, fold_hits(hits)), st)
        if problem:
            problems.append(problem)
        if note:
            info.append(note)
    else:
        st["lowconf_streak"] = 0
    pubip = None
    if r["extra"]:
        dlines = [l for l in sec.get("DROPLOG", []) if l.strip()]
        dnew = tail_after(dlines, st.get("drop_last_line", ""))
        if dlines:
            st["drop_last_line"] = dlines[-1]
        for l in dnew:
            m = re.search(r"auth succeeded.*from (\d+\.\d+\.\d+\.\d+)", l)
            if m and not m.group(1).startswith(("192.168.", "127.", "10.", "172.")):
                problems.append(f"公网 IP {m.group(1)} SSH 登录成功")
        for l in sec.get("PUBIP", []):
            if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", l.strip()):
                pubip = l.strip()
    if key == "r2d":
        problems.extend(parse_telemetry(sec, st))
    return problems, info, pubip


PROBE_RETEST_DELAY = 15   # seconds between first hit and each retest
PROBE_RETESTS = 2         # retests after a first hit; any retest hit confirms
BANNER_RETRY_DELAY = 1    # seconds before retrying an empty banner

def probe_port(ip, port, timeout=4):
    """TCP connect + grab service banner. Returns (open, banner)."""
    s = socket.socket(); s.settimeout(timeout)
    try:
        s.connect((ip, port))
    except OSError:
        s.close(); return False, ""
    banner = ""
    try:
        s.settimeout(3)
        data = s.recv(200)
        banner = "".join(c for c in data.decode("ascii", "ignore")
                         if 32 <= ord(c) < 127).strip()[:80]
    except OSError:
        pass
    finally:
        s.close()
    return True, banner

def confirm_open_ports(ip, ports=(22, 21)):
    """Probe ports; a first hit must survive a retest before it counts.

    Returns (confirmed, transient): lists of (port, banner). Transient =
    connected once but closed on every retest (momentary NAT/UPnP blip).
    A confirmed port with an empty banner gets one extra banner probe
    before it is judged (2026-12-29: Mac sshd banner read timed out on
    both probes, empty banner broke the allowlist match -> false alarm).
    """
    confirmed, transient = [], []
    for port in ports:
        open_, banner = probe_port(ip, port)
        if not open_:
            continue
        hit = False
        for _ in range(PROBE_RETESTS):
            time.sleep(PROBE_RETEST_DELAY)
            again, banner2 = probe_port(ip, port)
            if again:
                hit = True
                banner = banner2 or banner
                break
        if hit and not banner:
            time.sleep(BANNER_RETRY_DELAY)
            again, banner2 = probe_port(ip, port)
            if again:
                banner = banner2
        (confirmed if hit else transient).append((port, banner))
    return confirmed, transient

def public_ports_allowed(confirmed):
    """Standing allowlist: non-empty subset of {22, 2222}, all OpenSSH."""
    if not confirmed:
        return False
    seen = set()
    for port, banner in confirmed:
        if port not in (22, 2222) or port in seen:
            return False
        if not isinstance(banner, str) or "OpenSSH" not in banner:
            return False
        seen.add(port)
    return True

public_ssh22_allowed = public_ports_allowed

def main():
    env = load_env()
    try:
        state = json.loads(STATE.read_text())
    except Exception:
        state = {}
    notices, summaries, normal, asks, answer_notes = [], [], {}, [], []
    now = int(time.time())
    claims = load_claims()
    for ans in load_context().get("answers", []):
        for key, r in ROUTERS.items():
            if ans.get("title") == decision_title(r["name"]):
                note, notice = process_decision_answer(
                    key, r["name"], state.setdefault(key, {}), ans, claims, now)
                answer_notes.append(note)
                if notice:
                    notices.append(notice)
            elif ans.get("title") == ask_title(r["name"]):
                note, notice = process_answer(r["name"], state.setdefault(key, {}),
                                              ans.get("choice"), ans.get("card"), now)
                answer_notes.append(note)
                if notice:
                    notices.append(notice)
    for key, r in ROUTERS.items():
        st = state.setdefault(key, {})
        problems, info, pubip = check_router(key, r, st, env)
        if key == "r2d":
            if pubip:
                confirmed, transient = confirm_open_ports(pubip, ports=(22, 21, 2222))
                if transient:
                    t_desc = "、".join(
                        f"{p}({b or '无banner'})" for p, b in transient)
                    st["last_transient_probe"] = {
                        "at": now, "ip": pubip,
                        "ports": [{"port": p, "banner": b}
                                  for p, b in transient]}
                    info.append(f"公网出口 {pubip} 偶发探测命中未复现：{t_desc}（暂不报警）")
                if confirmed and public_ports_allowed(confirmed):
                    open_ports = sorted(p for p, _ in confirmed)
                    port_labels = []
                    for p in open_ports:
                        if p == 22:
                            port_labels.append("22(Mac mini SSH)")
                        elif p == 2222:
                            port_labels.append("2222(AX3600 App 密钥专用 SSH)")
                    info.append(
                        f"公网出口 {pubip} 开放 {'、'.join(port_labels)}，"
                        f"均返回 OpenSSH，属常设白名单内（用户 2026-12-22 决定）")
                elif confirmed:
                    c_desc = "、".join(
                        f"{p}({b or '空banner'})" for p, b in confirmed)
                    hints = []
                    if any(isinstance(b, str) and "dropbear" in b.lower()
                           for _, b in confirmed):
                        hints.append("含 dropbear 疑似路由器被映射")
                    if any(p == 21 for p, _ in confirmed):
                        hints.append("含 21(FTP)")
                    if any(isinstance(b, str) and "OpenSSH" in b
                           for _, b in confirmed):
                        hints.append("含 OpenSSH 但端口组合不在白名单内")
                    hint_text = f"（{'；'.join(hints)}）" if hints else ""
                    problems.append(
                        f"家庭公网出口 {pubip} 异常开放端口：{c_desc}{hint_text}")
                elif not transient:
                    info.append(f"公网出口 {pubip}，22/21/2222 关闭")
            else:
                info.append("公网出口 IP 取不到，探针降级")
        sig = sig_of(problems) if problems else ""
        if problems:
            st["bad_streak"] = st.get("bad_streak", 0) + 1
            if st["bad_streak"] == 1 or not st.get("bad_since"):
                st["bad_since"] = now
            st["last_problems"] = problems
            summaries.append(f"{r['name']} 异常：{'；'.join(problems)}")
            tnotice = telemetry_notice(problems) if key == "r2d" else None
            if tnotice:
                notices.append(tnotice)
                if st.get("tg_sig") != sig:
                    if tg_send(env, key, f"⚠️ 路由器哨兵 {r['name']} 小米监控服务被拉起\n"
                               + "\n".join(problems)):
                        st["tg_sig"] = sig
            if now >= st.get("mute_until", 0):
                if st.get("tg_sig") != sig:
                    if tg_send(env, key, f"⚠️ 路由器哨兵 {r['name']} 异常\n" + "\n".join(problems)):
                        st["tg_sig"] = sig
                notices.append({"title": f"路由器哨兵：{r['name']} 异常",
                                "text": "；".join(problems)[:480]})
                ask = escalation_ask(key, r["name"], st, problems, now)
                if ask:
                    asks.append(ask)
                dask = maybe_decision_ask(key, r["name"], st, claims, now)
                if dask:
                    asks.append(dask)
        else:
            st["bad_streak"] = 0
            st["bad_since"] = None
            st["ask_episode"] = None
            st["pending_muse"] = None
            st["decision_ask_sent"] = None
            st["last_problems"] = []
            normal[r["name"]] = "，".join(info)
            summaries.append(f"{r['name']} 正常（{'，'.join(info)}）")
            if st.get("tg_sig"):
                tg_send(env, key, f"✅ 路由器哨兵 {r['name']} 已恢复正常")
                st["tg_sig"] = ""
    STATE.write_text(json.dumps(state, ensure_ascii=False))
    os.chmod(STATE, 0o600)
    resolves = resolves_for(load_open_cards(), normal)
    receipt = {}
    if notices:
        receipt["notice"] = notices
    if asks:
        receipt["ask"] = asks
    if resolves:
        receipt["resolve"] = resolves
    if answer_notes:
        print("做完了：" + "；".join(answer_notes + summaries))
    elif notices:
        print("做完了：路由器哨兵发现异常，" + "；".join(summaries))
    elif resolves:
        print("做完了：路由器哨兵正常，" + "；".join(summaries) + f"；已自动消卡 {len(resolves)} 张")
    else:
        print("做完了：路由器哨兵正常，" + "；".join(summaries))
    if receipt:
        print("```agent-autoloop")
        print(json.dumps(receipt, ensure_ascii=False))
        print("```")
    return 0

if __name__ == "__main__":
    sys.exit(main())
