#!/usr/bin/env python3
"""Delegate an infra task to `fixer` without retyping the routine boilerplate every time.

Any role (worker/watcher/meta) that hits an SSH/network/environment problem not related to its own
task should call fixer instead of solving it itself or burning the worker's context — see
ARCHITECTURE_CURRENT.md §Роль fixer. Composing that reminder by hand each time (read FIXER_ROUTINE.md,
log start/end manually, toggle the crontab pulse) is exactly the kind of thing that gets forgotten under
a fresh agent with no memory of this conversation — so this script attaches it automatically.

What it does:
  1. finds the live fixer tmux session of THIS machine (highest "hop-<машина>-fixer-N", or --session to pick a specific one when more
     than one is running);
  2. wraps the caller's task text with the routine reminder (§На задачу: manual journal line on take/finish,
     crontab pulse on while working, off when done);
  3. delivers it the same way every pulse/sentinel message is delivered — `tmux send-keys -l` + a SEPARATE
     `send-keys Enter` (a combined Enter gets eaten by a long pasted text, see routines' operational lesson,
     meta-2 lost messages this way) — and verifies by re-reading the pane that the text actually landed.

With `--spawn`, also handles the case where NO fixer is running: writes the task to a per-agent inbox
file (`journals/_sentinel/task_fixer-<N>.txt`) BEFORE spawning, and spawns fixer-N with a message
that contains ONLY the role assignment ("ты fixer-N, прочитай FIXER_ROUTINE.md и выполни §Старт") — no
task text. FIXER_ROUTINE.md §Старт reads that inbox file itself once it finishes the startup steps (token
line, journal "заступил") and treats it as the incoming task.

**Why not just put the task in the spawn message (used to be normal, changed 2026-09-24 — user's decision):**
that mixes "here's who you are" with "here's what to do" in one message an agent reads before doing ANY
of the startup routine — makes it impossible to later measure how many tokens the startup routine itself
costs (that cost was always folded into "reading the first message", never isolated). Writing the task to
a file the agent reads only AFTER finishing §Старт keeps the two cleanly separated, with no race: unlike a
follow-up `tmux send-keys` timed to "after it's probably done starting", the file just sits there and gets
read whenever the agent's own routine gets to that step, deterministically.

Usage:
    python3 ~/claude-work/system/infra/mail/call_fixer.py "проверь состояние VPN-туннеля на gpu1"
    python3 ~/claude-work/system/infra/mail/call_fixer.py "почисти диск на VM2" --session hop-hub-fixer-2
    python3 ~/claude-work/system/infra/mail/call_fixer.py "новая инфра-задача" --spawn --caller hub-watcher-9   # no fixer running yet
"""
import os
import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

SYSTEM_ROOT = Path(__file__).resolve().parents[2]  # ~/claude-work/system
REPO_ROOT = Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()).resolve()  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
sys.path.insert(0, str(SYSTEM_ROOT / "infra" / "machines"))
import machine  # noqa: E402 — имена агентов <машина>-<роль>-<N>, machines.json
MACHINE = machine.agent_name(machine.current())  # префикс имён агентов (laptop -> laptop), не ключ машины
# Политика имён (пользователь 2026-10-01): новые агенты — `<машина>-<проект>-<роль>-<N>`; уже живые `<машина>-<роль>-<N>` не переименовываем,
# поэтому ищем fixer по обеим схемам (проект — slug папки проекта или env CHAIN_PROJECT_SLUG).
PROJECT = os.environ.get("CHAIN_PROJECT_SLUG") or re.sub(r"[^a-z0-9]", "", REPO_ROOT.name.lower())
FIXER_SESSION_RE = re.compile(rf"hop-{re.escape(MACHINE)}-(?:{re.escape(PROJECT)}-)?fixer-(\d+)$")
SENTINEL_DIR = REPO_ROOT / "journals" / "_sentinel"

REMINDER = (
    "Задача от {caller} (см. ~/claude-work/system/llm/routines/FIXER_ROUTINE.md §На задачу). ПЕРЕД тем как начать: "
    "проверь `python3 ~/claude-work/system/infra/tokens/last_usage.py | grep -E '\"(five_hour_pct|seven_day_pct)\"'`. Если 5ч или 7д "
    "≥90% (или уже упёрлось) — НЕ берись за задачу: сразу подними следующего fixer (шаблон спавна — "
    "FIXER_ROUTINE.md §Смена), явно передай ему текст ЭТОЙ задачи и текущий прогресс (не только 'заступил', "
    "конкретно что просили и что уже сделано), и напиши {caller}, что передал дальше — не оставляй задачу "
    "висеть только в своём журнале, откуда следующий её не увидит. Если бюджет в порядке — сразу пиши "
    "строку «взял задачу» с цифрами 5ч%/ctx%/7д% в journals/fixer/<твоё-имя>.log вручную, не дожидаясь "
    "пульса; включи crontab-пульс на время работы; по завершении так же вручную пиши «закончил» и выключи "
    "пульс. Задача: {task}"
)


