#!/usr/bin/env python3
"""to_tracer — прослойка «задача → tracer» (слово пользователя 2026-11-25: «скрипт отправки сообщения трейсеру, тогда это точно будет проверяться»).

  to_tracer.py "<задача>" --caller <имя> [--project DIR]

Находит живого tracer проекта (макс. N, tmux жив, нет finished_<имя>), берёт его ctx из последней записи usage_log по sid
(sid_tracer-<имя>.txt, запасной sid_<имя>.txt):
* живой и ctx < TRACER_HANDOFF_CTX (15%) — send_verified задачи (с подтверждением получения);
* иначе (нет живого / finished_ / ctx ≥ 15%) — старому (если жив) send_verified «сдай смену по TRACER_ROUTINE §Смена (ctx N% ≥ 15%)»
  и поднимается tracer-(N+1) (pick_account --role tracer, как в TRACER_ROUTINE §Смена); задача — в стартовом промпте.
Если есть <проект>/journals/_sentinel/AUTONOMOUS — к задаче дописывается строка автономного режима. Печатает имя получателя.
Коды: 0 ок, 1 не удалось поднять/доставить, 2 доставка не подтверждена, 4 отказ (pick_account: никто не годится).
send_verified.py пропускает адресата роли tracer только от этой прослойки (env TO_TRACER_PROXY=1), пользователя и меты."""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SYSTEM_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "machines"))
sys.path.insert(0, str(HERE.parent / "mail"))
import machine  # noqa: E402

TRACER_HANDOFF_CTX = 15   # % — выше новый старт дешевле хода (TRACER_ROUTINE §Смена)
OK, FAIL, UNCONFIRMED, REFUSED = 0, 1, 2, 4


def project_dir(project=None) -> Path:
    return Path(project).resolve() if project else machine.project_root()


def live_tracers(proj: Path):
    """[(N, имя)] живых tmux-сессий tracer этой машины и проекта (по slug папки/NAME_RE), по возрастанию N."""
    mach = machine.agent_name(machine.current())
    slug = os.environ.get("CHAIN_PROJECT_SLUG") or re.sub(r"[^a-z0-9]", "", proj.name.lower())
    r = subprocess.run(["tmux", "ls", "-F", "#{session_name}"], capture_output=True, text=True)
    out = []
    for s in r.stdout.splitlines():
        m = machine.NAME_RE.match(s.removeprefix("hop-"))
        if m and m["role"] == "tracer" and m["machine"] == mach and (m["project"] in (None, slug)):
            out.append((int(m["n"]), s.removeprefix("hop-")))
    return sorted(out)


def next_n(proj: Path, nums) -> int:
    """Нумерация сквозная: max по живым и по следам (sid/finished/журналы)."""
    sent = proj / "journals" / "_sentinel"
    allnums = list(nums)
    for f in list(sent.glob("sid_*tracer-*.txt")) + list(sent.glob("finished_*tracer-*")) + list((proj / "journals" / "tracer").glob("*.log")):
        m = re.search(r"tracer-(\d+)", f.name)
        if m:
            allnums.append(int(m.group(1)))
    return max(allnums, default=0) + 1


def is_finished(proj: Path, name: str) -> bool:
    return (proj / "journals" / "_sentinel" / f"finished_{name}").exists()


def sid_of(proj: Path, name: str):
    sent = proj / "journals" / "_sentinel"
    for fn in (f"sid_tracer-{name}.txt", f"sid_{name}.txt"):
        try:
            v = (sent / fn).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if v:
            return v
    return None


def ctx_of(proj: Path, name: str):
    """ctx_pct из последней записи usage_log по sid трейсера (хвост ~3 МБ); None — не нашли."""
    sid = sid_of(proj, name)
    log = proj / ".claude" / "usage_log.jsonl"
    if not sid or not log.exists():
        return None
    ctx = None
    with open(log, "rb") as fh:
        size = fh.seek(0, 2)
        fh.seek(max(0, size - 3_000_000))
        for ln in fh:
            if sid.encode() in ln:
                try:
                    v = json.loads(ln).get("ctx_pct")
                except ValueError:
                    continue
                if v is not None:
                    ctx = v
    return ctx


