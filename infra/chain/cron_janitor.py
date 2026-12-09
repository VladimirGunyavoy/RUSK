#!/usr/bin/env python3
"""Remove crontab lines of pulse.py / sentinel.py whose tmux session is gone (no tokens, meant for cron).

Why: a finished/killed agent's `pulse.py ...` / `sentinel.py ...` line keeps firing forever at a dead
session (error spam, wasted ticks). Each such line names its tmux sessions as `hop-*` arguments; if ANY of
them is not alive, the line is dead.

Grace against the spawn race (crontab line is added a moment before/after the tmux session exists): a line
is removed only after it was found dead on TWO consecutive runs (state: _sentinel/cron_janitor_state.json,
keyed by the exact line). One live sighting resets the counter. Only lines that mention pulse.py or
sentinel.py are looked at — reap_idle/account_watchdog and everything else are never touched.
If `tmux` itself fails (server down / not found) nothing is judged or removed.

  */5 * * * * cd <repo> && /usr/bin/python3 ~/claude-work/system/infra/chain/cron_janitor.py >> journals/_sentinel/cron_janitor.out 2>&1
  python3 ~/claude-work/system/infra/chain/cron_janitor.py --dry-run      # report only; never writes crontab/state
Testable via env CRON_JANITOR_CRONTAB_FILE (read/write that file instead of the real crontab).
"""
import json
import os
import re
import subprocess
import sys
import time

SYSTEM_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # ~/claude-work/system
REPO_ROOT = os.path.abspath(os.environ.get("CHAIN_PROJECT") or os.getcwd())  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
SENT = os.path.join(REPO_ROOT, "journals", "_sentinel")
STATE = os.path.join(SENT, "cron_janitor_state.json")
LOG = os.path.join(SENT, "cron_janitor.log")
TARGETS = ("~/claude-work/system/infra/chain/pulse.py", "~/claude-work/system/infra/chain/sentinel.py")
FAKE = os.environ.get("CRON_JANITOR_CRONTAB_FILE")


def read_crontab():
    if FAKE:
        return open(FAKE, encoding="utf-8").read() if os.path.exists(FAKE) else ""
    r = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def write_crontab(text):
    if FAKE:
        open(FAKE, "w", encoding="utf-8").write(text)
        return
    subprocess.run(["crontab", "-"], input=text, text=True, check=True)


def live_sessions():
    r = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return set(r.stdout.split())


def sessions_of(line):
    return re.findall(r"(?<![\w-])(hop-[\w.-]+)", line.split("&&", 1)[-1].split(">>", 1)[0])


def log(msg):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(f"{time.strftime('%F %T')} {msg}\n")


def main():
    dry = "--dry-run" in sys.argv
    live = live_sessions()
    if live is None:
        print("tmux unavailable — nothing judged")
        return 0
    try:
        state = json.load(open(STATE, encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    lines, out, new_state, removed = read_crontab().splitlines(), [], {}, []
    for line in lines:
        if line.lstrip().startswith("#") or not any(t in line for t in TARGETS):
            out.append(line)
            continue
        sess = sessions_of(line)
        dead = [s for s in sess if s not in live]
        if not sess or not dead:
            out.append(line)
            continue
        strikes = state.get(line, 0) + 1
        if strikes >= 2:
            removed.append((line, dead))
        else:
            new_state[line] = strikes
            out.append(line)
            print(f"dead session(s) {dead}, strike {strikes}/2: {line[:100]}")
    if removed:
        for line, dead in removed:
            msg = f"REMOVED (dead {dead}): {line}"
            print(msg)
            if not dry:
                log(msg)
        if not dry:
            write_crontab("\n".join(out) + "\n")
    if not dry:
        with open(STATE, "w", encoding="utf-8") as fh:
            json.dump(new_state, fh)
    return 0


if __name__ == "__main__":
    sys.exit(main())
