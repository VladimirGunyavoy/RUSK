#!/usr/bin/env python3
"""to_senior — прослойка «research → senior» (слово пользователя 2026-11-15: «лимит на частоту обращений к сеньору… раз в час и только
ресерчер… кнопку "срочно"»; meta-1 / fixer-3). Правила: RESEARCH_ROUTINE §Со старшим, SENIOR_ROUTINE §Связь с research.

  to_senior.py --sender <имя research> <senior> "текст" [--urgent "почему"] [--project DIR]
  to_senior.py --flush [--project DIR]            # cron каждые 10 мин из каждого проекта: доставить очередь, если 45 мин прошло

* Пропускает только роль research (по имени отправителя, machine.py NAME_RE); иначе отказ (код 4) с подсказкой «через research».
* Лимит — 1 доставка в 45 мин на пару (проект, senior); состояние — <проект>/journals/_sentinel/to_senior.json ({senior: {last_sent, notified}}).
  В пределах 45 мин — НЕ отказ: сообщение уходит в очередь <проект>/journals/_sentinel/to_senior_queue.jsonl, отправителю — «в очереди, уйдёт ~HH:MM».
* Доставка — send_verified.py (с проверкой получения), ПАКЕТОМ: все накопленные сообщения одним текстом «[от research-N, k сообщ. за 45 мин] …».
* --urgent «почему» — сразу, мимо лимита (отсчёт 45 мин не сбрасывается, очередь не трогается); строка в to_senior_urgent.log (время, кто, адресат, причина).
* --flush: нет живого senior — очередь остаётся, research'у (отправителю) раз в 45 мин сообщается об этом.
Коды: 0 доставлено/в очереди, 2 не подтверждено (текст остался в очереди), 3 нет senior (в очереди), 4 отказ (не research / не senior).
send_verified.py пропускает сообщения роли senior только от этой прослойки (env TO_SENIOR_PROXY=1) и от пользователя."""
import argparse
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "machines"))
sys.path.insert(0, str(HERE.parent / "mail"))
import machine  # noqa: E402

LIMIT_S = 2700   # 45 мин (слово пользователя 16.11)
OK, UNCONFIRMED, NO_SENIOR, REFUSED = 0, 2, 3, 4


def sentinel(project) -> Path:
    d = (Path(project).resolve() if project else machine.project_root()) / "journals" / "_sentinel"
    d.mkdir(parents=True, exist_ok=True)
    return d


def role_of(name: str):
    m = machine.NAME_RE.match(name.removeprefix("hop-"))
    return m["role"] if m else None


def deliver(senior: str, text: str, sender: str):
    """(код send_verified, инфо). Отдельная функция — в тестах подменяется."""
    os.environ["TO_SENIOR_PROXY"] = "1"
    import send_verified as sv
    sv_root = sv.SENTINEL
    sv.SENTINEL = sentinel(os.environ.get("CHAIN_PROJECT"))  # транскрипт senior ищется в проекте прослойки
    try:
        return sv.send_verified(senior, text, sender)
    finally:
        sv.SENTINEL = sv_root


def senior_alive(senior: str) -> bool:
    import send_verified as sv
    return sv.find_session(senior) is not None


class Store:
    def __init__(self, sent: Path, lock=True):
        self.sent = sent
        self.state_f = sent / "to_senior.json"
        self.queue_f = sent / "to_senior_queue.jsonl"
        self.log_f = sent / "to_senior_urgent.log"
        self.lock = open(sent / ".to_senior.lock", "w") if lock else None
        if self.lock:
            fcntl.flock(self.lock, fcntl.LOCK_EX)   # одна доставка за раз (cron --flush и ручной вызов не удвоят пакет)

    def close(self):
        if self.lock:
            self.lock.close(); self.lock = None

    def state(self):
        try:
            return json.loads(self.state_f.read_text())
        except (OSError, ValueError):
            return {}

    def save_state(self, s):
        tmp = self.state_f.with_name(self.state_f.name + ".tmp")
        tmp.write_text(json.dumps(s, ensure_ascii=False, indent=1))
        os.replace(tmp, self.state_f)

    def queue(self):
        out = []
        try:
            for ln in self.queue_f.read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
        except OSError:
            pass
        return out

    def save_queue(self, q):
        tmp = self.queue_f.with_name(self.queue_f.name + ".tmp")
        tmp.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in q), encoding="utf-8")
        os.replace(tmp, self.queue_f)


def hhmm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


def batch_text(items, now):
    senders = sorted({i["sender"].removeprefix("hop-") for i in items})
    head = f"[от {', '.join(senders)}, {len(items)} сообщ. за 45 мин]"
    if len(items) == 1:
        return f"{head} {items[0]['text']}"
    return head + "\n" + "\n".join(f"{n}) {hhmm(i['ts'])}: {i['text']}" for n, i in enumerate(items, 1))