def autonomous_line(proj: Path) -> str:
    auto = proj / "journals" / "_sentinel" / "AUTONOMOUS"
    if not auto.exists():
        return ""
    try:
        first = (auto.read_text(encoding="utf-8", errors="replace").splitlines() or [""])[0]
    except OSError:
        first = ""
    return ("АВТОНОМНЫЙ РЕЖИМ (journals/_sentinel/AUTONOMOUS): пользователя не ждать, решать самому с записью в JOURNAL"
            + (f" — {first}" if first else ""))


def deliver(name: str, text: str, sender: str):
    """(код send_verified, инфо) — в тестах подменяется."""
    os.environ["TO_TRACER_PROXY"] = "1"
    import send_verified as sv
    return sv.send_verified(name, text, sender)


def spawn(proj: Path, n: int, task: str):
    """Поднять tracer-N командой из TRACER_ROUTINE §Смена. -> (ок, имя или причина) — в тестах подменяется."""
    mach = machine.agent_name(machine.current())
    slug = os.environ.get("CHAIN_PROJECT_SLUG") or re.sub(r"[^a-z0-9]", "", proj.name.lower())
    name = f"{mach}-{slug}-tracer-{n}"
    session = f"hop-{name}"
    acc = subprocess.run(["python3", str(SYSTEM_ROOT / "infra" / "accounts" / "pick_account.py"), "--env", "--trust", str(proj), "--role", "tracer"],
                         capture_output=True, text=True, cwd=proj).stdout.strip()
    if acc == "false" or not acc:
        return False, "pick_account: никто не годится"
    prompt = (f"Цепочка: ты звено {name} (аналитик траекторий). Прочитай {SYSTEM_ROOT}/llm/routines/TRACER_ROUTINE.md и выполни §Старт. Задача: {task}")
    cmd = ["tmux", "new-session", "-d", "-s", session, "-c", str(proj), *acc.split(), os.path.expanduser("~/.local/bin/claude"),
           "-n", name, "--remote-control", name, "--permission-mode", "auto", "--model", "sonnet", "--effort", "medium", prompt]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return False, f"tmux: {r.stderr.strip()}"
    return True, name


def route(proj: Path, task: str, caller: str):
    """-> (код, имя получателя, пояснение)."""
    task = task + ((" " + autonomous_line(proj)) if autonomous_line(proj) else "")
    text = f"[от {caller}] {task}"
    alive = [(n, nm) for n, nm in live_tracers(proj) if not is_finished(proj, nm)]
    cur = alive[-1] if alive else None
    ctx = ctx_of(proj, cur[1]) if cur else None
    if cur and ctx is not None and ctx < TRACER_HANDOFF_CTX:
        code, info = deliver(cur[1], text, caller)
        return (OK if code == 0 else UNCONFIRMED), cur[1], f"ctx {ctx}% < {TRACER_HANDOFF_CTX}%: задача отправлена ({info})"
    why = "нет живого tracer" if not cur else (f"ctx {ctx}% ≥ {TRACER_HANDOFF_CTX}%" if ctx is not None else "ctx неизвестен")
    if cur:   # ctx неизвестен считаем «менять»: не знаем, насколько он раздут
        deliver(cur[1], f"[от {caller}] сдай смену по TRACER_ROUTINE §Смена ({why}); новую задачу получит твой преемник.", caller)
    n = next_n(proj, [x[0] for x in live_tracers(proj)])
    ok, info = spawn(proj, n, text)
    if not ok:
        return (REFUSED if "pick_account" in info else FAIL), cur[1] if cur else "", f"{why}; спавн tracer-{n} не удался: {info}"
    return OK, info, f"{why}: поднят {info}, задача в стартовом промпте" + (f"; {cur[1]} просили сдать смену" if cur else "")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("task")
    ap.add_argument("--caller", default=os.environ.get("AGENT_NAME", "agent"))
    ap.add_argument("--project")
    a = ap.parse_args()
    code, name, info = route(project_dir(a.project), a.task, a.caller)
    print(f"получатель: {name or '—'} | {info}")
    return code


if __name__ == "__main__":
    sys.exit(main())
