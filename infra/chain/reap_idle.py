#!/usr/bin/env python3
"""Reap tmux sessions of agents that already finished (handed off / were
decommissioned) and are just sitting idle at an empty prompt — root cause of
a "zombie" that lingers on ~/claude-work/system/infra/plots/agents_plot.py (the plot correctly shows
any process that's still alive; an agent nobody killed after handoff is
genuinely still alive, so it correctly keeps appearing — see
ARCHITECTURE_CURRENT.md, this isn't a plotting bug).

Old protocol relied on a human/meta noticing "idle >1h after handoff" and
killing it by hand (day-1/day-2/meta-2/... in meta-5's handoff). This
automates that — but ONLY on an EXPLICIT marker, not by inference (a bare
"crontab doesn't mention it" heuristic would wrongly reap an idle `fixer`,
which by design has no crontab entry at all while waiting between tasks —
see ARCHITECTURE_CURRENT.md §Роль fixer). Each routine's §Финиш/§Смена ends
with:
    touch journals/_sentinel/finished_<role>-<name>
which is the ONLY thing this script looks for. A session without that
marker is never touched, however idle it looks — an agent legitimately
waiting (fixer between tasks, a link mid-ScheduleWakeup-equivalent) must
never be killed by inference.

A reap candidate is a hop-<session> tmux session whose marker file exists
AND whose pane prompt is empty and not mid-turn (no "esc to interrupt" /
"Running…" / spinner). Порога «> N сессий» нет (с 2026-11-18): сданная и молчащая IDLE_GRACE_MIN сессия убирается всегда. Grace period IDLE_GRACE_MIN avoids racing a session
that just touched its marker seconds ago.

**Revived-after-finished exception (user 2026-09-17):** a session can be marked
`finished_*` (handoff done, successor already running) and then somehow go
BUSY again — a queued message got answered, a cron pulse still points at it,
whatever the cause. Letting it keep working would duplicate/conflict with its
successor and burn budget nobody's watching. But the ask was explicitly
**pause, not delete** — its pane/transcript may be needed later, so this
sends SIGSTOP to the pane's whole process group (freezes it in place, tmux
session and scrollback untouched, resumable by hand with `os.killpg(pgid, SIGCONT)` if the
data's ever needed) instead of `kill-session`. Logged to both this script's
own log and `tick.log` (as EVENT, so meta's срез checklist picks it up
without a separate check) — a human/meta decides whether to resume or drop it.

Cheap, no tokens — meant for cron, same spirit as ~/claude-work/system/infra/chain/sentinel.py.

Usage:
    */5 * * * * cd <worktree> && python3 ~/claude-work/system/infra/chain/reap_idle.py >> journals/_sentinel/reap_idle.log 2>&1
"""
import fcntl
import functools
import os
import signal
import re
import subprocess
import sys
import time
from pathlib import Path

SYSTEM_ROOT = Path(__file__).resolve().parents[2]  # ~/claude-work/system
REPO_ROOT = Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()).resolve()  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
SENTINEL_DIR = REPO_ROOT / "journals" / "_sentinel"

IDLE_GRACE_MIN = 60   # слово пользователя 2026-12-09: «пусть умирают только если они молчат хотя бы час» (было 15; fixer-27 убит через 20 мин тишины)


def tmux_sessions() -> list[str]:
    r = subprocess.run(["tmux", "ls", "-F", "#{session_name}"], capture_output=True, text=True)
    return [s for s in r.stdout.splitlines() if s.startswith("hop-")]


PRUNE = {".git", "node_modules", "site-packages", "__pycache__", "wandb", "runs"}


@functools.lru_cache(maxsize=None)
def sentinel_dirs() -> tuple[Path, ...]:
    """Один обход за запуск, без venv и результатов прогонов. Прежний glob("**/…") на каждую сессию шёл дольше
    5 мин — копии из cron копились (07.12: 28 штук, старшая с 22.11)."""
    found = [SENTINEL_DIR]
    for root, dirs, _ in os.walk(Path.home() / "claude-work" / "projects"):
        dirs[:] = [d for d in dirs if d not in PRUNE and "venv" not in d]
        if os.path.basename(root) == "journals" and "_sentinel" in dirs:
            found.append(Path(root) / "_sentinel")
    return tuple(found)


