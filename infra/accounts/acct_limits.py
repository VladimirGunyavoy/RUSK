#!/usr/bin/env python3
"""acct_limits.py — лимиты ОДНОГО аккаунта во времени (по умолчанию acc4), только чтение логов расхода.

Не трогает accounts.json и pick_account (acc4 enabled=false остаётся вне выбора). Источник — usage_log*.jsonl всех
проектов хаба (statusLine пишет туда запись с account=<имя папки>, напр. ".claude-acc4") + last_status.json аккаунта.
Что показывает: сейчас 5ч%/7д%, до сброса, ряд (5ч-окна: пик % за окно), средний расход за 5ч-окно, 7д-тренд, и
вердикт «можно одолжить» (5ч < 50% и 7д < 70%). Серия дописывается в ~/claude-work/system/accounts/journals/acct_series_<acc>.jsonl.

  python3 acct_limits.py [--acc .claude-acc4] [--hours 48] [--json]
"""
import argparse, glob, json, os, sys, time
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
OUT_DIR = os.path.join(HOME, "claude-work/system/accounts/journals")


def read_records(acc):
    pats = [os.path.join(HOME, "claude-work/projects/**/.claude/usage_log*.jsonl"),
            os.path.join(HOME, "grafana/usage_log*.jsonl")]
    seen, recs = set(), []
    for pat in pats:
        for p in glob.glob(pat, recursive=True):
            try:
                with open(p, encoding="utf-8") as f:
                    for ln in f:
                        if acc not in ln:
                            continue
                        try:
                            r = json.loads(ln)
                        except ValueError:
                            continue
                        if r.get("account") != acc or r.get("five_hour_pct") is None and r.get("seven_day_pct") is None:
                            continue
                        k = (r.get("ts"), r.get("session_id"))
                        if k in seen:
                            continue
                        seen.add(k)
                        recs.append(r)
            except OSError:
                pass
    recs.sort(key=lambda r: r["ts"])
    return recs


def epoch(ts):
    return datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def fmt_left(t):
    s = int(t - time.time())
    return "уже сброшен" if s <= 0 else f"{s // 3600}ч{s % 3600 // 60:02d}м"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--acc", default=".claude-acc4")
    ap.add_argument("--hours", type=float, default=48)
    ap.add_argument("--since", default="2026-12-09", help="отсекать записи раньше (старый acc4 удалён 09.12)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    recs = [r for r in read_records(a.acc) if r["ts"] >= a.since]
    if not recs:
        print(f"{a.acc}: записей нет — statusLine не подключён (settings.json) или аккаунт ещё не использовался")
        return 1
    last = recs[-1]
    now = time.time()
    age = (now - epoch(last["ts"])) / 60
    r5, r7 = last.get("five_hour_resets_at"), last.get("seven_day_resets_at")
    p5, p7 = last.get("five_hour_pct"), last.get("seven_day_pct")
    # окно уже сброшено, а новых записей нет → фактически 0%
    if r5 and r5 < now:
        p5 = 0
    if r7 and r7 < now:
        p7 = 0
    # пик 5ч по окнам
    wins = {}
    for r in recs:
        w = r.get("five_hour_resets_at")
        if w and r.get("five_hour_pct") is not None:
            wins[w] = max(wins.get(w, 0), r["five_hour_pct"])
    peaks = [wins[w] for w in sorted(wins)][-12:]
    avg5 = sum(peaks) / len(peaks) if peaks else 0
    free = (p5 or 0) < 50 and (p7 or 0) < 70
    # серия
    os.makedirs(OUT_DIR, exist_ok=True)
    sp = os.path.join(OUT_DIR, f"acct_series_{a.acc.lstrip('.')}.jsonl")
    have = set()
    if os.path.exists(sp):
        with open(sp, encoding="utf-8") as f:
            have = {json.loads(l)["ts"] for l in f if l.strip()}
    with open(sp, "a", encoding="utf-8") as f:
        for r in recs:
            if r["ts"] not in have:
                f.write(json.dumps({k: r.get(k) for k in ("ts", "five_hour_pct", "five_hour_resets_at", "seven_day_pct", "seven_day_resets_at")}) + "\n")
    if a.json:
        print(json.dumps(dict(acc=a.acc, p5=p5, p7=p7, r5=r5, r7=r7, age_min=round(age), peaks5=peaks, free=free)))
        return 0
    print(f"{a.acc}  (последняя запись {age:.0f} мин назад, всего записей {len(recs)})")
    print(f"  5ч: занято {p5}% / свободно {100 - (p5 or 0)}%, сброс через {fmt_left(r5) if r5 else '?'}")
    print(f"  7д: занято {p7}% / свободно {100 - (p7 or 0)}%, сброс через {fmt_left(r7) if r7 else '?'}")
    print(f"  обычно за 5ч-окно уходит (пик, среднее по {len(peaks)} окнам): {avg5:.0f}%  ряд: {peaks}")
    print(f"  одолжить сейчас: {'ДА (5ч<50%, 7д<70%)' if free else 'нет'}")
    since = now - a.hours * 3600
    print(f"  за {a.hours:.0f}ч записей: {sum(1 for r in recs if epoch(r['ts']) >= since)}; серия: {sp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
