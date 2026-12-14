#!/usr/bin/env python3
"""JEV judge wrapper for agent-autoloop — DRAFT, for v2ray only, not cloud.

Why a wrapper, not cli.py: /home/ubuntu/typesafe-ai/cli.py prints a Rich
panel/table for humans, not JSON, so a hub worker cannot parse it reliably.
This wrapper calls the TypeSafe SDK directly (same primitives cli.py uses:
Noul / Choice / Score, same field names: nouls[].noul,
choices[].choice/.confidence/.probabilities, scores[].score/.confidence)
and prints a hub receipt: one summary line, then a ```agent-autoloop
JSON block, exactly like examples/recipes/website-watch/check.ts.

Run it ONLY on Oracle v2ray, with its venv python:
  /home/ubuntu/typesafe-ai/.venv/bin/python jev_judge.py
    --context <AGENT_AUTOLOOP_CONTEXT file>   # or --state <json/text>
    --score 'instruction::level0,level1,level2'
    [--choice 'instruction::opt1,opt2'] [--noul 'question?']
    --threshold 2.0 --subject <subject>

Rules example (command agent, worker v2ray, parallel 1 per subject):
  "jev-judge": { "name": "JEV 评分", "worker": "v2ray", "use": "command",
    "command": ["/home/ubuntu/typesafe-ai/.venv/bin/python", "{cwd}/jev_judge.py",
                "--context", "{context}",
                "--score", "这条告警有多严重::正常,值得注意,严重,紧急",
                "--threshold", "2.0", "--subject", "aws"] }

Cost guard: call it only on state change, never every minute. One call =
one System One call. The score scale must be verified with ONE harmless
test call on v2ray before any production threshold is set; the sentinel's
2.0 line was on its own 0-3 scale and is NOT assumed to transfer here.
Credentials: the wrapper loads /home/ubuntu/typesafe-ai/.env only if it
exists and never prints env values or the score input's secrets. Do not
copy this file or any .env to the cloud computer.
"""
import argparse
import hashlib
import json
import os
import sys

def load_state(args):
    if args.state:
        text = args.state
        try:
            return json.loads(text) if text.strip().startswith(("{", "[")) else text
        except Exception:
            return text
    with open(args.context, encoding="utf-8") as f:
        ctx = json.load(f)
    return {
        "events": [{"id": e.get("id"), "type": e.get("type"), "subject": e.get("subject"),
                    "summary": e.get("summary")} for e in ctx.get("events", [])],
        "open_cards": [{"title": c.get("title"), "text": c.get("text")} for c in ctx.get("open", [])],
    }

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--context", default=os.environ.get("AGENT_AUTOLOOP_CONTEXT", ""))
    ap.add_argument("--state", default="")
    ap.add_argument("--score", action="append", default=[])
    ap.add_argument("--choice", action="append", default=[])
    ap.add_argument("--noul", action="append", default=[])
    ap.add_argument("--threshold", type=float, required=True)
    ap.add_argument("--subject", default="")
    args = ap.parse_args()
    if not args.score and not args.choice and not args.noul:
        print("JEV 评分：没有给任何问题，无法评分。", file=sys.stderr)
        return 2
    # Env: prefer the process environment; fall back to the v2ray toolkit .env.
    env_path = "/home/ubuntu/typesafe-ai/.env"
    if os.path.exists(env_path):
        try:
            from dotenv import load_dotenv
            load_dotenv(env_path)
        except Exception:
            pass
    from typesafe_sdk import TypeSafeClient, Noul, Choice, Score
    questions = {}
    for i, q in enumerate(args.noul, 1):
        questions[f"noul_{i}"] = Noul(instructions=q)
    for i, c in enumerate(args.choice, 1):
        if "::" in c:
            inst, opts = c.split("::", 1)
            criteria = {o.strip(): None for o in opts.split(",") if o.strip()}
        else:
            inst, criteria = c, {"yes": None, "no": None}
        questions[f"choice_{i}"] = Choice(instructions=inst, criteria=criteria)
    for i, s in enumerate(args.score, 1):
        if "::" in s:
            inst, lvls = s.split("::", 1)
            levels = [x.strip() for x in lvls.split(",") if x.strip()]
        else:
            inst, levels = s, ["低", "中", "高"]
        questions[f"score_{i}"] = Score(instructions=inst, criteria=levels)
    client = TypeSafeClient()
    response = client.system_one(state=load_state(args), questions=questions)
    details = {}
    top_score = None
    for qid, q in questions.items():
        if qid.startswith("noul_"):
            details[qid] = {"type": "noul", "prob": response.nouls[qid].noul}
        elif qid.startswith("choice_"):
            a = response.choices[qid]
            details[qid] = {"type": "choice", "choice": a.choice, "confidence": a.confidence,
                            "probabilities": dict(a.probabilities)}
        else:
            a = response.scores[qid]
            details[qid] = {"type": "score", "score": a.score, "confidence": a.confidence}
            top_score = a.score if top_score is None else max(top_score, a.score)
    high = top_score is not None and top_score >= args.threshold
    state_hash = hashlib.sha256(json.dumps(details, sort_keys=True).encode()).hexdigest()[:16]
    subject = args.subject or "jev"
    summary = f"JEV 评分：{top_score}（阈值 {args.threshold}），结论：{'超过阈值' if high else '未超阈值'}。"
    receipt = {
        "notice": [{"key": f"jev-{subject}-{state_hash}", "title": "JEV 评分",
                    "text": summary + " 详情：" + json.dumps(details, ensure_ascii=False)}],
    }
    if high:
        receipt["events"] = [{"id": f"jev-high-{state_hash}", "type": "judge.high",
                              "subject": subject, "summary": summary,
                              "detail": json.dumps(details, ensure_ascii=False)}]
    else:
        receipt["events"] = [{"id": f"jev-low-{state_hash}", "type": "judge.low",
                              "subject": subject, "summary": summary,
                              "detail": json.dumps(details, ensure_ascii=False)}]
    print(summary)
    print()
    print("```agent-autoloop")
    print(json.dumps(receipt, ensure_ascii=False))
    print("```")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
