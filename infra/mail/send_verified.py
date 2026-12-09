#!/usr/bin/env python3
"""Отправить сообщение агенту цепочки И дождаться подтверждения получения (fixer-15, 2026-09-25, по слову
пользователя: агенты не должны каждый раз вручную писать разовые bash-проверки доставки).

Реализует порядок из ARCHITECTURE_CURRENT.md §Связь между агентами («Любое сообщение агенту — обязательно
проверить, что получено»): capture-pane перед отправкой → `send-keys -l` → sleep 1 → Enter → sleep 0.5 → C-m →
проверка ПО ТРАНСКРИПТУ получателя (запись type=user с текстом), при отсутствии — повтор (C-m, если текст висит
в поле ввода; иначе повторная отправка). Печатает итог и выходит с кодом:
    0 УСПЕХ   — получатель принял сообщение (запись в транскрипте / квитанция от laptop)
    2 ТАЙМАУТ — за --timeout получение не подтверждено (сообщение мог не дойти; НЕ уходить ждать ответа)
    3 НЕТ ЦЕЛИ — нет tmux-сессии/транскрипта получателя (передавать через файл/журнал)
    4 ОТКАЗ   — адресат роли senior: писать только через infra/chain/to_senior.py; роли tracer — только через infra/chain/to_tracer.py (или --sender user)

Использование:
    python3 ~/claude-work/system/infra/mail/send_verified.py <получатель> "текст" [--sender worker-52] [--timeout 30] [--laptop]
  <получатель>: worker-52, fixer-15, watcher-10, meta-1 ... (tmux-сессия `hop-<имя>`, затем `<имя>`; session_id
  из journals/_sentinel/sid_<роль>-<имя>.txt) или, с --laptop (либо имя начинается с `laptop-`), laptop-N.
  Для laptop транскрипт с хаба не виден: пишет `msg_laptop.py to-laptop` с меткой [ack:xxxx] и просит ответить
  `msg_laptop.py from-laptop "ack xxxx"`; УСПЕХ — когда такая квитанция появилась в msg_from_laptop.log
  (--timeout для laptop по умолчанию 180 с).
Как модуль: `from send_verified import send_verified; ok, info = send_verified("worker-52", "текст")`.
"""
import argparse
import glob
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

SYSTEM_ROOT = Path(__file__).resolve().parents[2]  # ~/claude-work/system
sys.path.insert(0, str(SYSTEM_ROOT / "infra" / "machines"))
import machine  # noqa: E402 — NAME_RE
REPO_ROOT = machine.project_root()
SENTINEL = REPO_ROOT / "journals" / "_sentinel"
FROM_LAPTOP = SENTINEL / "msg_from_laptop.log"  # старый ящик проекта; с 2026-10-28 ответы laptop идут в единый ящик (MAIL_FROM_LAPTOP)
MAIL_FROM_LAPTOP = Path.home() / "claude-work" / "mail" / "msg_from_laptop.log"  # как MAIL_FROM в msg_laptop.py

OK, TIMEOUT, NO_TARGET, REFUSED = 0, 2, 3, 4
USER_SENDERS = {"user", "пользователь", "human", "owner"}


def _tmux(*a):
    return subprocess.run(["tmux", *a], capture_output=True, text=True)


def find_session(name: str):
    name = name.removeprefix("hop-")
    for cand in (f"hop-{name}", name):
        if _tmux("has-session", "-t", cand).returncode == 0:
            return cand
    return None


def _sentinel_dirs(session):
    """Папки `journals/_sentinel`, где может лежать sid получателя: своя (cwd отправителя) и ПРОЕКТ ПОЛУЧАТЕЛЯ — по cwd его
    tmux-сессии (агент другого проекта, напр. hub-myproject-* из myproject, иначе «НЕТ ЦЕЛИ (транскрипт=None)»)."""
    dirs = [SENTINEL]
    if session:
        out = _tmux("display-message", "-p", "-t", session, "#{session_path}\n#{pane_current_path}").stdout.split("\n")
        for cwd in filter(None, (x.strip() for x in out)):
            for d in (Path(cwd), *Path(cwd).parents):
                if (d / "journals" / "_sentinel").is_dir():
                    dirs.append(d / "journals" / "_sentinel")
                    break
    return list(dict.fromkeys(dirs))


