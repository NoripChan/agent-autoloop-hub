#!/usr/bin/env python3
"""Daily backup freshness check: catch backups that never ran at all.

Result cards only fire when a backup script runs. This zero-token check
(hub rule 「备份逾期检查」, daily 09:20 Asia/Shanghai, tell=always) looks
at the newest file in each R2D backup directory and reports its age.
Overdue items emit backup.overdue events (rule emits backup-watch /
backup.overdue) so the inbox rule dispatches a Muse to investigate,
plus a notice card. Normal run prints a 做完了 summary — the user asked
for a card on success too (2026-12-18).

R2D access reuses the router-sentinel channel: SSH root@R2D through
cloudflared access with the existing ~/.ssh/id_rsa_r2d key on
oracle-v2ray. No new port, no key on the router.

Note: the muse-cloud weekly full file's mtime advances while it is
still uploading, so a stalled upload only turns overdue after the
9-day window; the daily incremental (36h) is the tight signal.
"""
import argparse
import json
import os
import subprocess
import sys
import time

# label, subject, R2D dir, glob, max age hours
CHECKS = [
    ("云电脑日增量", "muse-cloud-incr",
     "/userdisk/data/backup/muse-cloud", "muse-cloud_incr_*.tar.gz.enc", 36),
    ("云电脑周全量", "muse-cloud-full",
     "/userdisk/data/backup/muse-cloud", "muse-cloud_full_*.tar.gz.enc", 9 * 24),
    ("colleague-muse 日增量", "muse-colleague-incr",
     "/userdisk/data/backup/muse-colleague", "muse-colleague_incr_*.tar.gz.enc", 36),
    ("colleague-muse 周全量", "muse-colleague-full",
     "/userdisk/data/backup/muse-colleague", "muse-colleague_full_*.tar.gz.enc", 9 * 24),
    ("muse-noripchan4 日增量", "muse-noripchan4-incr",
     "/userdisk/data/backup/muse-noripchan4", "muse-noripchan4_incr_*.tar.gz.enc", 36),
    ("muse-noripchan4 周全量", "muse-noripchan4-full",
     "/userdisk/data/backup/muse-noripchan4", "muse-noripchan4_full_*.tar.gz.enc", 9 * 24),
    ("google-vps 备份", "google-vps",
     "/userdisk/data/backup/vps/google-vps", "*.tar.gz.enc", 9 * 24),
    ("oracle-v2ray 备份", "oracle-vps",
     "/userdisk/data/backup/vps/oracle-vps", "*.tar.gz.enc", 9 * 24),
    ("oracle-new 备份", "oracle-new",
     "/userdisk/data/backup/vps/oracle-new", "*.tar.gz.enc", 9 * 24),
    ("AX3600 配置备份", "ax3600-config",
     "/userdisk/data/ax3600-data/ax3600/backups", "ax3600-config-*.tar.gz", 36),
]

R2D_HOST = "mi-router-r2d-22.noripchan.dpdns.org"


def evaluate(entries, now):
    """entries: {subject: (epoch|None, filename)}. Returns (ok, overdue)
    lists of human-readable lines; overdue items are (check, line)."""
    ok, overdue = [], []
    for label, subject, _dir, _glob, max_hours in CHECKS:
        epoch, name = entries.get(subject, (None, ""))
        if not epoch:
            line = f"{label}：R2D 上找不到备份文件（逾期）"
            overdue.append((subject, label, line))
            continue
        age_h = (now - epoch) / 3600.0
        when = time.strftime("%m-%d %H:%M", time.localtime(epoch))
        if age_h > max_hours:
            line = (f"{label}：最新 {name}（{when}，{age_h:.0f} 小时前，"
                    f"超过 {max_hours} 小时上限，逾期）")
            overdue.append((subject, label, line))
        else:
            ok.append(f"{label} {when}（{age_h:.0f}h 前）")
    return ok, overdue


