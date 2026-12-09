#!/usr/bin/env python3
"""Predict matrices for a Claude Code session's own usage — for the agentic
"pulse" text described in ~/claude-work/system/llm/ARCHITECTURE_CURRENT.md §Предикт.

Two matrices, because ctx%/5h% and 7d% move at different speeds:
  - fast (ctx%, 5h%): windows 10/30/60 min, projected 10/30/60 min ahead — 3x3 each.
  - slow (7d%): windows 1/3/5 h, projected 1/3/5 h ahead — 3x3.

A window is built by walking the session's own usage_log.jsonl records
backward in time until the actual elapsed span covers the window (not by
counting N pulses) — a training-wait gap between two pulses must not turn
into a garbage instantaneous rate (see ARCHITECTURE_CURRENT.md).

Usage:
    python3 ~/claude-work/system/infra/chain/predict.py            # this session's own records (CLAUDE_CODE_SESSION_ID)
    python3 ~/claude-work/system/infra/chain/predict.py --account 1  # all records for account 1 (cross-session, for a
                                           # fresh agent with too little history of its own)
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

SYSTEM_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # ~/claude-work/system
REPO_ROOT = os.path.abspath(os.environ.get("CHAIN_PROJECT") or os.getcwd())  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
LOG_PATH = os.path.join(REPO_ROOT, ".claude", "usage_log.jsonl")
ACCOUNT_DIRS = {1: ".claude-acc1", 2: ".claude"}

FAST_WINDOWS_MIN = [10, 30, 60]
SLOW_WINDOWS_H = [1, 3, 5]


def load_records(session_id=None, account=None, lookback_h=13):
    """(ts, ctx_pct, five_hour_pct, seven_day_pct) oldest first, for the given
    session or account, within the lookback window (must cover the widest
    predict window plus slack)."""
    since = time.time() - lookback_h * 3600
    out = []
    try:
        with open(LOG_PATH, encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if session_id is not None and d.get("session_id") != session_id:
                    continue
                if account is not None and d.get("account") != ACCOUNT_DIRS.get(account):
                    continue
                try:
                    ts = datetime.fromisoformat(d["ts"].replace("Z", "+00:00")).timestamp()
                except Exception:
                    continue
                if ts < since:
                    continue
                out.append((ts, d.get("ctx_pct"), d.get("five_hour_pct"), d.get("seven_day_pct")))
    except FileNotFoundError:
        pass
    out.sort(key=lambda r: r[0])
    return out


def window_rate(points, span_seconds, now):
    """Walk `points` (ts, val) backward from `now` until the actual covered
    span >= span_seconds, or we run out of points. Returns (rate_per_hour,
    covered_seconds, last_val) — rate is None if fewer than 2 points fall in
    the accumulated span."""
    pts = [(ts, v) for ts, v in points if v is not None and ts <= now]
    if not pts:
        return None, 0, None
    pts.sort(key=lambda r: r[0])
    last_val = pts[-1][1]
    start_idx = len(pts) - 1
    for i in range(len(pts) - 1, -1, -1):
        start_idx = i
        if now - pts[i][0] >= span_seconds:
            break
    window = pts[start_idx:]
    covered = window[-1][0] - window[0][0] if len(window) > 1 else 0
    if len(window) < 2 or covered <= 0:
        return None, covered, last_val
    rate_per_sec = (window[-1][1] - window[0][1]) / covered
    return rate_per_sec * 3600, covered, last_val


def matrix(points, windows_seconds, horizons_seconds, now):
    """{window_label: {horizon_label: projected_value}}, plus last_val."""
    result = {}
    last_val = None
    for w in windows_seconds:
        rate, covered, last_val = window_rate(points, w, now)
        row = {}
        for h in horizons_seconds:
            if rate is None:
                row[h] = None
            else:
                row[h] = round((last_val or 0) + max(rate, 0.0) * (h / 3600), 1)
        result[w] = {"rate_per_hour": round(rate, 2) if rate is not None else None,
                     "covered_min": round(covered / 60, 1), "projected": row}
    return result, last_val


def fmt_table(title, horizon_labels, rows):
    """Таблица прогноза для человека (watchdog и пульс). rows — [(окно, темп|None, [прогнозы])].
    Markdown: дека рисует её настоящей таблицей, в консоли колонки ровные за счёт пробелов; числа — по правому краю."""
    cells = [["окно", "темп, %/ч"] + [f"через {h}" for h in horizon_labels]]
    for lab, rate, vals in rows:
        cells.append([lab] + (["нет данных"] + ["—"] * len(horizon_labels) if rate is None
                              else [f"{rate:.1f}"] + [f"{v:.0f}%" for v in vals]))
    width = [max(len(r[i]) for r in cells) for i in range(len(cells[0]))]
    line = lambda r: "| " + " | ".join(c.ljust(n) if i == 0 else c.rjust(n) for i, (c, n) in enumerate(zip(r, width))) + " |"
    sep = "|" + "|".join("-" * (n + 2) if i == 0 else "-" * (n + 1) + ":" for i, n in enumerate(width)) + "|"
    return "\n".join([title, line(cells[0]), sep] + [line(r) for r in cells[1:]])


def fmt_label_min(sec):
    return f"{sec // 60}m"


def fmt_label_h(sec):
    return f"{sec // 3600}h"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, choices=[1, 2], default=None,
                     help="use all records for this account instead of this session's own")
    ap.add_argument("--session-id", default=None,
                     help="explicit session_id to filter on — REQUIRED when not run from inside the live "
                          "session (e.g. from cron: CLAUDE_CODE_SESSION_ID isn't set there, and silently "
                          "falling back to 'no filter' would blend every session on the box, see "
                          "ARCHITECTURE_CURRENT.md pitfall)")
    ap.add_argument("--why", action="store_true", help="human-readable output on stdout")
    args = ap.parse_args()

    if args.account:
        sid = None
    else:
        sid = args.session_id or os.environ.get("CLAUDE_CODE_SESSION_ID")
        if not sid:
            print(json.dumps({"error": "no session_id — pass --session-id or --account explicitly "
                                        "(CLAUDE_CODE_SESSION_ID unset, likely running outside a live session)"}))
            return 1
    records = load_records(session_id=sid, account=args.account)
    if not records:
        print(json.dumps({"error": "no records"}))
        return 1

    now = time.time()
    ctx_pts = [(ts, c) for ts, c, _, _ in records]
    fivehr_pts = [(ts, f) for ts, _, f, _ in records]
    weekly_pts = [(ts, w) for ts, _, _, w in records]

    fast_windows = [m * 60 for m in FAST_WINDOWS_MIN]
    fast_horizons = [m * 60 for m in FAST_WINDOWS_MIN]
    slow_windows = [h * 3600 for h in SLOW_WINDOWS_H]
    slow_horizons = [h * 3600 for h in SLOW_WINDOWS_H]

    ctx_matrix, ctx_last = matrix(ctx_pts, fast_windows, fast_horizons, now)
    fivehr_matrix, fivehr_last = matrix(fivehr_pts, fast_windows, fast_horizons, now)
    weekly_matrix, weekly_last = matrix(weekly_pts, slow_windows, slow_horizons, now)

    out = {
        "ctx_pct": {"last": ctx_last, "matrix": {fmt_label_min(w): {fmt_label_min(h): v
                    for h, v in row["projected"].items()} | {"rate_pct_per_h": row["rate_per_hour"]}
                    for w, row in ctx_matrix.items()}},
        "five_hour_pct": {"last": fivehr_last, "matrix": {fmt_label_min(w): {fmt_label_min(h): v
                    for h, v in row["projected"].items()} | {"rate_pct_per_h": row["rate_per_hour"]}
                    for w, row in fivehr_matrix.items()}},
        "seven_day_pct": {"last": weekly_last, "matrix": {fmt_label_h(w): {fmt_label_h(h): v
                    for h, v in row["projected"].items()} | {"rate_pct_per_h": row["rate_per_hour"]}
                    for w, row in weekly_matrix.items()}},
    }

    if args.why:
        print(f"ctx%: last={ctx_last}")
        for w, row in ctx_matrix.items():
            print(f"  window {fmt_label_min(w)}: rate {row['rate_per_hour']}%/h "
                  f"(covered {row['covered_min']}m) -> " +
                  ", ".join(f"{fmt_label_min(h)}:{v}" for h, v in row["projected"].items()))
        print(f"5h%: last={fivehr_last}")
        for w, row in fivehr_matrix.items():
            print(f"  window {fmt_label_min(w)}: rate {row['rate_per_hour']}%/h "
                  f"(covered {row['covered_min']}m) -> " +
                  ", ".join(f"{fmt_label_min(h)}:{v}" for h, v in row["projected"].items()))
        print(f"7d%: last={weekly_last}")
        for w, row in weekly_matrix.items():
            print(f"  window {fmt_label_h(w)}: rate {row['rate_per_hour']}%/h "
                  f"(covered {row['covered_min']}m) -> " +
                  ", ".join(f"{fmt_label_h(h)}:{v}" for h, v in row["projected"].items()))
    else:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