def find_transcript(name: str):
    name = name.removeprefix("hop-")
    # имя <маш>[-<проект>]-<роль>-[буква]N: роль берём по NAME_RE (rsplit("-",1)[0] давал «hub-myproject-worker»)
    m = machine.NAME_RE.match(name)
    role = m["role"] if m else name.rsplit("-", 1)[0]
    for sent in _sentinel_dirs(find_session(name)):
        for f in (sent / f"sid_{role}-{name}.txt", *sent.glob(f"sid_*-{name}.txt")):
            if f.exists():
                sid = f.read_text().strip()
                hits = glob.glob(os.path.expanduser(f"~/.claude*/projects/*/{sid}.jsonl"))
                if hits:
                    return Path(max(hits, key=os.path.getmtime))
    return None


def _snippet(text: str) -> str:
    """Характерный кусок для поиска: первая непустая строка, до 60 символов."""
    for ln in text.splitlines():
        if ln.strip():
            return ln.strip()[:60]
    return text[:60]


def _user_texts(chunk: str):
    for ln in chunk.splitlines():
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        # Сообщение занятому получателю (идёт ход) сначала попадает в очередь: запись queue-operation/enqueue
        # (а позже attachment queued_command) — это уже получение; type=user появляется, когда сообщение
        # поднято в диалог (выяснено при самопроверке fixer-15, 2026-09-25).
        if d.get("type") == "queue-operation" and d.get("operation") == "enqueue":
            yield d.get("content") or ""
            continue
        if d.get("type") == "attachment":
            att = d.get("attachment") or {}
            if att.get("type") == "queued_command":
                yield att.get("prompt") or ""
            continue
        if d.get("type") != "user":
            continue
        c = (d.get("message") or {}).get("content")
        if isinstance(c, str):
            yield c
        elif isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "text":
                    yield b.get("text", "")


