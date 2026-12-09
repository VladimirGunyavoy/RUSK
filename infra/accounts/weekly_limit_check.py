#!/usr/bin/env python3
"""Cron safety net: alert when any account's 7-day usage limit crosses a threshold.

Found 2026-09-17 (user): seven_day_pct was tracked in every token_stats.md entry and
every last_usage.py call this whole session, but nothing ever treated crossing 100%
as an actionable event -- it just sat there in logs nobody was scanning for exactly
that. Three agents (meta-9, worker-10, watcher-3) ended up on the same account with
no CLAUDE_CONFIG_DIR override, all silently in usage overage together, unnoticed for
at least ~1.5h. This script is the automated "notice" that was missing.

Reads each ~/.claude*/usage_log.jsonl, takes the last VALID line (a shared log file
can have another session's line last -- see AGENT_START.md interleaving note), checks
seven_day_pct, and on a stale/malformed tail scans backward a bit to find one.

Cheap, no tokens -- meant for cron, same spirit as ~/claude-work/system/infra/chain/reap_idle.py.

Usage:
    */10 * * * * cd <worktree> && python3 ~/claude-work/system/infra/accounts/weekly_limit_check.py \
        >> journals/_sentinel/weekly_limit_check.log 2>&1
"""
import os
import glob
import json
import time
from pathlib import Path

SYSTEM_ROOT = Path(__file__).resolve().parents[2]  # ~/claude-work/system
REPO_ROOT = Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()).resolve()  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
TICK_LOG = REPO_ROOT / ".llm" / "chain" / "tick.log"
STATE_DIR = Path("/tmp")
WARN_PCT = 95
ALERT_PCT = 100


def last_valid_record(path: Path, lookback: int = 20) -> dict | None:
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None
    for line in reversed(lines[-lookback:]):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "seven_day_pct" in d:
            return d
    return None


def main() -> int:
    for path_str in sorted(glob.glob("/home/*/.claude*/usage_log.jsonl")):
        path = Path(path_str)
        account = path.parent.name
        rec = last_valid_record(path)
        if rec is None:
            continue
        pct = rec.get("seven_day_pct")
        if pct is None:
            continue

        state_file = STATE_DIR / f".weekly_limit_alerted_{account}"
        already_alerted = state_file.exists()

        if pct >= ALERT_PCT and not already_alerted:
            state_file.write_text(str(time.time()))
            msg = (f"{time.strftime('%H:%M:%S')} EVENT account {account} seven_day_pct={pct}% "
                   f"(>= {ALERT_PCT}) -- usage overage, real money being spent beyond included "
                   f"quota until 7-day window resets; NEEDS-HUMAN if this should be capped\n")
            print(msg, end="")
            try:
                with open(TICK_LOG, "a") as fh:
                    fh.write(msg)
            except OSError:
                pass
        elif pct < WARN_PCT and already_alerted:
            state_file.unlink(missing_ok=True)  # window reset, re-arm for next time
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
