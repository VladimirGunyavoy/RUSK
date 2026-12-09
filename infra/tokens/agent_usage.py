#!/usr/bin/env python3
"""Cheap 5h%/ctx%/$/account read for ANOTHER agent's tmux session — no usage_log.jsonl
grepping across account dirs (that requires knowing which account dir the other agent's
session lives in, and guessing wrong wastes calls — found meta-9, 2026-09-17).

The statusline hook already renders exactly these numbers at the bottom of the pane;
this just captures that one line and parses it. Cheaper and simpler than reconstructing
it from usage_log.jsonl, and works regardless of which account the target session is on.

Usage:
    py -3 ~/claude-work/system/infra/tokens/agent_usage.py worker-9        # session "hop-worker-9"
    py -3 ~/claude-work/system/infra/tokens/agent_usage.py hop-worker-9     # full tmux name also accepted
"""
import re
import subprocess
import sys

STATUS_RE = re.compile(
    r"(?P<model>[\w. ]+?)\s*\|\s*(?P<account>[\w.-]+)\s*\|\s*(?P<project>[\w.-]+)\s*\|\s*"
    r"\$(?P<cost>[\d.]+)\s*\|\s*ctx\s*(?P<ctx>\d+)%"
    r"(?:\s*\|\s*5h\s*(?P<five_hour>\d+)%(?:\s*\(reset\s*(?P<reset>[^)]+)\))?)?"
)


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: agent_usage.py <agent-name-or-hop-session>", file=sys.stderr)
        return 2
    name = sys.argv[1]
    session = name if name.startswith("hop-") else f"hop-{name}"

    r = subprocess.run(["tmux", "capture-pane", "-p", "-t", session], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"no such tmux session: {session}", file=sys.stderr)
        return 1

    for line in reversed(r.stdout.splitlines()):
        m = STATUS_RE.search(line)
        if m:
            d = m.groupdict()
            print(f"account={d['account']} cost_usd={d['cost']} ctx_pct={d['ctx']} "
                  f"five_hour_pct={d['five_hour'] or '?'} reset={d['reset'] or '?'}")
            return 0

    print(f"status line not found in {session} pane (session may be mid-turn or scrolled)", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
