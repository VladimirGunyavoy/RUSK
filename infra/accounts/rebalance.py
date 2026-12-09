#!/usr/bin/env python3
"""rebalance — раз в час (cron хаба, без токенов) переносит ЖИВЫЕ сессии с перегруженного аккаунта: шлёт им сигнал «доведи шаг,
сделай HANDOFF, передай звено». Правило/пороги/исключения/текст — ARCHITECTURE_CURRENT.md §Балансировка аккаунтов (слово пользователя 2026-11-02).
Логику выбора не дублирует: infos/refresh/live_sessions/_reserve/choose — из pick_account.py.

  rebalance.py [--dry-run] [--no-probe]
Запускать из папки хаба-проекта (cron: cd …/myproject): там `journals/_sentinel/rebalance.log` и `rebalance_sent.json` (антиповтор 3 ч).
Перекос: на A есть активные сессии цепочки и есть годный (choose, с резервом) B, где
  p5(A) ≥ 50 и p5(A) − p5(B) ≥ 30, либо p7(A) − p7(B) ≥ 25 при сбросе 7д у A позже чем через сутки.
Не трогает: meta, fixer посреди задачи (в crontab есть его pulse.py), сессии моложе 30 мин, имена не по схеме <маш>-<проект>-<роль>-<N>
(интерактивные сессии пользователя), тех, кому сигнал слали < 3 ч назад."""
import json, os, re, subprocess, sys, time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "mail"))
sys.path.insert(0, os.path.join(HERE, "..", "machines"))
if "--no-probe" not in sys.argv and "--probe" not in sys.argv:
    sys.argv.append("--no-probe")     # cron без токенов: пробных запросов не делаем (данные — из usage_log/last_status)
import pick_account as P
from machine import ROLES      # один источник списка ролей (infra/machines/machine.py)

P5_MIN, P5_GAP, P7_GAP, P7_RESET_MIN_H = 50.0, 30.0, 25.0, 24.0
MIN_AGE_MIN, REPEAT_H = 30.0, 3.0
NAME_RE = re.compile(r"^[a-z0-9]+-[a-z0-9]+-(%s)-[a-z0-9]+$" % "|".join(ROLES))
SKIP_ROLES = ("meta",)
DRY = "--dry-run" in sys.argv
HUB = os.getcwd()
SENT_PATH = os.path.join(HUB, "journals", "_sentinel", "rebalance_sent.json")
LOG_PATH_RB = os.path.join(HUB, "journals", "_sentinel", "rebalance.log")


def need_move(a, b):
    """Перекос A относительно B (dict infos). Возвращает текст причины или None."""
    p5a, p5b, p7a, p7b = a.get("pct5"), b.get("pct5"), a.get("week"), b.get("week")
    if None in (p5a, p5b, p7a, p7b):
        return None
    if p5a >= P5_MIN and p5a - p5b >= P5_GAP:
        return f"5ч {p5a:.0f}% против {p5b:.0f}% (разница {p5a - p5b:.0f} п.п.)"
    h7 = a.get("week_hours_left")
    if p7a - p7b >= P7_GAP and (h7 is None or h7 > P7_RESET_MIN_H):
        return f"7д {p7a:.0f}% против {p7b:.0f}% (разница {p7a - p7b:.0f} п.п., сброс 7д через {h7 if h7 is not None else '?'} ч)"
    return None


def pick_target(infos, src, sessions):
    """Лучший годный B≠A: тот же choose(), что при спавне (с резервом пользователя, стеной 7д, простоем), без аккаунта A."""
    rest = {n: v for n, v in infos.items() if n != src}
    if not rest:
        return None
    win = P.choose(rest, sessions=sessions)[0]
    return win


def pane_info():
    """{имя сессии без hop-: (cwd панели, возраст claude, мин)} по tmux."""
    out = {}
    try:
        txt = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{session_name}\t#{pane_current_path}\t#{pane_pid}"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return out
    for ln in txt.splitlines():
        try:
            sess, cwd, pid = ln.split("\t")
            age = (time.time() - os.stat(f"/proc/{pid}").st_ctime) / 60
        except (ValueError, OSError):
            continue
        out[sess[4:] if sess.startswith("hop-") else sess] = (cwd, age)
    return out


def session_costs():
    """{имя: последний cost_usd} из usage_log — «самая дорогая» сессия = самая нагруженная."""
    cost = {}
    try:
        with P.open_log() as fh:
            for ln in fh:
                if '"name"' not in ln:
                    continue
                try:
                    r = json.loads(ln)
                    cost[r["name"]] = float(r["cost_usd"])
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    return cost


def pulsing_fixers():
    try:
        tab = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return set(re.findall(r"pulse\.py fixer (\S+)", tab))


def load_sent():
    try:
        with open(SENT_PATH) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_sent(d):
    os.makedirs(os.path.dirname(SENT_PATH), exist_ok=True)
    tmp = SENT_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(d, fh)
    os.replace(tmp, SENT_PATH)


def log(msg):
    line = f"{datetime.now():%F %T} | {msg}"
    print(line)
    if not DRY:
        os.makedirs(os.path.dirname(LOG_PATH_RB), exist_ok=True)
        with open(LOG_PATH_RB, "a") as fh:
            fh.write(line + "\n")


