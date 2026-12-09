#!/usr/bin/env python3
"""Append one line to an agent's own journal — computes the index and the current token snapshot
itself, so the agent never hand-tracks either (worker-5's index drifted out of sequence, 2026-09-16;
writing through a script instead of by hand removes that class of mistake entirely).

Format written (unchanged from ARCHITECTURE_CURRENT.md §Формат журнальной записи):
    IDX | HH:MM | 5ч%/ctx%/7д% | $сессии | статус

Usage:
    python3 ~/claude-work/system/infra/chain/journal_write.py <role> <name> "<статус одной строкой>"

Resolves its own session_id the same way ~/claude-work/system/infra/chain/pulse.py does — the sid file the agent wrote at start
(journals/_sentinel/sid_<role>-<name>.txt). If that file doesn't exist yet (agent hasn't done its
§Старт pulse-setup step, or is calling this before ever installing a pulse — fine, journal writes don't
require an active pulse), falls back to CLAUDE_CODE_SESSION_ID from the environment (works when called
directly inside the agent's own live session, not from cron).
"""
import json
import os
import sys
import time
from pathlib import Path

SYSTEM_ROOT = Path(__file__).resolve().parents[2]  # ~/claude-work/system
REPO_ROOT = Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()).resolve()  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
LOG_PATH = REPO_ROOT / ".claude" / "usage_log.jsonl"
CHAIN_DIR = REPO_ROOT  # journals/ лежит в корне myproject


def own_session_id(role: str, name: str) -> str | None:
    sid_file = CHAIN_DIR / "journals" / "_sentinel" / f"sid_{role}-{name}.txt"
    if sid_file.exists():
        sid = sid_file.read_text(encoding="utf-8").strip()
        if sid:
            return sid
    return os.environ.get("CLAUDE_CODE_SESSION_ID")


def last_snapshot(session_id: str) -> dict | None:
    """Last usage_log record for this exact session_id — ctx/5h/7d/cost, whatever it has now."""
    last = None
    try:
        with LOG_PATH.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("session_id") == session_id:
                    last = d
    except FileNotFoundError:
        pass
    return last


def next_index(journal_path: Path) -> int:
    if not journal_path.exists():
        return 1
    lines = [l for l in journal_path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    if not lines:
        return 1
    try:
        return int(lines[-1].split("|")[0].strip()) + 1
    except (IndexError, ValueError):
        return len(lines) + 1


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(__doc__)
        return 1
    _, role, name, status = argv

    journal_path = CHAIN_DIR / "journals" / role / f"{name}.log"
    journal_path.parent.mkdir(parents=True, exist_ok=True)

    sid = own_session_id(role, name)
    snap = last_snapshot(sid) if sid else None
    if snap:
        five_h = snap.get("five_hour_pct")
        ctx = snap.get("ctx_pct")
        seven_d = snap.get("seven_day_pct")
        cost = snap.get("cost_usd")
        pct = f"{five_h:.0f}%/{ctx:.0f}%/{seven_d:.0f}%" if None not in (five_h, ctx, seven_d) else "-/-/-"
        cost_s = f"${cost:.2f}" if cost is not None else "-"
    else:
        pct, cost_s = "-/-/-", "-"
        print(f"warning: no usage_log record found for session_id={sid!r} — writing без снапшота токенов",
              file=sys.stderr)

    idx = next_index(journal_path)
    line = f"{idx} | {time.strftime('%H:%M')} | {pct} | {cost_s} | {status}\n"
    with journal_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
    print(line, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
