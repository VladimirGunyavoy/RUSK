#!/usr/bin/env python3
"""Append one line to this session's task log — a lightweight, per-task
(not per-subtask) checkpoint of "what am I doing" + a token/cost reading at
that moment, so a session's cost can later be broken down by task instead of
only by whole-session start/end (see ~/claude-work/system/infra/tokens/SESSION_COST_MODEL.md, and
state/token_stats.md's T_START/T_AFTER_ROUTINE/T_BEFORE_END/T_END, which are
the coarse session-level version of this same idea).

Usage:
    py -3 ~/claude-work/system/infra/chain/task_log.py <session_num> "<message>"

<session_num> is the project's own session number (as used throughout
.llm/, e.g. "сессия 51") — passed explicitly, not auto-detected: keeps this
script simple, and the agent calling it already knows its own session
number from context.

Appends to sessions_task_log/session_<N>.md (created with a one-line header
on the first call of a session). Reads the current 5h%/ctx%/cost from
.claude/usage_log.jsonl via ~/claude-work/system/infra/tokens/last_usage.py — THIS session's own latest
record (filtered by $CLAUDE_CODE_SESSION_ID), not just the file's last
line, so it stays correct when a second Anthropic account is open in the
same project folder writing to the same log (see last_usage.py's docstring)
— so the agent never copies numbers by hand.

Call it at task boundaries ("начал: <task>" / "закончил: <task>"), not
per subtask/tool-call — that's what state/token_stats.md's coarser
session-level checkpoints are for; this is the level in between.

Always on, every session (interactive or autonomous chain link) — see
AGENT_START.md's "task_log.py" section. The start/end routines count as
tasks too: AGENT_START_ROUTINE.md calls this right after T_START ("начал:
стартовая рутина") and right after T_AFTER_ROUTINE ("закончил: стартовая
рутина"), so a session's log naturally opens with its routine entries
before any real task; AGENT_END_ROUTINE.md does the same around
T_BEFORE_END/T_END at the close. token_stats.md keeps recording the same
four checkpoints in its own table too (intentional duplication, for
cross-session trend analysis) — this file is the per-session, real-time
detail underneath it, not a replacement.
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tokens"))  # last_usage
from last_usage import last_usage  # noqa: E402 — session-aware, see last_usage.py

SYSTEM_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # ~/claude-work/system
REPO_ROOT = os.path.abspath(os.environ.get("CHAIN_PROJECT") or os.getcwd())  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
OUT_DIR = os.path.join(REPO_ROOT, "sessions_task_log")


def main():
    if len(sys.argv) < 3:
        print('usage: task_log.py <session_num> "<message>"', file=sys.stderr)
        sys.exit(1)
    session_num, message = sys.argv[1], sys.argv[2]

    rec, fallback = last_usage()
    rec = rec or {}
    if fallback:
        print(
            f"task_log: WARNING — no usage_log record matched this session, "
            f"showing file's last line instead (session_id={rec.get('session_id')!r}) "
            f"— may belong to a different account",
            file=sys.stderr,
        )
    five_h, ctx, cost = rec.get("five_hour_pct"), rec.get("ctx_pct"), rec.get("cost_usd")
    if five_h is not None and ctx is not None and cost is not None:
        stamp = f"5h{five_h:.0f}%/ctx{ctx:.0f}%/${cost:.2f}"
    else:
        stamp = "no data"

    os.makedirs(OUT_DIR, exist_ok=True)
    out_path = os.path.join(OUT_DIR, f"session_{session_num}.md")
    is_new = not os.path.exists(out_path)
    with open(out_path, "a", encoding="utf-8") as f:
        if is_new:
            f.write(f"# Задачи сессии {session_num}\n\n"
                    "Средне-уровневый лог: что делали, сколько токенов/денег было "
                    "в этот момент. Пишет `~/claude-work/system/infra/chain/task_log.py`, вызывает агент по "
                    "ходу сессии на границах задач (не подзадач).\n\n")
        f.write(f"- {datetime.now().strftime('%H:%M:%S')} · {stamp} · {message}\n")
    # English-only stdout: Windows console (cp1252) chokes on Cyrillic (see
    # issues.md's resolved list) — the file itself is UTF-8 and fine.
    print(f"task_log: appended to {out_path} ({stamp})")


if __name__ == "__main__":
    main()
