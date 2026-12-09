#!/usr/bin/env python3
"""Машины цепочки myproject и разбор имён агентов `<машина>-<проект>-<роль>-<N>` (проект необязателен: старые `<машина>-<роль>-<N>`).

Конфиг — machines.json рядом. Текущая машина: env CHAIN_MACHINE, иначе по `hostname`.

Usage:
    python3 ~/claude-work/system/infra/machines/machine.py              # имя текущей машины
    python3 ~/claude-work/system/infra/machines/machine.py root hub     # где лежит claude-work на хабе
    python3 ~/claude-work/system/infra/machines/machine.py parse gpu1-fixer-3
"""
import json
import os
import re
import socket
import sys
from pathlib import Path

MACHINES_JSON = Path(__file__).resolve().with_name("machines.json")
ROLES = ("worker", "watcher", "dispatcher", "fixer", "meta", "research", "searcher", "explainer", "mechanic", "senior", "tracer")
def project_root(start=None) -> Path:
    """Корень проекта цепочки: env CHAIN_PROJECT, иначе вверх от start/cwd до папки с journals/_sentinel (скрипт, вызванный из .llm/chain
    или другой подпапки, иначе заводил второе состояние в <подпапка>/journals/_sentinel). Не нашли — сам cwd."""
    if not start and os.environ.get("CHAIN_PROJECT"):
        return Path(os.environ["CHAIN_PROJECT"]).resolve()
    cur = Path(start or os.getcwd()).resolve()
    for d in (cur, *cur.parents):
        if (d / "journals" / "_sentinel").is_dir():
            return d
    return cur


NAME_RE = re.compile(r"^(?P<machine>[a-z0-9]+)(?:-(?P<project>[a-z0-9]+))?-(?P<role>" + "|".join(ROLES) + r")-(?P<line>[a-z])?(?P<n>\d+)$")  # line — необязательная буква линии worker'ов (worker-b1)


def load() -> dict:
    return json.loads(MACHINES_JSON.read_text(encoding="utf-8"))["machines"]


def current() -> str:
    env = os.environ.get("CHAIN_MACHINE")
    if env:
        return env
    host = socket.gethostname()
    for name, m in load().items():
        if host in m.get("hostnames", []):
            return name
    raise SystemExit(f"machine.py: hostname {host!r} нет в {MACHINES_JSON} — впиши его или задай CHAIN_MACHINE")


def agent_name(machine: str) -> str:
    """Префикс имён агентов машины (поле agent_name; по умолчанию — ключ машины). laptop -> laptop: ноут называется laptop-<проект>-<роль>-N."""
    return load().get(machine, {}).get("agent_name", machine)


def root(machine: str) -> str:
    return os.path.expanduser(load()[machine]["root"])


def parse(name: str):
    """'gpu1-fixer-3' / 'hub-myproject-worker-13' -> ('gpu1', 'fixer', 3) / ('hub', 'worker', 13); None, если имя не по схеме. Проект: NAME_RE['project']."""
    m = NAME_RE.match(name.removeprefix("hop-"))
    return (m["machine"], m["role"], int(m["n"])) if m else None


def parse_line(name: str) -> str:
    """Буква линии из имени ('hub-myproject-worker-b1' -> 'b'); '' — линия A (без буквы) или имя не по схеме."""
    m = NAME_RE.match(name.removeprefix("hop-"))
    return (m["line"] or "") if m else ""


def current_agents(journal, role: str = "worker") -> list[str]:
    """Активные агенты роли по JOURNAL.md: по одному на линию (последний `<имя> | started |` линии без `<имя> | done |` после него;
    `done` закрывает линию, в т.ч. с `next=—`). Порядок — как в журнале по последнему started. `watcher` и `dispatcher` — одна роль
    (псевдоним). Для `auto` в pulse.py/sentinel.py (параллельные линии любой роли, ARCHITECTURE_CURRENT.md §Параллельные линии)."""
    roles = {"watcher", "dispatcher"} if role in ("watcher", "dispatcher") else {role}
    try:
        lines = Path(journal).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    cur: dict[tuple[str, str], str] = {}   # (роль, линия) -> имя
    for ln in lines:
        parts = [x.strip() for x in ln.split("|")]
        if len(parts) < 2:
            continue
        m = NAME_RE.match(parts[0])
        if not m or m["role"] not in roles:
            continue
        key = (m["role"], m["line"] or "")
        if parts[1] == "started":
            cur.pop(key, None)
            cur[key] = parts[0]
        elif parts[1] == "done" and cur.get(key) == parts[0]:
            del cur[key]
    return list(cur.values())


def current_workers(journal) -> list[str]:
    """Совместимость: активные worker'ы (по одному на линию) — current_agents(journal, "worker")."""
    return current_agents(journal, "worker")


def current_worker(journal) -> str | None:
    """Совместимость: один активный worker (линия A; если её нет — первый активный), None — активных нет."""
    ws = current_workers(journal)
    return next((w for w in ws if not parse_line(w)), ws[0] if ws else None)


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        print(current())
    elif a[0] == "root":
        print(root(a[1] if len(a) > 1 else current()))
    elif a[0] == "parse":
        print(parse(a[1]))
    else:
        print(__doc__)
        sys.exit(1)
