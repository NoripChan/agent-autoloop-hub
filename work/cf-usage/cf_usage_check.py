#!/usr/bin/env python3
"""Cloudflare Workers/Pages Functions 用量检查：超阈值才发卡。零 token。

部署位置：oracle-v2ray ~/.agent-autoloop/work/cf-usage/cf_usage_check.py
源文件：云电脑派活 skill scripts/hub/cf_usage_check.py，
        并同步进 GitHub NoripChan/agent-autoloop-hub 的 work/cf-usage/。
中台规则「Cloudflare用量告警」每 30 分钟跑一次（Asia/Shanghai 的 :07/:37）。

口径：免费版 Workers 每日 100,000 次请求，按 UTC 日重置
（北京时间每天 08:00）。查当日 UTC 全账号总量并按 Worker 拆分，
总量超过 90,000 时发一张通知卡，同一 UTC 日只发一次（state.json 去重）。
查询失败同样每天最多发一张故障卡；token 未配置时静默等待，不发卡。

凭证：同目录 cf_token.env（600，内容 CF_API_TOKEN=...），
token 只需 Account Analytics: Read 权限，由用户在 Cloudflare 后台创建
并自行写入该文件，不进聊天、不进仓库。
测试：CF_USAGE_FIXTURE=<json 文件> 用夹具数据代替 API；
      CF_USAGE_FORCE=1 强制发一张标注为测试的通知卡。
"""
import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

ACCOUNT_ID = "772660d6b4ed588f7804204d576efc23"
THRESHOLD = int(os.environ.get("CF_USAGE_THRESHOLD", "90000"))
LIMIT = 100000
HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(HERE, "cf_token.env")
STATE_FILE = os.path.join(HERE, "state.json")


def load_token():
    tok = os.environ.get("CF_API_TOKEN", "").strip()
    if tok:
        return tok
    try:
        for line in open(TOKEN_FILE):
            line = line.strip()
            if line.startswith("CF_API_TOKEN="):
                return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return ""


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def fetch_rows(today):
    fixture = os.environ.get("CF_USAGE_FIXTURE")
    if fixture:
        return json.load(open(fixture))
    token = load_token()
    if not token:
        return None  # 未配置，静默等待
    query = (
        'query { viewer { accounts(filter:{accountTag:"%s"}) { '
        'workersInvocationsAdaptive(limit:1000, filter:{date_geq:"%s",'
        'date_leq:"%s"}) { dimensions { scriptName } '
        'sum { requests errors } } } } }' % (ACCOUNT_ID, today, today)
    )
    req = urllib.request.Request(
        "https://api.cloudflare.com/client/v4/graphql",
        data=json.dumps({"query": query}).encode(),
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.load(resp)
    if body.get("errors"):
        raise RuntimeError(str(body["errors"])[:300])
    return body["data"]["viewer"]["accounts"][0]["workersInvocationsAdaptive"]


def emit_notice(title, text, key):
    print("```agent-autoloop")
    print(json.dumps({"notice": [{"title": title, "text": text, "key": key}]},
                     ensure_ascii=False))
    print("```")


def main():
    now_utc = datetime.now(timezone.utc)
    today = now_utc.strftime("%Y-%m-%d")
    state = load_state()

    if os.environ.get("CF_USAGE_FORCE") == "1":
        print("做完了：Cloudflare 用量告警手动测试通知（非真实超限）")
        emit_notice("Cloudflare 用量告警（测试）",
                    "手动强制测试通知，验证发卡路径，非真实用量超限。",
                    f"cf-workers-usage-test-{today}")
        return

    try:
        rows = fetch_rows(today)
    except Exception as e:  # 网络/权限/接口异常：每天最多报一次
        print(f"做完了：Cloudflare 用量查询失败：{e}")
        if state.get("failure_alerted") != today:
            state["failure_alerted"] = today
            save_state(state)
            emit_notice(
                "Cloudflare 用量检查失败",
                f"用量查询失败，今日无法监控 9 万告警线。\n错误：{e}\n"
                "请检查 cf_token.env 里的 token 是否有效"
                "（需 Account Analytics: Read 权限）。",
                f"cf-workers-usage-failure-{today}",
            )
        return

    if rows is None:
        print("做完了：Cloudflare 用量检查等待 token 配置"
              "（cf_token.env 未就绪，未告警）")
        return

    breakdown = sorted(
        ((r["dimensions"]["scriptName"], r["sum"]["requests"]) for r in rows),
        key=lambda x: -x[1],
    )
    total = sum(n for _name, n in breakdown)
    summary = "、".join(f"{name} {n:,}" for name, n in breakdown) or "无请求"

    if total <= THRESHOLD:
        print(f"做完了：Cloudflare Workers 今日用量 {total:,}/{LIMIT:,}，"
              f"未超 {THRESHOLD:,} 告警线（{summary}）")
        return

    print(f"做完了：Cloudflare Workers 今日用量 {total:,}/{LIMIT:,}，"
          f"已超 {THRESHOLD:,} 告警线（{summary}）")
    if state.get("alerted") == today:
        return  # 今天已发过卡，不重复打扰
    state["alerted"] = today
    save_state(state)
    reset_cst = (now_utc + timedelta(days=1)).strftime("%m-%d") + " 08:00"
    lines = "\n".join(f"- {name}：{n:,} 次" for name, n in breakdown)
    emit_notice(
        "Cloudflare Workers 用量超 9 万告警",
        f"今日（UTC {today}）全账号已用 {total:,} / {LIMIT:,} 次，"
        f"只剩 {max(LIMIT - total, 0):,} 次，北京时间 {reset_cst} 重置。\n\n"
        f"{lines}\n\n"
        "撞满 10 万后当天剩余请求会被拒，cloud-mail 与服务器监控也会受影响。",
        f"cf-workers-usage-{today}",
    )


if __name__ == "__main__":
    main()