def has_finished_marker(session: str) -> bool:
    # marker filename mirrors the tmux session name exactly, minus the "hop-" prefix
    # (e.g. session "hop-worker-5" -> marker "finished_worker-5") — no role-name guessing.
    agent_name = session[len("hop-"):]
    # общий механизм (слово пользователя 2026-11-11, хаб умер от 51 сессии): метка ищется в _sentinel ВСЕХ проектов хаба,
    # а не только того, из чьей папки запущен cron — иначе сессии проекта без своей cron-строки не убираются никогда.
    return any((d / f"finished_{agent_name}").exists() for d in sentinel_dirs())


def has_keep_marker(session: str) -> bool:
    """keep_<имя> сильнее finished_ (meta-4/fixer-17, 07.12: worker-s1 убит reap_idle при стоящем keep_). Старше 24 ч — забота watchdog (событие), не убийство."""
    agent_name = session[len("hop-"):]
    return any((d / f"keep_{agent_name}").exists() for d in sentinel_dirs())


def pane_pgid(session: str) -> int | None:
    r = subprocess.run(["tmux", "list-panes", "-t", session, "-F", "#{pane_pid}"],
                        capture_output=True, text=True)
    pid = r.stdout.strip().splitlines()[0] if r.stdout.strip() else None
    if not pid:
        return None
    r2 = subprocess.run(["ps", "-o", "pgid=", "-p", pid], capture_output=True, text=True)
    pgid = r2.stdout.strip()
    return int(pgid) if pgid.isdigit() else None


def already_stopped(pgid: int) -> bool:
    r = subprocess.run(["ps", "-o", "stat=", "-g", str(pgid)], capture_output=True, text=True)
    states = r.stdout.split()
    return bool(states) and all("T" in s for s in states)


def pause_revived(session: str) -> None:
    pgid = pane_pgid(session)
    if pgid is None:
        return
    if already_stopped(pgid):
        return  # already paused earlier run, nothing new to log
    if pgid <= 1:
        return
    os.killpg(pgid, signal.SIGSTOP)   # НЕ /bin/kill: procps `kill -STOP -1581367` разбирает как -1 и морозит все процессы пользователя (хаб, 07.12)
    msg = (f"{time.strftime('%F %T')} | PAUSED {session} (pgid {pgid}) — marked finished but went busy "
           f"again; SIGSTOP'd the whole process group, session/data untouched, resume with "
           f"python3 -c 'import os,signal; os.killpg({pgid}, signal.SIGCONT)' if needed")
    print(msg)
    D = REPO_ROOT / ".llm" / "chain"
    try:
        with open(D / "tick.log", "a") as fh:
            fh.write(f"{time.strftime('%H:%M:%S')} EVENT {session} revived after finished-marker — "
                     f"paused (pgid {pgid}), not killed, see reap_idle.log\n")
    except OSError:
        pass