def autonomous_line() -> str:
    """Автономный режим (ARCH §Автономный режим): fixer'у про него отдельно не говорят (слово пользователя 25.11) — строка идёт с ЗАДАЧЕЙ, если есть
    <проект>/journals/_sentinel/AUTONOMOUS. Пусто, если файла нет."""
    auto = SENTINEL_DIR / "AUTONOMOUS"
    if not auto.exists():
        return ""
    try:
        first = (auto.read_text(encoding="utf-8", errors="replace").splitlines() or [""])[0]
    except OSError:
        first = ""
    return ("АВТОНОМНЫЙ РЕЖИМ (journals/_sentinel/AUTONOMOUS): пользователя не ждать, решать самому с записью в JOURNAL"
            + (f" — {first}" if first else ""))


def find_fixer_session() -> str | None:
    """The LAST-spawned fixer (highest N), not "first" in `tmux ls` output — that output sorts
    session names as STRINGS, so "hop-fixer-10" sorts before "hop-fixer-9" and picking element [0]
    can land on an old/handed-off fixer instead of the current one (bug found live 2026-09-24,
    laptop-2: landed in stale hop-fixer-10, which had to re-delegate to hop-fixer-13 itself)."""
    r = subprocess.run(["tmux", "ls", "-F", "#{session_name}"], capture_output=True, text=True)
    numbered = [(int(m.group(1)), s) for s in r.stdout.splitlines()
                if (m := FIXER_SESSION_RE.match(s))]
    return max(numbered)[1] if numbered else None


def next_fixer_n() -> int:
    """Нумерация сквозная по проекту: max по живым tmux-сессиям И по следам прошлых fixer'ов (журналы, sid-файлы, inbox) —
    раньше только tmux, и после смерти fixer-3/4 поднимался fixer-1 (баг 2026-11-17)."""
    r = subprocess.run(["tmux", "ls", "-F", "#{session_name}"], capture_output=True, text=True)
    nums = [int(m.group(1)) for s in r.stdout.splitlines() if (m := FIXER_SESSION_RE.match(s))]
    trace = re.compile(rf"{re.escape(MACHINE)}-(?:{re.escape(PROJECT)}-)?fixer-(\d+)(?:\.log|\.txt)?$")
    for d, pat in ((REPO_ROOT / "journals" / "fixer", "*.log"), (SENTINEL_DIR, "sid_fixer-*.txt"), (SENTINEL_DIR, "task_*fixer-*.txt"),
                   (SENTINEL_DIR, "cron_pulse_*fixer-*.log")):
        for f in d.glob(pat) if d.is_dir() else []:
            m = trace.search(f.name)
            if m:
                nums.append(int(m.group(1)))
    return (max(nums) + 1) if nums else 1


def verify_spawn(session: str, wait: float = 30.0) -> tuple[bool, str]:
    """Сессия tmux жива и claude стартовал (не голый shell, не упал). -> (ок, причина/хвост панели)."""
    time.sleep(wait)
    if subprocess.run(["tmux", "has-session", "-t", session], capture_output=True).returncode != 0:
        return False, "tmux-сессия не существует (claude упал сразу?)"
    cur = subprocess.run(["tmux", "display-message", "-p", "-t", session, "#{pane_current_command}"], capture_output=True, text=True).stdout.strip()
    pane = subprocess.run(["tmux", "capture-pane", "-p", "-t", session], capture_output=True, text=True).stdout
    tail = "\n".join(pane.strip().splitlines()[-8:])
    if cur in ("bash", "sh", "zsh", "fish", ""):
        return False, f"claude не работает (команда панели: {cur!r}); вывод панели:\n{tail}"
    if not pane.strip():
        return False, "панель пуста"
    return True, tail