def flush_one(st: Store, senior: str, now: float, force_notify=True):
    """Доставить накопленную очередь senior'у, если 45 мин прошло. -> (код, текст-сообщение)."""
    q = st.queue(); mine = [i for i in q if i["senior"] == senior]
    if not mine:
        return OK, "очередь пуста"
    s = st.state(); ent = s.setdefault(senior, {}); last = ent.get("last_sent", 0)
    if now - last < LIMIT_S:
        return OK, f"рано: уйдёт ~{hhmm(last + LIMIT_S)}"
    if not senior_alive(senior):
        if force_notify and now - ent.get("notified", 0) >= LIMIT_S:
            ent["notified"] = now; st.save_state(s)
            for snd in sorted({i["sender"] for i in mine}):
                try:
                    deliver_note(snd, f"to_senior: {senior} не жив — {len(mine)} сообщ. остаются в очереди (journals/_sentinel/to_senior_queue.jsonl); "
                                      f"подними преемника (SENIOR_ROUTINE §Работа и смена) — доставлю сам.")
                except Exception:
                    pass
        return NO_SENIOR, f"{senior} не жив, {len(mine)} сообщ. в очереди"
    code, info = deliver(senior, batch_text(mine, now), mine[-1]["sender"])
    if code != 0:
        return UNCONFIRMED, f"доставка не подтверждена ({info}); осталось в очереди"
    ent["last_sent"] = now; ent.pop("notified", None); st.save_state(s)
    st.save_queue([i for i in q if i["senior"] != senior])
    return OK, f"доставлено пакетом ({len(mine)} сообщ.)"


def deliver_note(sender, text):
    import send_verified as sv
    sv.send_verified(sender, text, "to_senior")


def cmd_send(a):
    now = time.time()
    if role_of(a.sender) != "research":
        print(f"ОТКАЗ: старшему пишет только research (отправитель {a.sender!r}, роль {role_of(a.sender)!r}). "
              f"Передай вопрос через research своего проекта — он ведёт очередь и будит старшего (RESEARCH_ROUTINE §Со старшим).")
        return REFUSED
    if role_of(a.senior) != "senior":
        print(f"ОТКАЗ: адресат {a.senior!r} — не senior (роль {role_of(a.senior)!r}); прослойка только для старшего research.")
        return REFUSED
    senior = a.senior.removeprefix("hop-"); sender = a.sender.removeprefix("hop-")
    if re.search(r"RESULT|итог|вывод", a.text, re.I) and "traj:" not in a.text:
        # слово пользователя 17.11: итог без разбора траекторий — не отклоняем, помечаем (RESEARCH_ROUTINE «Траектории — через tracer»)
        a.text = "[без traj] " + a.text
        print("to_senior: в тексте итог/RESULT, но нет «traj:» — приписал «[без traj] »; траектории разбирает tracer (RESEARCH_ROUTINE).")
    st = Store(sentinel(a.project))
    try:
        return _send_locked(st, a, senior, sender, now)
    finally:
        st.close()


def _send_locked(st, a, senior, sender, now):
    if a.urgent:
        with open(st.log_f, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%F %T', time.localtime(now))} | {sender} -> {senior} | {a.urgent}\n")
        code, info = deliver(senior, f"[от {sender}, СРОЧНО: {a.urgent}] {a.text}", sender)
        print(("доставлено срочно (лимит не сброшен): " if code == 0 else "срочно не доставлено: ") + info)
        return OK if code == 0 else (NO_SENIOR if code == 3 else UNCONFIRMED)
    q = st.queue(); q.append(dict(ts=now, sender=sender, senior=senior, text=a.text)); st.save_queue(q)
    last = st.state().get(senior, {}).get("last_sent", 0)
    if now - last < LIMIT_S:
        print(f"в очереди, уйдёт ~{hhmm(last + LIMIT_S)} (лимит: 1 обращение в 45 мин к {senior}; допиши в очередь, не дублируй; срочное — --urgent \"почему\")")
        return OK
    code, msg = flush_one(st, senior, now)
    print(msg)
    return code


def cmd_flush(a):
    st = Store(sentinel(a.project)); now = time.time(); worst = OK
    try:
        for senior in sorted({i["senior"] for i in st.queue()}):
            code, msg = flush_one(st, senior, now)
            print(f"{senior}: {msg}")
            worst = max(worst, code) if code else worst
    finally:
        st.close()
    return OK if worst in (OK, NO_SENIOR) else worst


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("senior", nargs="?"); ap.add_argument("text", nargs="?")
    ap.add_argument("--sender"); ap.add_argument("--urgent"); ap.add_argument("--flush", action="store_true")
    ap.add_argument("--project")
    a = ap.parse_args()
    if a.flush:
        return cmd_flush(a)
    if not (a.sender and a.senior and a.text):
        ap.error("нужно: --sender <research> <senior> \"текст\"  (или --flush)")
    return cmd_send(a)


if __name__ == "__main__":
    sys.exit(main())