def fetch_r2d():
    """One SSH round-trip; returns (now_epoch, entries). Raises on failure.
    Remote command stays short: dropbear rejects long exec strings."""
    parts = ["date +%s"]
    for _label, subject, directory, glob, _max in CHECKS:
        parts.append(
            f"f=$(ls -1t {directory}/{glob} 2>/dev/null | head -n 1); "
            f"echo \"{subject}|$(stat -c %Y \"$f\" 2>/dev/null)|$(basename \"$f\")\"")
    cmd = "; ".join(parts)
    args = ["ssh", "-p", "22", "-i", os.path.expanduser("~/.ssh/id_rsa_r2d"),
            "-o", "KexAlgorithms=+diffie-hellman-group14-sha1",
            "-o", "HostKeyAlgorithms=+ssh-rsa",
            "-o", "PubkeyAcceptedKeyTypes=+ssh-rsa",
            "-o", "ProxyCommand=/usr/local/bin/cloudflared access ssh --hostname %h",
            "-F", "/dev/null", "-o", "StrictHostKeyChecking=no",
            "-o", "ConnectTimeout=20", f"root@{R2D_HOST}", cmd]
    # No egress proxy here: this runs on oracle-v2ray with direct
    # internet, same as router-sentinel. (198.19.0.1:3128 is the cloud
    # computer's proxy and black-holes cloudflared from the VPS.)
    proc = subprocess.run(args, capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(
            f"SSH R2D 失败 rc={proc.returncode}: {proc.stderr.strip()[-300:]}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    now = int(lines[0])
    entries = {}
    for ln in lines[1:]:
        subject, _, rest = ln.partition("|")
        epoch, _, name = rest.partition("|")
        entries[subject] = (int(epoch) if epoch.isdigit() else None, name)
    return now, entries


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="",
                    help="extra tag for the card, e.g. 首次检查")
    args = ap.parse_args(argv)
    os.environ.setdefault("TZ", "Asia/Shanghai")
    if hasattr(time, "tzset"):
        time.tzset()
    tag = f"（{args.label}）" if args.label else ""
    try:
        now, entries = fetch_r2d()
    except Exception as e:
        print(f"做完了：备份逾期检查{tag}没能连上 R2D：{e}")
        event = {"id": f"backup-overdue-r2d-unreachable-{int(time.time())}",
                 "type": "backup.overdue", "subject": "r2d-unreachable",
                 "summary": "备份逾期检查连不上 R2D",
                 "detail": str(e), "link": ""}
        print("```agent-autoloop")
        print(json.dumps({"events": [event], "notice": [{
            "title": "备份逾期检查：连不上 R2D",
            "text": f"每日备份逾期检查 SSH R2D 失败：{e}\n"
                    "已派 Muse 排查（投递箱，任一 Muse 领取）。"}]},
            ensure_ascii=False))
        print("```")
        return 0
    ok, overdue = evaluate(entries, now)
    if not overdue:
        print(f"做完了：备份逾期检查{tag}全部正常：" + "；".join(ok))
        return 0
    lines = [line for _s, _l, line in overdue]
    print(f"做完了：备份逾期检查{tag}发现 {len(overdue)} 项逾期："
          + "；".join(lines)
          + ("；正常：" + "；".join(ok) if ok else ""))
    events = [{
        "id": f"backup-overdue-{subject}-{time.strftime('%Y%m%d')}",
        "type": "backup.overdue", "subject": subject,
        "summary": f"{label}逾期未备份", "detail": line, "link": "",
    } for subject, label, line in overdue]
    print("```agent-autoloop")
    print(json.dumps({"events": events, "notice": [{
        "title": "备份逾期：" + "、".join(l for _s, l, _ln in overdue),
        "text": "\n".join(lines)
                + "\n已派 Muse 排查（投递箱，任一 Muse 领取）。"}]},
        ensure_ascii=False))
    print("```")
    return 0


if __name__ == "__main__":
    sys.exit(main())