def signal_text(name, label_a, reason, label_b):
    return (f"[rebalance, слово пользователя] Аккаунт {label_a} перегружен: {reason}; свободнее и годен {label_b}. "
            f"Сделай: (1) доведи текущий шаг (запущенный расчёт не бросай — он живёт без агента); (2) обнови HANDOFF.md роли; "
            f"(3) передай звено по §Смена своей рутины — преемника подними сам, даже если обычно его поднимает пользователь "
            f"(этот сигнал = слово пользователя); pick_account.py выберет менее загруженный аккаунт; (4) причину в строке done пиши: rebalance. "
            f"Если ты сейчас посреди нерасторжимой операции — закончи её и только потом передавай.")


def journal_row(project_dir, name, text):
    p = os.path.join(project_dir, ".llm", "chain", "JOURNAL.md")
    if DRY or not os.path.isfile(p):
        return
    try:
        with open(p, "a") as fh:
            fh.write(f"{name} | rebalance | {text}\n")
    except OSError:
        pass


def plan(infos, sessions, panes, costs, sent, fixers, now=None):
    """Чистая функция плана: [(имя, аккаунт A, причина, B, cwd)] — кому слать. Ничего не отправляет."""
    now = now or time.time()
    out, notes = [], []
    for a in infos:
        act = sessions.get(a, {}).get("active", [])
        if not act:
            continue
        tgt = None
        reason = None
        # B — лучший годный; причину проверяем относительно него
        b = pick_target(infos, a, sessions)
        if b is not None:
            reason = need_move(infos[a], infos[b])
            tgt = b
        if not reason:
            continue
        cand = []
        for nm in act:
            m = NAME_RE.match(nm)
            if not m:
                notes.append(f"{nm}: пропуск — имя не по схеме (интерактивная сессия пользователя)")
                continue
            role = m.group(1)
            if role in SKIP_ROLES:
                notes.append(f"{nm}: пропуск — meta")
                continue
            if role == "fixer" and nm in fixers:
                notes.append(f"{nm}: пропуск — fixer посреди задачи (есть пульс)")
                continue
            cwd, age = panes.get(nm, (None, 0.0))
            if cwd is None:
                notes.append(f"{nm}: пропуск — нет tmux-панели")
                continue
            if age < MIN_AGE_MIN:
                notes.append(f"{nm}: пропуск — моложе {MIN_AGE_MIN:g} мин ({age:.0f})")
                continue
            if now - sent.get(nm, 0) < REPEAT_H * 3600:
                notes.append(f"{nm}: пропуск — сигнал слали {(now - sent[nm]) / 3600:.1f} ч назад")
                continue
            cand.append(nm)
        cand.sort(key=lambda n: -costs.get(n, 0.0))
        for nm in cand:
            out.append((nm, a, reason, tgt, panes[nm][0]))
    return out, notes


def main():
    recs = {n: P.account_records(cfg) for n, (cfg, _) in P.ACCOUNTS.items()}
    infos = {n: P.analyze(cfg, recs[n]) for n, (cfg, _) in P.ACCOUNTS.items()}
    P._save_cache(P._CACHE)
    P.refresh_stale(infos)
    sessions = P.live_sessions()
    lab = {int(a["id"]): a.get("label", f"acc{a['id']}") for a in P.ALL_ACCOUNTS}
    lab = {n: f"acc{n} {lab.get(n, '')}".strip() for n in infos}
    summary = "; ".join(f"{lab[n]}: 5ч {i['pct5'] if i['pct5'] is None else round(i['pct5'])}% 7д {i['week'] if i['week'] is None else round(i['week'])}% "
                        f"сессий {len(sessions.get(n, {}).get('active', []))}" for n, i in infos.items())
    sent = load_sent()
    todo, notes = plan(infos, sessions, pane_info(), session_costs(), sent, pulsing_fixers())
    log(("DRY " if DRY else "") + "срез: " + summary)
    for n in notes:
        log("  " + n)
    if not todo:
        log("  перекоса нет или некого просить")
        return 0
    from send_verified import send_verified
    for nm, a, reason, b, cwd in todo:
        text = signal_text(nm, lab[a], reason, lab[b])
        if DRY:
            log(f"  БЫЛ БЫ сигнал → {nm} (cwd {cwd}): {lab[a]} → {lab[b]}, {reason}")
            continue
        try:
            os.chdir(cwd)      # send_verified ищет sid_/транскрипт от папки проекта сессии
            ok, info = send_verified(nm, text, sender="rebalance")
        except Exception as e:     # один сбой не должен ронять остальные
            ok, info = False, repr(e)
        finally:
            os.chdir(HUB)
        log(f"  сигнал → {nm}: {'OK' if ok else 'НЕ ДОСТАВЛЕН'} ({info}) | {lab[a]} → {lab[b]}, {reason}")
        if ok:
            sent[nm] = time.time()
            save_sent(sent)
            journal_row(cwd, nm, f"сигнал перенести звено: {lab[a]} → {lab[b]}, {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
