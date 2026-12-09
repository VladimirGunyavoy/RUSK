#!/usr/bin/env python3
"""Fits "how many tokens cost one per cent of the 5-hour limit", per model.

The statusLine log gives, for every billed turn, the four token counts and the
account's five_hour_pct at that moment. The limit itself is opaque — but its
percentage is a linear functional of the tokens spent inside the window, so the
weights can be recovered by least squares:

    delta five_hour_pct  ~  w_prompt * (input + cache_creation)
                          + w_cached * cache_read
                          + w_output * output           (weights per model)

Practicalities that matter for the fit:
  * five_hour_pct is an integer, so a single turn usually shows delta 0. Turns
    are accumulated into buckets and a bucket is closed when the percentage
    finally moves — that trades resolution for a signal above the quantisation.
  * cost_usd is a per-session running total; idle statusLine refreshes repeat it
    verbatim, and counting those inflates every token sum. Only records whose
    session cost actually moved are used (same rule as agents_plot.py).
  * a window reset (five_hour_resets_at changes) ends a bucket: the percentage
    drops for a reason unrelated to tokens.

Usage: python3 ~/claude-work/system/infra/tokens/token_rate_fit.py [--log PATH]
"""
import argparse
import collections
import json
import os
import sys

import numpy as np

SYSTEM_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # ~/claude-work/system
REPO_ROOT = os.path.abspath(os.environ.get("CHAIN_PROJECT") or os.getcwd())  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
LOG_PATH = os.path.join(REPO_ROOT, ".claude", "usage_log.jsonl")
CATS = ("prompt", "cached", "output")     # input+cache_creation, cache_read, output
CTX_WINDOW = 1_000_000                    # measured from this same log for both models


def load(path):
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("five_hour_pct") is None or d.get("cost_usd") is None:
                continue
            rows.append(d)
    rows.sort(key=lambda d: d["ts"])
    return rows


def active(rows):
    """Drop idle statusLine repeats: cost_usd must have moved for that session."""
    last = {}
    out = []
    for d in rows:
        sid = d.get("session_id")
        c = float(d["cost_usd"])
        if sid in last and c <= last[sid] + 1e-9:
            continue
        last[sid] = c
        out.append(d)
    return out


def buckets(rows):
    """[(delta_pct, {(model, cat): tokens})] per account, closed when the
    percentage moves; a window reset discards the open bucket."""
    out = []
    by_acct = collections.defaultdict(list)
    for d in rows:
        by_acct[d.get("account")].append(d)
    for acct, rs in by_acct.items():
        acc = collections.Counter()
        base_pct, window = None, None
        for d in rs:
            w = d.get("five_hour_resets_at")
            if w != window:
                window, base_pct, acc = w, float(d["five_hour_pct"]), collections.Counter()
            m = d.get("model") or "?"
            acc[(m, "prompt")] += int(d.get("input_tokens") or 0) + int(d.get("cache_creation_tokens") or 0)
            acc[(m, "cached")] += int(d.get("cache_read_tokens") or 0)
            acc[(m, "output")] += int(d.get("output_tokens") or 0)
            pct = float(d["five_hour_pct"])
            if pct > base_pct:
                out.append((pct - base_pct, dict(acc), acct))
                acc, base_pct = collections.Counter(), pct
    return out


def fit(bkts, models):
    keys = [(m, c) for m in models for c in CATS]
    A = np.array([[b[1].get(k, 0) / 1e6 for k in keys] for b in bkts], float)   # in millions of tokens
    y = np.array([b[0] for b in bkts], float)
    # non-negative least squares by projected gradient: a weight below zero would
    # mean "spending tokens refills the limit", which is not a thing. scipy (nnls)
    # is not installed on the hub, and this is small enough to do by hand.
    x = np.maximum(np.linalg.lstsq(A, y, rcond=None)[0], 0.0)
    lr = 1.0 / (np.linalg.norm(A, 2) ** 2)
    for _ in range(20000):
        x = np.maximum(x - lr * (A.T @ (A @ x - y)), 0.0)
    pred = A @ x
    ss_res = float(((y - pred) ** 2).sum())
    ss_tot = float(((y - y.mean()) ** 2).sum())
    return keys, x, (1 - ss_res / ss_tot if ss_tot else float("nan")), y, pred


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default=LOG_PATH)
    a = ap.parse_args()

    rows = active(load(a.log))
    bkts = buckets(rows)
    models = sorted({d.get("model") for d in rows if d.get("model")})
    if len(bkts) < len(models) * len(CATS) + 3:
        print(f"мало данных: {len(bkts)} наблюдений на {len(models) * len(CATS)} неизвестных")
        return 1
    keys, w, r2, y, pred = fit(bkts, models)

    print(f"наблюдений (шагов процента): {len(bkts)}   моделей: {', '.join(models)}   R^2 = {r2:.3f}\n")
    print("Сколько % пятичасового окна стоит 1M токенов:")
    for (m, c), v in zip(keys, w):
        name = {"prompt": "новый промпт (input+cache_write)", "cached": "чтение кеша", "output": "output"}[c]
        print(f"  {m:9} {name:34} {v:7.3f} %/1M")
    print()
    print(f"Перевод в проценты контекста (окно {CTX_WINDOW/1e6:.0f}M токенов, 1% контекста = {CTX_WINDOW/100/1000:.0f}k токенов):")
    for m in models:
        cached = dict(zip(keys, w))[(m, "cached")]
        print(f"  {m:9} один ход при контексте 1% съедает ~{cached * CTX_WINDOW / 100 / 1e6:.3f}% окна "
              f"(перечитывание кеша); при 30% — ~{cached * CTX_WINDOW * 0.30 / 1e6:.2f}%")
    if len(models) == 2:
        c0, c1 = (dict(zip(keys, w))[(m, "cached")] for m in models)
        if min(c0, c1) > 0:
            print(f"\n  отношение {models[0]} / {models[1]} по чтению кеша: {c0 / c1:.2f}x")
    err = np.abs(y - pred)
    print(f"\nПроверка: медианная ошибка предсказания шага {np.median(err):.2f} п.п., "
          f"худшая {err.max():.2f} п.п. (сам процент в логе целый, т.е. ±0.5 п.п. шум)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