def spawn_fixer(task: str, caller: str) -> int:
    """Spawn a fresh fixer-N with a task-free message; the task itself goes into an inbox file that
    FIXER_ROUTINE.md §Старт reads once it's done with the startup steps (see module docstring for why)."""
    n = next_fixer_n()
    name = f"{MACHINE}-{PROJECT}-fixer-{n}"
    prev = find_fixer_session()
    prev_name = prev[len("hop-"):] if prev else f"{MACHINE}-{PROJECT}-fixer-{n - 1}"
    session = f"hop-{name}"
    inbox = SENTINEL_DIR / f"task_{name}.txt"
    SENTINEL_DIR.mkdir(parents=True, exist_ok=True)
    with open(inbox, "a") as fh:   # дописываем, не перезаписываем: повторный --spawn не должен терять прежнюю задачу
        fh.write(f"(от {caller}) {task}\n")
        if autonomous_line():
            fh.write(autonomous_line() + "\n")

    acc = subprocess.run(["python3", str(SYSTEM_ROOT / "infra" / "accounts" / "pick_account.py"), "--env", "--trust", str(REPO_ROOT), "--role", "fixer"],
                          capture_output=True, text=True, cwd=REPO_ROOT).stdout.strip()
    if acc == "false":   # pick_account --env при отказе печатает `false` (иначе claude стартовал бы на дефолтном acc2)
        print(f"НЕ поднят {session}: pick_account: никто не годится (задача осталась в {inbox})", file=sys.stderr)
        return 1
    prev_n = n - 1
    msg = (f"Ты fixer цепочки, номер {name}" + (f" (сменяешь {prev_name})" if prev_n >= 1 else "") +
           f". Прочитай {SYSTEM_ROOT}/llm/routines/FIXER_ROUTINE.md и выполни §Старт "
           f"— задача уже ждёт тебя в inbox-файле, найдёшь её на месте, где routine говорит проверить.")
    sys.path.insert(0, str(SYSTEM_ROOT / "infra" / "chain"))
    from trust_dir import trust  # доверие папке до старта claude — без вопроса «trust this folder?»
    trust(REPO_ROOT, next((t.split("=", 1)[1] for t in acc.split() if t.startswith("CLAUDE_CONFIG_DIR=")), None))
    cmd = ["tmux", "new-session", "-d", "-s", session, "-c", str(REPO_ROOT)]
    if acc:
        cmd += acc.split()
    cmd += [os.path.expanduser("~/.local/bin/claude"), "-n", name, "--remote-control", name, "--permission-mode", "auto",
            "--model", "sonnet", "--effort", "low", msg]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"не удалось поднять {session}: {r.stderr}", file=sys.stderr)
        return 1
    ok, info = verify_spawn(session)
    if not ok:
        print(f"НЕ поднят {session}: {info}\n(задача осталась в {inbox}; проверь pick_account --env: {acc!r})", file=sys.stderr)
        return 1
    print(f"поднят {session} (проверено: claude работает), задача в {inbox}")
    return 0


def deliver(session: str, text: str, timeout: float = 5.0) -> bool:
    subprocess.run(["tmux", "send-keys", "-t", session, "-l", text])
    time.sleep(1)
    subprocess.run(["tmux", "send-keys", "-t", session, "Enter"])
    # "Enter" (the tmux key name) silently failed to submit on a live fixer pane once (2026-09-24,
    # text sat typed-but-unsent for 15+ min, stalling the whole chain until a human noticed and a
    # raw C-m got it moving) — send C-m too as a cheap, harmless-if-redundant second attempt.
    time.sleep(0.5)
    subprocess.run(["tmux", "send-keys", "-t", session, "C-m"])
    deadline = time.time() + timeout
    marker = text[:40]
    while time.time() < deadline:
        r = subprocess.run(["tmux", "capture-pane", "-p", "-t", session], capture_output=True, text=True)
        if marker in r.stdout:
            return True
        time.sleep(0.5)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("task", help="the infra task text, in plain language")
    ap.add_argument("--session", default=None, help="specific fixer tmux session (default: highest hop-<машина>-[<проект>-]fixer-N)")
    ap.add_argument("--caller", default="агента", help="who's asking, for fixer's own bookkeeping (e.g. hub-worker-5)")
    ap.add_argument("--spawn", action="store_true",
                    help="if no fixer is running, spawn a fresh one (task goes to inbox file, not spawn message)")
    args = ap.parse_args()

    session = args.session or find_fixer_session()
    if session is None:
        if args.spawn:
            return spawn_fixer(args.task, args.caller)
        print(f"нет живого fixer (hop-{MACHINE}-[{PROJECT}-]fixer-*) — либо повтори с --spawn, либо подними сам по рутине "
              "§Смена/§Старт (шаблон спавна там же), потом повтори вызов", file=sys.stderr)
        return 1

    msg = REMINDER.format(caller=args.caller, task=args.task)
    if autonomous_line():
        msg += " " + autonomous_line()
    if deliver(session, msg):
        print(f"доставлено {session}")
        return 0
    print(f"НЕ подтверждена доставка в {session} — проверь транскрипт вручную", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
