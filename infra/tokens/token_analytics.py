#!/usr/bin/env python3
"""token_analytics.py — the numbers the night-agent chain needs at a checkpoint,
computed straight from `.claude/usage_log.jsonl` with **no matplotlib / numpy**.

`token_usage_plot.py` renders the human dashboard; this is the machine-readable
sibling the autonomous agent reads every ~7 min (see `~/claude-work/system/llm/ARCHITECTURE_CURRENT.md`).

    py -3 ~/claude-work/system/infra/tokens/token_analytics.py [--session <id|prefix>] [--out <path>] [--print]

Writes `analytics.json` (default: `.claude/logs/<session_id>/analytics.json`,
falling back to `.claude/analytics.json` if the split dir isn't there yet).

Shape:
{
  "generated_at": "<iso utc>",
  "session_id": "...",
  "n_calls": 91,                       # distinct API calls after stream-dedup
  "now":    {"ctx_pct", "five_hour_pct", "seven_day_pct", "cost_usd"},
  "resets": {"five_hour_in_min", "seven_day_in_min"},   # None if unknown
  "rates":  {"<series>_pct_per_hour" ...},              # linear, since last reset
  "forecast_min": {"five_hour_to_90", "seven_day_to_90", "ctx_to_75"},  # None = not trending up / already past
  "verdict": "ok" | "checkpoint" | "wait_five_hour" | "wait_seven_day"
}
`verdict` applies the thresholds below (see ~/claude-work/system/llm/ARCHITECTURE_CURRENT.md for how the
agent should act on it) so the agent can act on one field; it still gets the raw
numbers to reason with.
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

SYSTEM_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # ~/claude-work/system
REPO_ROOT = os.path.abspath(os.environ.get("CHAIN_PROJECT") or os.getcwd())  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
LOG_PATH = os.path.join(REPO_ROOT, ".claude", "usage_log.jsonl")
LOGS_ROOT = os.path.join(REPO_ROOT, ".claude", "logs")

CTX_CHECKPOINT_PCT = 50.0     # own-context threshold to consider handing off
ACCT_BLOCK_PCT = 90.0         # 5h / 7d threshold that forces a wait
CTX_FORECAST_TARGET = 75.0
SCAN_HOURS = 24
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{20,40}")


def _parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def load_records(log_path=LOG_PATH):
    if not os.path.exists(log_path):
        return []
    cutoff = datetime.now(timezone.utc).timestamp() - SCAN_HOURS * 3600
    out = []
    with open(log_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("five_hour_pct") is None:
                continue  # statusLine null-at-startup line — no usable numbers
            dt = _parse_ts(r.get("ts"))
            if dt is None or dt.timestamp() < cutoff:
                continue
            r["_ts"] = dt.timestamp()
            out.append(r)
    out.sort(key=lambda r: r["_ts"])
    return out


def resolve_session(records, explicit=None):
    known = [r.get("session_id") for r in records if r.get("session_id")]
    if explicit:
        e = explicit.lower()
        for s in known:
            if s and (s.lower() == e or s.lower().startswith(e)):
                return s
        return explicit
    # a uuid in cwd / CLAUDE_* env (the agent's own scratchpad path carries it)
    blobs = [os.getcwd()] + [v for k, v in os.environ.items()
                             if v and (k.upper().startswith("CLAUDE") or k.upper() in ("TMPDIR", "TMP", "TEMP"))]
    for blob in blobs:
        for m in _UUID_RE.findall(blob.replace("\\", "/")):
            for s in known:
                if s and s.lower().startswith(m.lower()[:8]):
                    return s
    # else: session that dominates the last 8 records
    if not records:
        return None
    tail = {}
    for r in records[-8:]:
        tail[r.get("session_id")] = tail.get(r.get("session_id"), 0) + 1
    return max(tail, key=tail.get)


def _request_sig(r):
    return tuple((r.get(k) or 0) for k in
                 ("cache_read_tokens", "cache_creation_tokens", "input_tokens"))


def dedup_stream(records):
    """Collapse the statusLine hook's repeated samples of one API call (streaming
    partials out=2..out=927, and ~60s idle heartbeats) — same as
    token_usage_plot.py's `changed` mask. Keep the LAST sample of each run."""
    keep = []
    for i, r in enumerate(records):
        nxt = records[i + 1] if i + 1 < len(records) else None
        if nxt is not None and _request_sig(r) == _request_sig(nxt) \
           and (nxt.get("output_tokens") or 0) >= (r.get("output_tokens") or 0) \
           and (nxt.get("cost_usd") or 0) >= (r.get("cost_usd") or 0):
            continue
        keep.append(r)
    return keep


def _last_reset_idx(vals):
    """Index of the last point where a %-series dropped >3pp from its predecessor
    (a rate-limit window rollover). 0 if none."""
    start = 0
    for i in range(1, len(vals)):
        if vals[i] is not None and vals[i - 1] is not None and vals[i] < vals[i - 1] - 3:
            start = i
    return start