def capture(session: str) -> str | None:
    r = subprocess.run(["tmux", "capture-pane", "-e", "-p", "-t", session], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def is_definitely_busy(pane: str) -> bool:
    """Only trust the ONE unambiguous marker: "esc to interrupt" shows only while a turn is actively
    streaming. An earlier version matched cutesy-verb labels too ("Worked for", "Churned for", ...) —
    those are past-tense DONE labels ("✻ Worked for 3s · done 2:06 AM") that persist in an idle pane's
    scrollback forever. That bug both (a) paused 5 genuinely-idle finished sessions the first time
    the pause feature ran (2026-09-17, caught immediately, all resumed with SIGCONT) and (b), separately,
    permanently blocked reaping of any finished session that ever did work — watcher-1/meta-7/worker-6
    sat alive for hours past their finished-marker + truly-empty prompt for exactly this reason."""
    return "esc to interrupt" in pane


def prompt_empty_and_idle(pane: str) -> bool:
    # No is_busy() gate here — caller already checked is_definitely_busy(); the ambiguous cutesy-verb
    # markers ("Worked for Xs · done HH:MM") persist in scrollback forever after a completed turn, so
    # gating on them here would permanently block reaping any session that ever did work (found
    # 2026-09-17: watcher-1/meta-7/worker-6 stuck alive for hours despite finished-marker + truly-empty
    # prompt, purely because "Worked for" matched somewhere above the prompt).
    lines = [l for l in pane.splitlines() if "❯" in l]
    if not lines:
        return False
    tail = lines[-1].split("❯", 1)[-1]
    tail = re.sub(r"\x1b\[[0-9;]*m", "", tail).replace("\xa0", " ").strip()
    return tail == ""


def log_skip(sess: str, reason: str) -> None:
    """Причина, по которой сданная (finished_) сессия НЕ снята в этот тик (fixer-11, 24.11: fixer-10 стоял час без единой строки в логе).
    Пишем только при смене причины (состояние в /tmp/.reap_reason_<сессия>), иначе лог растёт на строку в 5 мин на сессию."""
    f = f"/tmp/.reap_reason_{sess}"
    try:
        if open(f).read() == reason:
            return
    except OSError:
        pass
    try:
        open(f, "w").write(reason)
    except OSError:
        pass
    print(f"{time.strftime('%F %T')} | skip {sess}: {reason}")


def main() -> int:
    # одна копия на хаб (cron зовёт из нескольких проектов, метки всё равно ищутся во всех)
    lock = open("/tmp/.reap_idle.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    sessions = tmux_sessions()
    reapable = []  # (first_seen_idle, sess, idle_file) — сданные и простаивающие дольше grace
    for sess in sessions:
        if not has_finished_marker(sess):
            continue
        if has_keep_marker(sess):
            log_skip(sess, "keep_ сильнее finished_ — не снимаю")
            continue
        pane = capture(sess)
        if pane is None:
            log_skip(sess, "capture-pane не удался")
            continue
        if is_definitely_busy(pane):
            pause_revived(sess)
            continue
        if not prompt_empty_and_idle(pane):
            log_skip(sess, "нет пустого ❯ в панели (нет строки с ❯ или в поле ввода есть текст) — не снимаю")
            continue  # no prompt line visible yet, not clearly busy either — wait for a clearer read
        idle_file = f"/tmp/.reap_idle_{sess}"
        try:
            with open(idle_file) as fh:
                first_seen = float(fh.read().strip())
        except (OSError, ValueError):
            with open(idle_file, "w") as fh:
                fh.write(str(time.time()))
            log_skip(sess, f"простой замечен, жду grace {IDLE_GRACE_MIN} мин")
            continue
        if (time.time() - first_seen) / 60 >= IDLE_GRACE_MIN:
            reapable.append((first_seen, sess, idle_file))
        else:
            log_skip(sess, f"простой замечен, жду grace {IDLE_GRACE_MIN} мин")
    # слово пользователя 2026-11-18 (meta-3): без порога «> 20 сессий» — сданная сессия с пустым промптом и 15 мин тишины
    # (grace считается от первого пустого/не занятого снимка; busy → PAUSED выше) убирается сразу: каждая живая простаивающая
    # сессия ловит рассылки watchdog и жжёт кэш аккаунта.
    for first_seen, sess, idle_file in sorted(reapable):
        idle_min = (time.time() - first_seen) / 60
        subprocess.run(["tmux", "kill-session", "-t", sess])
        try:   # реестр ролей: автоотметка reaped в проекте, где лежит finished_-метка
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import roster
            for d in sentinel_dirs():
                if (d / f"finished_{sess[4:]}").exists():
                    roster.record(d.parent.parent, sess[4:], "reaped", note=f"простой {idle_min:.0f} мин", by="reap_idle")
                    break
        except Exception as e:
            print(f"roster: {e!r}")
        print(f"{time.strftime('%F %T')} | reaped {sess} (idle {idle_min:.0f}m, finished-marker present, "
              f"{len(sessions)} hop-* sessions)")
        for f in (idle_file, f"/tmp/.reap_reason_{sess}"):
            try:
                os.remove(f)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
