#!/usr/bin/env python3
"""Запуск долгой команды в фоне с автоматическими уведомлениями агенту (слово пользователя 2026-10-07: «чтобы уведы шли автоматом»).

    python3 ~/claude-work/system/infra/chain/launch_bg.py --agent <имя-агента> --log <лог> [--checks 1,5,10] [--every 15] [--label текст] -- <команда…>

Запускает команду detached (новая сессия, stdout+stderr в --log, cwd текущий), печатает PID и сразу выходит. Отдельный detached-наблюдатель
шлёт агенту в его tmux (send_verified.py) сообщение на +1, +5, +10 мин после старта, затем раз в --every мин (по умолчанию 15; 0 — выкл.)
пока процесс жив, и СРАЗУ при завершении:
    [launch_bg] <метка> PID N: жив|закончил rc=0|упал rc=K · <прошло мин> · <последняя строка tqdm из лога>
Нет строки tqdm в логе — «нет tqdm — добавь». Закончился до чекпоинта — одно «закончил», остальные не шлются.
Код возврата ловит наблюдатель: команда запускается как дочерний процесс наблюдателя-обёртки. Лог наблюдателя — journals/_sentinel/launch_bg.log.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve()
SEND = HERE.parents[1] / "mail" / "send_verified.py"
TQDM = re.compile(r"\d+%\|.*\|\s*\d+/\d+|\d+/\d+ \[[\d:<?,\s]+")   # «37%|████| 37/100 [00:12<00:21, …]» или «37/100 [00:12<…»
TAIL_BYTES = 6000


def last_tqdm(log: Path) -> str:
    """Последняя строка tqdm из хвоста лога (tqdm перерисовывается через \\r — режем и по \\r, и по \\n)."""
    try:
        with open(log, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - TAIL_BYTES))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return "нет лога"
    for part in reversed(re.split(r"[\r\n]+", tail)):
        if TQDM.search(part):
            return part.strip()[:200]
    return "нет tqdm — добавь"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:   # зомби считаем закончившим
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def wlog(msg: str, sentinel: Path):
    try:
        sentinel.mkdir(parents=True, exist_ok=True)
        with open(sentinel / "launch_bg.log", "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now():%F %T} {msg}\n")
    except OSError:
        pass


def notify(agent: str, text: str, sentinel: Path):
    r = subprocess.run([sys.executable, str(SEND), agent, text, "--sender", "launch_bg"], capture_output=True, text=True, timeout=120)
    wlog(f"-> {agent}: {text[:160]} | {r.stdout.strip()[:100]}", sentinel)


def watcher(a: argparse.Namespace) -> int:
    """Режим --_watch: запускает команду, ждёт, шлёт уведомления. Сам detached (его запускает основной вызов)."""
    sentinel = Path(a.sentinel)
    log = Path(a.log)
    t0 = time.time()
    with open(log, "ab") as lf:
        proc = subprocess.Popen(a.cmd, stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=a.cwd)
    (log.parent / f".{log.name}.pid").write_text(str(proc.pid))
    label = (a.label or " ".join(a.cmd))[:60]
    checks = sorted({float(x) for x in a.checks.split(",") if x.strip()})
    nxt = checks.pop(0) if checks else None
    after = checks[-1] if checks else (nxt or 0)
    every = a.every
    sent_last = 0.0
    wlog(f"start PID {proc.pid}: {label} -> {a.agent}", sentinel)
    while True:
        rc = proc.poll()
        el = (time.time() - t0) / 60
        if rc is not None:
            state = "закончил rc=0" if rc == 0 else f"упал rc={rc}"
            notify(a.agent, f"[launch_bg] {label} PID {proc.pid}: {state} · {el:.1f} мин · {last_tqdm(log)}", sentinel)
            return 0
        if nxt is not None and el >= nxt:
            notify(a.agent, f"[launch_bg] {label} PID {proc.pid}: жив · {el:.1f} мин · {last_tqdm(log)}", sentinel)
            sent_last = nxt
            nxt = checks.pop(0) if checks else None
        elif nxt is None and every > 0 and el >= max(sent_last, after) + every:
            notify(a.agent, f"[launch_bg] {label} PID {proc.pid}: жив · {el:.1f} мин · {last_tqdm(log)}", sentinel)
            sent_last = el
        time.sleep(2)


def main() -> int:
    argv = sys.argv[1:]
    cmd = []
    if "--" in argv:
        i = argv.index("--")
        argv, cmd = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--agent", required=True, help="имя агента-получателя (hub-myproject-worker-22 или hop-…)")
    ap.add_argument("--log", required=True)
    ap.add_argument("--checks", default="1,5,10", help="минуты после старта, через запятую")
    ap.add_argument("--every", type=float, default=15, help="после последнего чекпоинта — каждые N мин, 0 = выкл.")
    ap.add_argument("--label", default="")
    ap.add_argument("--sentinel", default=str(Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()) / "journals" / "_sentinel"))
    ap.add_argument("--cwd", default=os.getcwd())
    ap.add_argument("--_watch", action="store_true")
    a = ap.parse_args(argv)
    a.agent = a.agent.removeprefix("hop-")
    if not cmd:
        ap.error("нужна команда после --")
    a.cmd = cmd
    if a._watch:
        return watcher(a)
    Path(a.log).parent.mkdir(parents=True, exist_ok=True)
    (Path(a.log).parent / f".{Path(a.log).name}.pid").unlink(missing_ok=True)
    # watcher — отдельный detached-процесс (setsid); он же запускает команду, поэтому ловит её rc
    w = subprocess.Popen([sys.executable, str(HERE), "--agent", a.agent, "--log", a.log, "--checks", a.checks, "--every", str(a.every),
                          "--label", a.label, "--sentinel", a.sentinel, "--cwd", a.cwd, "--_watch", "--", *cmd],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, cwd=a.cwd)
    pidf = Path(a.log).parent / f".{Path(a.log).name}.pid"
    for _ in range(50):
        if pidf.exists() and pidf.stat().st_mtime >= time.time() - 30 and pidf.read_text().strip().isdigit():
            print(f"PID {pidf.read_text().strip()} (наблюдатель {w.pid}); лог {a.log}; уведомления → {a.agent} на +{a.checks} мин, при завершении, затем каждые {a.every:g} мин")
            return 0
        time.sleep(0.1)
    print(f"запуск не подтверждён: нет {pidf} — смотри {a.sentinel}/launch_bg.log", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