def _received(transcript: Path, offset: int, snip: str) -> bool:
    try:
        with open(transcript, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read().decode("utf-8", "replace")
    except OSError:
        return False
    return any(snip in t for t in _user_texts(chunk))


def _type(session: str, text: str):
    _tmux("send-keys", "-t", session, "-l", text)
    time.sleep(1)
    _tmux("send-keys", "-t", session, "Enter")
    time.sleep(0.5)
    _tmux("send-keys", "-t", session, "C-m")


def _wait(transcript, offset, snip, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if _received(transcript, offset, snip):
            return True
        time.sleep(1)
    return False


def send_tmux(name: str, text: str, timeout: float = 30.0, verbose=True):
    name = name.removeprefix("hop-")   # принимаем и имя сессии (hop-…), и имя агента
    log = (lambda m: print(m, file=sys.stderr)) if verbose else (lambda m: None)
    session = find_session(name)
    transcript = find_transcript(name)
    if not session or not transcript:
        return NO_TARGET, f"нет цели: tmux-сессия={session} транскрипт={transcript}"
    snip = _snippet(text)
    deadline = time.time() + timeout
    pane = _tmux("capture-pane", "-p", "-t", session, "-S", "-8").stdout
    log(f"[send_verified] {name}: сессия {session}, транскрипт {transcript.name}")
    if snip in pane:
        log("[send_verified] тот же текст уже в панели (висит в поле ввода?) — сначала C-m")
    offset = transcript.stat().st_size
    _type(session, text)
    attempt = 1
    while True:
        if _wait(transcript, offset, snip, min(10, max(1, deadline - time.time()))):
            return OK, f"получено (попытка {attempt}, запись в транскрипте {name})"
        if time.time() >= deadline:
            return TIMEOUT, f"нет записи в транскрипте {name} за {timeout:.0f} с ({attempt} поп.)"
        pane = _tmux("capture-pane", "-p", "-t", session, "-S", "-8").stdout
        if snip in pane:
            log("[send_verified] текст висит в поле ввода — C-m")
            _tmux("send-keys", "-t", session, "C-m")
        else:
            attempt += 1
            log(f"[send_verified] записи нет и в поле ввода пусто — повторная отправка (поп. {attempt})")
            _type(session, text)


def send_laptop(name: str, text: str, sender: str, timeout: float = 180.0):
    tag = uuid.uuid4().hex[:6]
    body = (f"{text}  [ack:{tag} — получил? ответь: python3 ~/claude-work/system/infra/machines/laptop/msg_laptop.py from-laptop \"ack {tag}\" "
            f"--remote hub --sender {name} --to {sender}]")
    r = subprocess.run([sys.executable, str(SYSTEM_ROOT / "infra" / "machines" / "laptop" / "msg_laptop.py"), "to-laptop", body,
                        "--sender", sender, "--to", name], capture_output=True, text=True)
    if r.returncode != 0:
        return NO_TARGET, f"msg_laptop to-laptop упал: {r.stderr.strip()[:200]}"
    end = time.time() + timeout
    while time.time() < end:
        for box in (MAIL_FROM_LAPTOP, FROM_LAPTOP):
            try:
                for ln in box.read_text(encoding="utf-8").splitlines()[-200:]:
                    if f"ack {tag}" in ln and "[ack:" not in ln:
                        return OK, f"квитанция от {name}: {ln[:120]}"
            except OSError:
                pass
        time.sleep(3)
    return TIMEOUT, f"нет квитанции ack {tag} от {name} за {timeout:.0f} с (laptop мог не быть в сети / watch-laptop не работает)"


def senior_refusal(to: str, sender: str):
    """Старшему research (роль senior) пишут только через прослойку to_senior.py (лимит 1 раз в 45 мин, только research; слово пользователя 2026-11-15)
    и сам пользователь. Ответы senior → research не ограничены (адресат не senior). Прослойка ставит env TO_SENIOR_PROXY=1."""
    m = machine.NAME_RE.match(to.removeprefix("hop-"))
    if not (m and m["role"] == "senior"):
        return None
    if os.environ.get("TO_SENIOR_PROXY") == "1" or (sender or "").strip().lower() in USER_SENDERS:
        return None
    sm = machine.NAME_RE.match((sender or "").strip().removeprefix("hop-"))
    if sm and sm["role"] == "meta":      # слово пользователя 2026-11-15: мета пишет старшему напрямую, без лимита и очереди (документация)
        return None
    return ("старшему (senior) пишут только через прослойку (мета и пользователь — напрямую): "
            "python3 ~/claude-work/system/infra/chain/to_senior.py --sender <research> <senior> \"текст\" [--urgent \"почему\"] "
            "(только research, не чаще раза в 45 мин, раньше — очередь; другие роли — через research). От пользователя: --sender user.")


def tracer_refusal(to: str, sender: str):
    """Трейсеру пишут только через прослойку to_tracer.py (проверяет ctx и при ≥ 15% меняет смену; слово пользователя 2026-11-25).
    Прослойка ставит env TO_TRACER_PROXY=1; пользователь (--sender user) и мета — напрямую."""
    m = machine.NAME_RE.match(to.removeprefix("hop-"))
    if not (m and m["role"] == "tracer"):
        return None
    if os.environ.get("TO_TRACER_PROXY") == "1" or (sender or "").strip().lower() in USER_SENDERS:
        return None
    sm = machine.NAME_RE.match((sender or "").strip().removeprefix("hop-"))
    if sm and sm["role"] == "meta":
        return None
    return ("трейсеру пишут только через прослойку (мета и пользователь — напрямую): "
            "python3 ~/claude-work/system/infra/chain/to_tracer.py --caller <имя> \"задача\" — она проверит ctx трейсера, при ≥ 15% "
            "сменит его и отправит задачу с подтверждением получения.")


def send_verified(to: str, text: str, sender: str = "agent", timeout=None, laptop=None):
    refusal = senior_refusal(to, sender) or tracer_refusal(to, sender)
    if refusal:
        return REFUSED, refusal
    if laptop is None:
        laptop = to.startswith("laptop-")
    if laptop:
        return send_laptop(to, text, sender, timeout or 180.0)
    return send_tmux(to, text, timeout or 30.0)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("to")
    ap.add_argument("text")
    ap.add_argument("--sender", default=os.environ.get("AGENT_NAME", "agent"))
    ap.add_argument("--timeout", type=float, default=None)
    ap.add_argument("--laptop", action="store_true")
    a = ap.parse_args()
    code, info = send_verified(a.to, a.text, a.sender, a.timeout, a.laptop or None)
    print(f"{ {OK: 'УСПЕХ', TIMEOUT: 'ТАЙМАУТ', NO_TARGET: 'НЕТ ЦЕЛИ', REFUSED: 'ОТКАЗ'}[code] }: {info}")
    return code


if __name__ == "__main__":
    sys.exit(main())