def _linfit(xs, ys):
    """Least-squares slope+intercept over finite pairs. None if <2 points or flat x."""
    pts = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pts) < 2:
        return None
    n = len(pts)
    sx = sum(x for x, _ in pts)
    sy = sum(y for _, y in pts)
    sxx = sum(x * x for x, _ in pts)
    sxy = sum(x * y for x, y in pts)
    denom = n * sxx - sx * sx
    if abs(denom) < 1e-12:
        return None
    slope = (n * sxy - sx * sy) / denom
    intercept = (sy - slope * sx) / n
    return slope, intercept


def compute(records, session_id):
    agent = [r for r in records if r.get("session_id") == session_id]
    agent = dedup_stream(agent)
    now_ts = datetime.now(timezone.utc).timestamp()

    def series(key, src):
        return [r.get(key) for r in src]

    # account limits are global — read them from every session's ticks in the
    # agent's time span (a concurrent handoff-overlap agent draws them down too)
    if agent:
        t0, t1 = agent[0]["_ts"], agent[-1]["_ts"]
        window = dedup_stream([r for r in records if t0 <= r["_ts"] <= t1])
    else:
        window = []

    last = agent[-1] if agent else (window[-1] if window else {})
    glast = window[-1] if window else last

    now = {
        "ctx_pct": last.get("ctx_pct"),
        "five_hour_pct": glast.get("five_hour_pct"),
        "seven_day_pct": glast.get("seven_day_pct"),
        "cost_usd": last.get("cost_usd"),
    }

    def reset_in_min(key):
        v = glast.get(key)
        return round((v - now_ts) / 60) if isinstance(v, (int, float)) else None

    resets = {
        "five_hour_in_min": reset_in_min("five_hour_resets_at"),
        "seven_day_in_min": reset_in_min("seven_day_resets_at"),
    }

    rates, forecast = {}, {}

    def trend(name, src, key, target):
        vals = series(key, src)
        if len(vals) < 2:
            return
        start = _last_reset_idx(vals)
        xs = [(src[i]["_ts"] - src[start]["_ts"]) / 3600.0 for i in range(start, len(vals))]
        ys = vals[start:]
        fit = _linfit(xs, ys)
        if not fit:
            return
        slope, _ = fit
        rates[f"{name}_pct_per_hour"] = round(slope, 2)
        cur = ys[-1]
        if cur is not None and slope > 1e-6 and cur < target:
            forecast[f"{name}_to_{int(target)}"] = round((target - cur) / slope * 60)
        else:
            forecast[f"{name}_to_{int(target)}"] = None

    trend("five_hour", window, "five_hour_pct", ACCT_BLOCK_PCT)
    trend("seven_day", window, "seven_day_pct", ACCT_BLOCK_PCT)
    trend("ctx", agent, "ctx_pct", CTX_FORECAST_TARGET)
    if agent:
        c_fit = _linfit([(r["_ts"] - agent[0]["_ts"]) / 3600.0 for r in agent],
                        [r.get("cost_usd") for r in agent])
        if c_fit:
            rates["cost_usd_per_hour"] = round(c_fit[0], 2)

    # verdict — thresholds are just the two module constants above.
    #  * a hard budget wall (5h/7d >= 90) forces a wait REGARDLESS of context —
    #    a fresh link with low ctx must not squeeze work in next to a reset;
    #  * 7d before 5h (an exhausted weekly limit blocks fully, a 5h reset won't lift it);
    #  * ctx >= 50 (budgets ok) means "time to hand the shift off".
    verdict = "ok"
    ctx = now["ctx_pct"]
    p7 = now["seven_day_pct"]
    p5 = now["five_hour_pct"]
    if isinstance(p7, (int, float)) and p7 >= ACCT_BLOCK_PCT:
        verdict = "wait_seven_day"
    elif isinstance(p5, (int, float)) and p5 >= ACCT_BLOCK_PCT:
        verdict = "wait_five_hour"
    elif isinstance(ctx, (int, float)) and ctx >= CTX_CHECKPOINT_PCT:
        verdict = "checkpoint"

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "session_id": session_id,
        "n_calls": len(agent),
        "now": now,
        "resets": resets,
        "rates": rates,
        "forecast_min": forecast,
        "verdict": verdict,
    }


def out_path_for(session_id, override=None):
    if override:
        return override
    d = os.path.join(LOGS_ROOT, session_id or "unknown")
    if os.path.isdir(d):
        return os.path.join(d, "analytics.json")
    return os.path.join(REPO_ROOT, ".claude", "analytics.json")


def run(session=None, out=None, do_print=False):
    records = load_records()
    sid = resolve_session(records, session)
    result = compute(records, sid)
    dest = out_path_for(sid, out)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    os.replace(tmp, dest)
    if do_print:
        json.dump(result, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
    return result, dest


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--session")
    ap.add_argument("--out")
    ap.add_argument("--print", action="store_true", dest="do_print")
    a = ap.parse_args()
    _, dest = run(a.session, a.out, a.do_print)
    if not a.do_print:
        print(f"wrote {dest}")


if __name__ == "__main__":
    main()
