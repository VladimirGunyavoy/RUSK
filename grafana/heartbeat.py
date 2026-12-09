#!/usr/bin/env python3
"""Держит линии лимитов 5ч/7д непрерывными: если по аккаунту давно нет записей в usage_log.jsonl, дописывает строку с последними
известными pct/resets_at (synthetic:true). Когда resets_at прошёл — пишет 0% и сдвигает окно (+5ч / +7д), настоящая запись потом
перекроет. ctx агентов не трогает (feeder отбрасывает synthetic для графика агентов). Запускается из mkloop.sh раз в минуту."""
import json, os, time
from datetime import datetime, timezone
import glob
LOG = os.path.join((os.environ.get("CHAIN_PROJECT") or next((os.path.expanduser(p["path"]) for p in json.load(open(os.path.expanduser("~/claude-work/config.json"))).get("projects", [])), os.path.expanduser("~/claude-work/projects/myproject"))), ".claude", "usage_log.jsonl")   # главный проект Grafana (feeder.py CHAIN_PROJECT); fixer-12 2026-11-25
STALE = 120
now = time.time()
last = {}
# последняя ИЗВЕСТНАЯ запись аккаунта — по логам ВСЕХ проектов хаба (раньше только myproject → старые 7д/0% после «сброса» окна)
_logs = [p for p in glob.glob(os.path.expanduser("~/claude-work/projects/**/.claude/usage_log.jsonl"), recursive=True) if "_archive" not in p]
for _p in _logs:
    try:
        size = os.path.getsize(_p)
        if now - os.path.getmtime(_p) > 7 * 86400: continue
        with open(_p, "rb") as tail:
            if size > 4_000_000:
                tail.seek(size - 4_000_000); tail.readline()
            for l in tail:
                try: r = json.loads(l)
                except ValueError: continue
                if r.get("account") and r.get("five_hour_resets_at") and not r.get("synthetic") and not r.get("session_id", "").startswith("heartbeat"):
                    if r["account"] not in last or r["ts"] >= last[r["account"]]["ts"]:
                        last[r["account"]] = r
    except OSError:
        continue
out = []
for acc, r in last.items():
    ts = datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).timestamp()
    if now - ts < STALE: continue
    n = dict(r, synthetic=True, session_id="heartbeat-" + acc, ts=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    for pc, rc, span in (("five_hour_pct", "five_hour_resets_at", 5 * 3600), ("seven_day_pct", "seven_day_resets_at", 7 * 86400)):
        ra = n.get(rc)
        if ra and ra <= now:                           # окно сброшено: 0% и следующее окно
            n[pc] = 0; n[rc] = int(ra + span * (int((now - ra) // span) + 1))
    out.append(n)
if out:
    with open(LOG, "a") as f:
        for n in out: f.write(json.dumps(n) + "\n")
