#!/usr/bin/env python3
"""Reap tmux hop-<role> sessions whose agent marked itself finished AND has
been inactive for a while — simpler, more robust sibling of reap_idle.py.

reap_idle.py decides "idle" by scraping the pane's last "❯" line for empty
content. That heuristic silently stopped working (last successful reap
2026-09-24 20:05, per reap_idle.log) — most likely because some finished
sessions have stray unsent text sitting in their input box (same class of
bug as the "message delivered via tmux send-keys but Enter didn't land"
grabля documented in LAPTOP_ROUTINE.md/WORKER_ROUTINE.md), which makes the
last "❯" line non-empty forever, so the idle-timer file in /tmp is never
created and the session is never reaped. Meanwhile every worker/fixer
session ever marked finished just keeps running (found 2026-09-25 02:1x:
worker-28..48 all still alive, days old, hub load average 119 on a 4-core
box, swap 100% full — direct cause of "хаб захлебнулся").

This script sidesteps pane-scraping entirely: "old" = a
journals/_sentinel/finished_<agent> marker file exists AND its
mtime is older than --min-idle-min (default 60, per user's own definition
2026-09-25: "старой будем называть сессию которая 1 час не активна и ее
агент пометил, что он закончил, а не ушел в idle"). A session that only
went idle (no finished_ marker — see reap_idle.py's docstring on why that
distinction matters: fixer between tasks, a link mid-wakeup) is NEVER
touched here, exactly like reap_idle.py.

Usage:
    */10 * * * * cd <worktree> && python3 ~/claude-work/system/infra/chain/reap_finished_sessions.py \
        >> journals/_sentinel/reap_finished_sessions.log 2>&1
    python3 ~/claude-work/system/infra/chain/reap_finished_sessions.py --dry-run   # list candidates only
    python3 ~/claude-work/system/infra/chain/reap_finished_sessions.py --min-idle-min 30
"""
import os
import argparse
import subprocess
import sys
import time
from pathlib import Path

SYSTEM_ROOT = Path(__file__).resolve().parents[2]  # ~/claude-work/system
REPO_ROOT = Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()).resolve()  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
SENTINEL_DIR = REPO_ROOT / "journals" / "_sentinel"


def tmux_sessions() -> set[str]:
    r = subprocess.run(["tmux", "ls", "-F", "#{session_name}"], capture_output=True, text=True)
    return {s for s in r.stdout.splitlines() if s.startswith("hop-")}


def finished_markers() -> list[Path]:
    return sorted(SENTINEL_DIR.glob("finished_*"))


def marker_to_session(marker: Path) -> str:
    # "finished_worker-28" -> "hop-worker-28"; tolerates the one known legacy
    # double-prefixed marker ("finished_worker-worker-15" -> agent name
    # "worker-worker-15") by also trying the de-duplicated form as a fallback.
    return "hop-" + marker.name[len("finished_"):]


def dedup_prefix_fallback(session: str) -> str | None:
    # "hop-worker-worker-15" -> "hop-worker-15"
    parts = session.split("-")
    if len(parts) >= 3 and parts[1] == parts[2]:
        return "-".join([parts[0], parts[1]] + parts[3:])
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-idle-min", type=float, default=60.0,
                     help="marker file age threshold in minutes (default 60, per user 2026-09-25)")
    ap.add_argument("--dry-run", action="store_true", help="list what would be reaped, kill nothing")
    args = ap.parse_args()

    live = tmux_sessions()
    now = time.time()
    reaped = 0
    for marker in finished_markers():
        session = marker_to_session(marker)
        if session not in live:
            fb = dedup_prefix_fallback(session)
            if fb and fb in live:
                session = fb
            else:
                continue  # already gone (or a laptop marker — laptop sessions aren't on the hub)
        age_min = (now - marker.stat().st_mtime) / 60
        if age_min < args.min_idle_min:
            continue
        if args.dry_run:
            print(f"{time.strftime('%F %T')} | WOULD REAP {session} (finished {age_min:.0f}m ago)")
            continue
        subprocess.run(["tmux", "kill-session", "-t", session])
        print(f"{time.strftime('%F %T')} | reaped {session} (finished-marker {age_min:.0f}m old)")
        reaped += 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
