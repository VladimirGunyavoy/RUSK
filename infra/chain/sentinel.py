#!/usr/bin/env python3
"""Server-side sentinel — no agent, no tokens. Cron-run on the hub, cheap
enough to run often (see ARCHITECTURE_CURRENT.md §Серверный сторож).

One class, `Watchdog`, parameterized per relationship (who watches whom):
  Watchdog(watcher_role="watcher", watcher_name=..., watcher_session=...,
           watched_role="worker",  watched_name=...,  watched_session=...)
checks the WATCHED agent's journal for staleness. Two independent things happen once stale:
  1. escalation ping-cycle to the WATCHER (symmetric at both levels, user 2026-09-16): every 3 min;
     on the 5th unanswered ping (~15 min) declare the WATCHED agent dead, save its transcript, and
     let the caller (day_tick-style launcher) spawn a replacement fed that transcript.
  2. **direct nudge to the WATCHED agent itself, every 1 min** (user 2026-09-17 — an agent deep in a
     long tool-call chain can go quiet past its own pulse cadence without actually being stuck; a
     cheap 1-min text nudge lands in its input and gets picked up the moment it's between tool calls,
     often resolving it faster than waiting on the watcher to notice and go check). Does not count
     toward the 5-ping dead-declaration — that escalation path is unchanged, this just runs alongside it.

This script only detects + pings + (on the 5th miss) saves the transcript
and marks the agent dead in its own state file — it does NOT itself launch
the replacement (that needs account-picking / model choice, see
~/claude-work/system/infra/accounts/pick_account.py and the existing day_tick.sh launch_link pattern);
call sites should check the dead-marker file and act on it.

Usage (crontab, cheap — safe to run every 1-2 min):
    */2 * * * * python3 ~/claude-work/system/infra/chain/sentinel.py watcher watcher-1 hop-watcher-1 worker worker-5 hop-worker-5
    */2 * * * * python3 ~/claude-work/system/infra/chain/sentinel.py meta meta-6 hop-meta-6 watcher watcher-1 hop-watcher-1
"""
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SYSTEM_ROOT = Path(__file__).resolve().parents[2]  # ~/claude-work/system
REPO_ROOT = Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()).resolve()  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
CHAIN_DIR = REPO_ROOT  # journals/ лежит в корне myproject
sys.path.insert(0, str(SYSTEM_ROOT / "infra" / "machines"))
sys.path.insert(0, str(SYSTEM_ROOT / "infra" / "chain"))
import machine  # noqa: E402 — current_worker() для `auto`
import cron_guard  # noqa: E402 — сигнал «ПАДАЕТ» при 3 падениях подряд

# same statusline pattern as ~/claude-work/system/infra/tokens/agent_usage.py — reused here (not imported, to keep this
# script standalone/dependency-free for cron) to tell "silent because rate-limited, will resume
# on its own at reset" apart from "silent because actually stuck". Learned the hard way
# (watcher-6, 2026-09-17 23:0x): worker-14 hit its 5h session limit, couldn't respond at all
# (Claude itself refuses the turn), sentinel kept nudging/pinging anyway and declared it dead
# and killed the tmux session ~8 minutes before the window's own reset would have unstuck it.
STATUS_RE = re.compile(r"5h\s*(?P<five_hour>\d+)%(?:\s*\(reset\s*(?P<reset>[^)]+)\))?")
SESSION_LIMIT_RE = re.compile(r"hit your session limit")

CADENCE_MIN = {"worker": 10, "watcher": 30, "dispatcher": 30, "meta": 45}
STALE_MULT = 1.75          # "1.5-2x its own cadence" -> midpoint
PING_EVERY_MIN = 3
PING_MAX = 5                # 5th unanswered ping -> declare dead
NUDGE_EVERY_MIN = 1        # direct ping to the watched agent itself, uncapped, alongside escalation


def _deliver_to_pane(session: str, msg: str) -> None:
    """tmux send-keys -l (types the text) → sleep 1 → Enter → sleep 0.5 → C-m. Enter (the tmux
    key name) has been seen to silently fail to submit on a live pane (2026-09-24, meta-1: a
    fixer got a task stuck typed-but-unsent until the next pulse merged with it) — C-m afterwards
    is a cheap, harmless-if-redundant second attempt. Same helper as ~/claude-work/system/infra/machines/laptop/msg_laptop.py."""
    subprocess.run(["tmux", "send-keys", "-t", session, "-l", msg])
    time.sleep(1)
    subprocess.run(["tmux", "send-keys", "-t", session, "Enter"])
    time.sleep(0.5)
    subprocess.run(["tmux", "send-keys", "-t", session, "C-m"])


