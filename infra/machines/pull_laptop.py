#!/usr/bin/env python3
"""pull_laptop — usage агентов relay-машины (ноутбук) в лог для Grafana: <главный проект>/.claude/usage_log_<машина>.jsonl.

С ноутбука нет ssh с хаба, но он сам держит relay-канал agentdeck: операция `sessions` отдаёт последнюю запись statusline каждой живой
сессии (любой проект). Раз в минуту (из ~/grafana/mkloop.sh) дописываем изменившиеся. История — только с момента опроса, пока ноутбук на связи.
  python3 pull_laptop.py [машина ...]   # по умолчанию — все relay-машины из agentdeck/machines.json
"""
import json, os, sys
from pathlib import Path

SYS = Path(__file__).resolve().parents[2]
MAIN = Path(os.environ.get("CHAIN_PROJECT") or Path.home() / "claude-work/projects/myproject")
STATE = Path.home() / ".agentdeck" / "usage_pull_relay.json"
sys.path.insert(0, str(SYS / "agentdeck"))
import deck  # noqa: E402

KEYS = ("ts", "model", "cost_usd", "ctx_pct", "five_hour_pct", "five_hour_resets_at", "seven_day_pct", "seven_day_resets_at")


def main():
    _, machines = deck.load_machines(None)
    names = sys.argv[1:] or [n for n, m in machines.items() if m["ch"].kind == "relay"]
    try:
        seen = json.loads(STATE.read_text())
    except (OSError, ValueError):
        seen = {}
    for m in names:
        res = machines[m]["ch"].call({"op": "sessions"}, timeout=30)
        rows = []
        for s in res.get("sessions") or []:
            u, sid = s.get("usage") or {}, s.get("sid")
            if not (s.get("live") and sid and u.get("ts")) or seen.get(sid) == u["ts"]:
                continue
            seen[sid] = u["ts"]
            rec = {k: u.get(k) for k in KEYS}
            rec.update(session_id=sid, name=s.get("name"), account=os.path.basename((s.get("account_dir") or "").rstrip("/")))
            rows.append(json.dumps(rec, ensure_ascii=False))
        if rows:
            with open(MAIN / ".claude" / f"usage_log_{m}.jsonl", "a", encoding="utf-8") as fh:
                fh.write("\n".join(rows) + "\n")
    STATE.write_text(json.dumps(seen))


if __name__ == "__main__":
    main()
