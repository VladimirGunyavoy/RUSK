#!/usr/bin/env python3
"""Read this session's own latest usage_log.jsonl record — not just the
file's literal last line.

Why this exists (session 52): usage_log.jsonl is shared per PROJECT
directory, not per account — with two Anthropic accounts now alternating
on the same machine (CLAUDE_CONFIG_DIR switching, see AGENT_START.md /
CHAIN.md "Два аккаунта"), two `claude` processes can be open in the same
project at once, each appending its own records. `five_hour_pct` /
`five_hour_resets_at` are per-ACCOUNT — a naive `tail -1` can silently
return the OTHER account's reading when writes interleave, which is wrong
data, not just stale data.

The fix: every record already carries `session_id` (one process = one
account for its whole life), and Claude Code exports that same id to any
subprocess it spawns as the `CLAUDE_CODE_SESSION_ID` env var — so a script
invoked from within a session can always find ITS OWN latest record by
filtering on that, regardless of what else is writing to the file
concurrently. No new field/plumbing needed for correctness (an optional
`config_dir` field in the record, see statusline.py/.js, is for human
readability across accounts, not required to fix this).

Usage:
    python3 ~/claude-work/system/infra/tokens/last_usage.py            # this session's latest record, pretty JSON
    python3 ~/claude-work/system/infra/tokens/last_usage.py --line      # same, one compact JSON line (for scripting)

Falls back to the file's plain last line (old behaviour) if
CLAUDE_CODE_SESSION_ID isn't set (e.g. run outside Claude Code) or no
record matches it yet (e.g. very first statusLine tick of a brand new
session hasn't landed) — printed with a stderr note so the fallback is
never silent.
"""
import json
import os
import sys

SYSTEM_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # ~/claude-work/system
REPO_ROOT = os.path.abspath(os.environ.get("CHAIN_PROJECT") or os.getcwd())  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
LOG_PATH = os.path.join(REPO_ROOT, ".claude", "usage_log.jsonl")


def last_usage(log_path=LOG_PATH, session_id=None):
    """Return (record, fallback_used) — record is None if the file is empty/missing."""
    if session_id is None:
        session_id = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not os.path.exists(log_path):
        return None, False

    last_line = None
    last_match = None
    with open(log_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            last_line = line
            if session_id:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("session_id") == session_id:
                    last_match = line

    if session_id and last_match is not None:
        return json.loads(last_match), False
    if last_line is None:
        return None, False
    try:
        return json.loads(last_line), bool(session_id)
    except json.JSONDecodeError:
        return None, False


def main():
    as_line = "--line" in sys.argv[1:]
    rec, fallback = last_usage()
    if rec is None:
        print("last_usage: no records in usage_log.jsonl", file=sys.stderr)
        sys.exit(1)
    if fallback:
        print(
            f"last_usage: WARNING — no record matched CLAUDE_CODE_SESSION_ID="
            f"{os.environ.get('CLAUDE_CODE_SESSION_ID')!r}, showing file's plain last line "
            f"(session_id={rec.get('session_id')!r}) instead — may belong to a different account",
            file=sys.stderr,
        )
    if as_line:
        print(json.dumps(rec))
    else:
        print(json.dumps(rec, indent=2))


if __name__ == "__main__":
    main()