class Watchdog:
    def __init__(self, watcher_role, watcher_name, watcher_session,
                 watched_role, watched_name, watched_session):
        self.watcher_role, self.watcher_name, self.watcher_session = watcher_role, watcher_name, watcher_session
        self.watched_role, self.watched_name, self.watched_session = watched_role, watched_name, watched_session

    def journal_path(self) -> Path:
        return CHAIN_DIR / "journals" / self.watched_role / f"{self.watched_name}.log"

    def state_path(self) -> Path:
        d = CHAIN_DIR / "journals" / "_sentinel"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"pingstate_{self.watched_role}-{self.watched_name}.txt"

    def nudge_state_path(self) -> Path:
        d = CHAIN_DIR / "journals" / "_sentinel"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"nudgestate_{self.watched_role}-{self.watched_name}.txt"

    def dead_marker_path(self) -> Path:
        return CHAIN_DIR / "journals" / "_sentinel" / f"DEAD_{self.watched_role}-{self.watched_name}"

    def _log(self, msg: str) -> None:
        p = CHAIN_DIR / "journals" / "_sentinel" / "sentinel.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().strftime('%F %T')} | {msg}\n")

    def age_min(self) -> float | None:
        jp = self.journal_path()
        if not jp.exists():
            return None
        return (time.time() - jp.stat().st_mtime) / 60

    def watched_at_session_limit(self) -> bool:
        """True if the watched agent's own pane shows it's hit its 5h session limit (statusline
        `5h 100%`, or Claude's own "hit your session limit" refusal text) — silence here is
        expected and self-resolving at the window's reset, not a stuck/dead agent. Best-effort:
        a capture-pane failure (session already gone) reads as False, same as "don't know"."""
        try:
            r = subprocess.run(["tmux", "capture-pane", "-p", "-S", "-40", "-t", self.watched_session],
                                capture_output=True, text=True, timeout=10)
        except Exception:
            return False
        if r.returncode != 0:
            return False
        text = r.stdout
        if SESSION_LIMIT_RE.search(text):
            return True
        m = None
        for line in reversed(text.splitlines()):
            m = STATUS_RE.search(line)
            if m:
                break
        return bool(m and m.group("five_hour") and int(m.group("five_hour")) >= 100)

    def cron_alive(self) -> bool:
        """Own pulse script actually ran recently — mtime of the delivery log
        it writes on every send (~/claude-work/system/infra/chain/pulse.py). Distinct from journal
        staleness: a script that stopped firing looks identical to an agent
        that stopped writing unless this is checked separately."""
        p = CHAIN_DIR / "journals" / "_sentinel" / f"pulse_{self.watched_role}-{self.watched_name}.log"
        if not p.exists():
            return False
        age = (time.time() - p.stat().st_mtime) / 60
        return age < CADENCE_MIN.get(self.watched_role, 30) * STALE_MULT

    def check(self) -> None:
        if self.dead_marker_path().exists():
            return  # already escalated, waiting for a replacement to be spawned
        fin = CHAIN_DIR / "journals" / "_sentinel" / f"finished_{self.watched_name}"
        seen = CHAIN_DIR / "journals" / "_sentinel" / f"finishedlog_{self.watched_role}-{self.watched_name}.txt"
        if fin.exists():
            # агент сдал смену: молчание журнала ожидаемо, не нуджить/не пинговать/не убивать (cron-строка
            # сторожа может ещё указывать на него до пульса dispatcher'а). Пишем в лог раз на агента.
            if not seen.exists():
                self._log(f"{self.watched_role}-{self.watched_name} has finished_ marker — not watching")
                seen.write_text("1")
            return
        seen.unlink(missing_ok=True)
        pulse_log = CHAIN_DIR / "journals" / "_sentinel" / f"pulse_{self.watched_role}-{self.watched_name}.log"
        if pulse_log.exists() and not self.cron_alive():  # файла нет = старт звена, шум не пишем
            self._log(f"pulse script for {self.watched_role}-{self.watched_name} hasn't fired recently — "
                       f"cron/scheduler itself may be dead, not the agent; alerting meta")
        age = self.age_min()
        stale_after = CADENCE_MIN.get(self.watched_role, 30) * STALE_MULT
        if age is None or age < stale_after:
            self._reset_pings()
            return
        if self.watched_at_session_limit():
            self._log(f"{self.watched_role}-{self.watched_name} stale ({age:.0f}m) but at its 5h session "
                       f"limit — not nudging/pinging/killing, will resume on its own at reset")
            return
        self._nudge_watched()
        self._ping()

    def _reset_pings(self) -> None:
        if self.state_path().exists():
            self.state_path().unlink()
        if self.nudge_state_path().exists():
            self.nudge_state_path().unlink()

    def _nudge_watched(self) -> None:
        """Cheap direct poke to the watched agent — independent of the watcher-escalation
        ping-cycle below, no cap, stops as soon as the journal moves again (_reset_pings)."""
        p = self.nudge_state_path()
        last_ts = float(p.read_text().split()[0]) if p.exists() else 0
        now = time.time()
        if last_ts and (now - last_ts) < NUDGE_EVERY_MIN * 60:
            return
        p.write_text(str(now))
        msg = (f"Сторож: молчишь {self.age_min():.0f} мин (твой журнал не обновлялся) — если занят "
               f"долгой цепочкой тулов, это не проблема, но при первой возможности допиши строку в "
               f"journals/{self.watched_role}/{self.watched_name}.log, иначе {self.watcher_role} "
               f"получит эскалацию через сторожа.")
        _deliver_to_pane(self.watched_session, msg)
        self._log(f"nudged {self.watched_session} directly ({self.watched_role}-{self.watched_name} "
                   f"silent {self.age_min():.0f}m)")

    def _ping_count(self) -> int:
        p = self.state_path()
        return int(p.read_text().split()[0]) if p.exists() else 0

    def _last_ping_ts(self) -> float:
        p = self.state_path()
        if not p.exists():
            return 0
        parts = p.read_text().split()
        return float(parts[1]) if len(parts) > 1 else 0

    def _ping(self) -> None:
        count = self._ping_count()
        last_ts = self._last_ping_ts()
        now = time.time()
        if last_ts and (now - last_ts) < PING_EVERY_MIN * 60:
            return  # not due yet
        count += 1
        self.state_path().write_text(f"{count} {now}")
        if count > PING_MAX:
            self._declare_dead()
            return
        msg = (f"Сторож: {self.watched_role} {self.watched_name} молчит "
               f"{self.age_min():.0f} мин (пинг {count}/{PING_MAX}). Проверь и разбуди/сообщи меньше через 3 мин.")
        _deliver_to_pane(self.watcher_session, msg)
        self._log(f"pinged {self.watcher_session} about silent {self.watched_role}-{self.watched_name} "
                   f"(ping {count}/{PING_MAX})")

    def _declare_dead(self) -> None:
        transcript_dir = CHAIN_DIR / "journals" / "_sentinel" / "dead_transcripts"
        transcript_dir.mkdir(parents=True, exist_ok=True)
        out = transcript_dir / f"{self.watched_role}-{self.watched_name}_{int(time.time())}.txt"
        r = subprocess.run(["tmux", "capture-pane", "-p", "-S", "-", "-t", self.watched_session],
                            capture_output=True, text=True)
        out.write_text(r.stdout)
        self.dead_marker_path().write_text(str(out))
        subprocess.run(["tmux", "kill-session", "-t", self.watched_session])
        msg = (f"Сторож: {self.watched_role} {self.watched_name} не отвечал {PING_MAX} пингов подряд "
               f"(~{PING_MAX * PING_EVERY_MIN} мин) — считаю мёртвым, транскрипт сохранён в {out}, "
               f"сессия закрыта. Подними нового {self.watched_role} и скорми ему этот файл.")
        _deliver_to_pane(self.watcher_session, msg)
        self._log(f"declared {self.watched_role}-{self.watched_name} dead, transcript {out}, session killed")
        self._reset_pings()


def main(argv: list[str]) -> int:
    if len(argv) != 7:
        print(__doc__)
        return 1
    _, wr_role, wr_name, wr_sess, wd_role, wd_name, wd_sess = argv
    if wd_name == "auto" or wd_sess == "auto":
        # auto: все активные агенты роли wd_role из .llm/chain/JOURNAL.md (по одному на линию), у каждого свой Watchdog/pingstate; активных нет — сторож молчит
        curs = machine.current_agents(CHAIN_DIR / ".llm" / "chain" / "JOURNAL.md", wd_role)
        for cur in curs:
            Watchdog(wr_role, wr_name, wr_sess, wd_role, cur if wd_name == "auto" else wd_name,
                     f"hop-{cur}" if wd_sess == "auto" else wd_sess).check()
        return 0
    Watchdog(wr_role, wr_name, wr_sess, wd_role, wd_name, wd_sess).check()
    return 0


if __name__ == "__main__":
    sys.exit(cron_guard.guarded("sentinel.py", sys.argv[1:3], lambda: main(sys.argv)))
