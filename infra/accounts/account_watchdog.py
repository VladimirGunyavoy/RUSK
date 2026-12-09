#!/usr/bin/env python3
"""Account limit watchdog — cron script, NOT an agent (cheap, no LLM call).

Backlog item "Account watchdog" (PLAN.md, meta-10 2026-09-17) part (в): a dumb
periodic check that pings every live worker/watcher/fixer/meta tmux session
running on an account whose 5h% or 7d% just crossed an alert threshold, so
whoever is mid-task finds out from a message instead of hitting a wall (5h)
or silently burning overage money (7d) — the exact failure that hit acc2
unnoticed and caused an emergency mid-shift account migration (watcher-3..6,
2026-09-17).

Reuses pick_account.py's account_records()/project() (same usage_log.jsonl,
same reset-detection logic) instead of re-deriving 5h%/7d% — one source of
truth for "how full is this account".

Deliberately dumb: no judgement about WHETHER to move, just tells the agents
running there. Deciding what to do about it is the agent's (or watcher's, or
the user's) job, same as any other pulse/sentinel message.

**Opt-out (per user request 2026-09-17): if the user has explicitly said
"burn the money"/authorized running an account past its limit on purpose,
create `.llm/chain/ALLOW_OVERAGE` (all accounts) or `.llm/chain/ALLOW_OVERAGE_accN` (just
that one) — an empty file is enough, its mere presence silences alerts for
as long as it exists. Remove it to resume alerting.**

Usage:
    python3 ~/claude-work/system/infra/accounts/account_watchdog.py [--dry-run]
Intended for its own crontab line, e.g.:
    */5 * * * * cd <repo> && /usr/bin/python3 ~/claude-work/system/infra/accounts/account_watchdog.py >> journals/_sentinel/account_watchdog.log 2>&1
"""
import functools
import fcntl
import os
import re
import shlex
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tokens"))  # agent_usage
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "chain"))   # predict (window_rate/matrix)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "machines"))  # machine.NAME_RE
import predict as PR  # noqa: E402
import ctx_burn as CB  # noqa: E402
from pick_account import ACCOUNTS, ALL_ACCOUNTS, account_records, analyze, choose, live_sessions, role_rate, SEVEN_DAY_WALL, _reserve  # noqa: E402

SYSTEM_ROOT = Path(__file__).resolve().parents[2]  # ~/claude-work/system
REPO_ROOT = Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()).resolve()  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
DAY_DIR = REPO_ROOT / ".llm" / "chain"
SENTINEL_DIR = REPO_ROOT / "journals" / "_sentinel"
STATE_PATH = SENTINEL_DIR / "watchdog_state.json"

# Две ступени (слово пользователя 2026-11-17, ARCH §Аккаунт кончается): ПРЕДУПРЕЖДЕНИЕ и СДАВАЙ; каждая — раз на окно сброса на сессию.
FIVE_WARN = 85         # 5ч ≥ 85% — предупреждение
FIVE_GIVE = 95         # 5ч ≥ 95% и до сброса > WAIT_H — сдавай; ближе к сбросу — «переждать»
WAIT_H = 0.5
WALL_MARGIN = 5        # предупреждение — за 5 п.п. до стены

# account id -> substring the statusline shows for that account, from ~/claude-work/system/accounts/accounts.json (`hint`; confirmed live
# 2026-09-17: "acc3", "acc1"). The default account has hint=null: it is whatever no other account's hint
# matches. ALL configured accounts (also disabled ones) count as "other", so a disabled account's sessions are never
# mis-attributed to the default one.
LABEL_HINTS = {int(a["id"]): a["hint"] for a in ALL_ACCOUNTS if a.get("hint")}


def allowed_override(n: int) -> bool:
    return (DAY_DIR / f"ALLOW_OVERAGE_acc{n}").exists() or (DAY_DIR / "ALLOW_OVERAGE").exists()


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_state(state: dict) -> None:
    SENTINEL_DIR.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state), encoding="utf-8")


def live_hop_sessions() -> list[str]:
    try:
        r = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"],
                            capture_output=True, text=True, timeout=10)
    except Exception:
        return []
    return [s for s in r.stdout.split() if s.startswith("hop-")]


def session_account_label(session: str) -> str | None:
    """Last non-blank line in the pane matching the statusline's account field, cheap regex reuse
    of agent_usage.py's own parser (kept separate here to avoid a subprocess-per-session just for this)."""
    from agent_usage import STATUS_RE
    try:
        r = subprocess.run(["tmux", "capture-pane", "-p", "-t", session], capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    for line in reversed(r.stdout.splitlines()):
        m = STATUS_RE.search(line)
        if m:
            return m.group("account")
    return None


def sessions_on_account(n: int, sessions_cache: dict[str, str | None]) -> list[str]:
    hint = LABEL_HINTS.get(n)
    if hint:
        return [s for s, label in sessions_cache.items() if label and hint in label]
    # default account (no hint): whatever isn't clearly one of the accounts that have a hint
    return [s for s, label in sessions_cache.items()
            if label and not any(h in label for h in LABEL_HINTS.values())]


def alert(session: str, text: str, dry: bool) -> None:
    if dry:
        print(f"[dry-run] would alert {session}: {text}")
        return
    subprocess.run(["tmux", "send-keys", "-t", session, "-l", text])
    time.sleep(1)
    subprocess.run(["tmux", "send-keys", "-t", session, "Enter"])


def wall7(n: int) -> float:
    """Стена 7д — ОДНА с pick_account: SEVEN_DAY_WALL (accounts.json defaults.seven_day_wall, 98) − reserve_7d_pct аккаунта.
    (Раньше было своё 90: pick_account пускал на acc2 при 95%, watchdog слал СДАВАЙ — новый tracer сразу сдавался.)"""
    return float(SEVEN_DAY_WALL - _reserve(n, "reserve_7d_pct"))


def pick_available(infos: dict) -> bool:
    """Выберет ли pick_account хоть какой-то аккаунт для преемника. Вызов функций pick_account в процессе: без pick_account_calls.jsonl
    и без резерва спавна (не _log_call, не apply_reserve), без пробных запросов (refresh_stale). Сбой — считаем «есть» (повторяем)."""
    try:
        win, _, _ = choose(infos, q=role_rate(None), sessions=live_sessions())
        return win is not None
    except Exception as e:
        print(f"{time.strftime('%F %T')} | pick_available: {e!r} — считаю, что аккаунт есть", flush=True)
        return True


def decide(pct5, hl5, pct7, wall):
    """-> (ступень, ось) или None. ступень: 'give' | 'wait' | 'warn'; ось '5h'|'7d' — по какому окну сброса вести антиповтор."""
    if pct7 is not None and pct7 >= wall:
        return "give", "7d"
    if pct5 is not None and pct5 >= FIVE_GIVE:
        return ("wait" if hl5 is not None and hl5 <= WAIT_H else "give"), "5h"
    if pct5 is not None and pct5 >= FIVE_WARN:
        return "warn", "5h"
    if pct7 is not None and pct7 >= wall - WALL_MARGIN:
        return "warn", "7d"
    return None


def window_key(hours_left, now=None):
    """Идентификатор окна сброса: момент сброса, округлённый до 15 мин (None — окно неизвестно)."""
    if hours_left is None:
        return "?"
    return str(round(((now or time.time()) + hours_left * 3600) / 900))


def message(key, level, pct5, pct7, wall, hl5, hl7):
    h = hl5 if level_axis_5h(level) else hl7
    head = (f"[account_watchdog] {key}: 5ч {pct5:.0f}% / 7д {pct7:.0f}% (стена {wall:.0f}%), "
            f"сброс через {'?' if h is None else f'{h:.1f}'} ч. ")
    return head + {
        "warn": "ПРЕДУПРЕЖДЕНИЕ: доведи текущий пункт, обнови HANDOFF.md, длинного не начинай.",
        "give": "СДАВАЙ: хендофф и преемник сейчас командой своей рутины (pick_account выберет другой аккаунт); отложить можно только до конца текущей операции, ≤15 мин; ожидание cron/обучения — передать преемнику. ARCH §Аккаунт кончается.",
        "wait": "5ч почти полно, но сброс < 30 мин: переждать, не сдавать (ARCH §Аккаунт кончается).",
    }[level.split(":")[0]]


def level_axis_5h(level):
    return level.endswith(":5h")


FORECAST_H = 1.0       # прогноз аккаунта: упрёмся в порог в пределах ~1 ч (и не позже сброса окна)
CLASS_SOFT = {"worker": 45, "research": 40, "mechanic": 40, "fixer": 25, "searcher": 35, "watcher": 30, "dispatcher": 30, "meta": 40,
              "explainer": 40, "senior": 45, "tracer": 30}   # зеркало ARCH §Коридоры / pulse.py (у ролей без пульса — ориентир)


def _fmt_matrix(title, pts, windows_s, now, horizons_s, lab):
    """Матрица прогнозов таблицей для человека (user 2026-12-09): строка — окно, столбцы — темп и прогноз по горизонтам.
    Начинается и кончается переводом строки; в поле ввода Claude Code LF из send-keys -l — новая строка, не отправка."""
    m, _ = PR.matrix(pts, windows_s, horizons_s, now)
    rows = [(lab(w), r["rate_per_hour"], list(r["projected"].values())) for w, r in m.items()]
    return "\n" + PR.fmt_table(title, [lab(h) for h in horizons_s], rows) + "\n"


def forecast_account(recs, pct5, hl5, pct7, hl7, wall, now=None):
    """Прогноз аккаунта по матрице predict.py (window_rate/matrix, записи ВСЕХ проектов — как у pick_account.account_records).
    -> (ось, текст) если по темпу упрёмся в FIVE_GIVE (5ч) или в стену 7д раньше сброса окна и ≤ FORECAST_H, иначе None.
    recs — (ts, five_pct, five_resets_at, seven_pct)."""
    now = now or time.time()
    p5 = [(r[0], r[1]) for r in recs]; p7 = [(r[0], r[3]) for r in recs]
    lab_m = lambda s: f"{int(s) // 60} мин"; lab_h = lambda s: f"{int(s) // 3600} ч"
    if pct5 is not None and pct5 < FIVE_GIVE and (hl5 is None or hl5 > WAIT_H):
        r = PR.window_rate(p5, 30 * 60, now)[0] or 0.0   # устойчивый темп за 30 мин (10-мин окно — шум пиков)
        hz = min(FORECAST_H, hl5) if hl5 is not None else FORECAST_H
        if r > 0 and pct5 + r * hz >= FIVE_GIVE:
            mt = _fmt_matrix("Прогноз 5ч:", p5, [m * 60 for m in PR.FAST_WINDOWS_MIN], now, [m * 60 for m in PR.FAST_WINDOWS_MIN], lab_m)
            return "5h", (f"прогноз по темпу: 5ч {pct5:.0f}% +{r:.0f}%/ч → ~{pct5 + r * hz:.0f}% за {hz:.1f} ч (порог СДАВАЙ {FIVE_GIVE}%). "
                          f"{mt}")
    if pct7 is not None and pct7 < wall:
        r = PR.window_rate(p7, 3 * 3600, now)[0] or 0.0
        hz = min(FORECAST_H, hl7) if hl7 is not None else FORECAST_H
        if r > 0 and pct7 + r * hz >= wall:
            mt = _fmt_matrix("Прогноз 7д:", p7, [h * 3600 for h in PR.SLOW_WINDOWS_H], now, [h * 3600 for h in PR.SLOW_WINDOWS_H], lab_h)
            return "7d", (f"прогноз по темпу: 7д {pct7:.0f}% +{r:.1f}%/ч → ~{pct7 + r * hz:.0f}% за {hz:.1f} ч (стена {wall:.0f}%). "
                          f"{mt}")
    return None


def is_finished(session: str) -> bool:
    """Есть метка finished_<имя> в journals/_sentinel проекта сессии (или проекта cron'а)."""
    role, name = role_of_session(session)
    if not name:
        return False
    dirs = [SENTINEL_DIR]
    proj, _ = session_project(role, name)
    if proj:
        dirs.append(proj / "journals" / "_sentinel")
    return any((d / f"finished_{name}").exists() for d in dirs)


def role_of_session(session: str):
    import machine
    m = machine.NAME_RE.match(session.removeprefix("hop-"))
    return (m["role"], session.removeprefix("hop-")) if m else (None, None)


PROJECTS_ROOT = Path.home() / "claude-work" / "projects"


@functools.lru_cache(maxsize=None)
def sentinel_dirs(root: Path) -> tuple:
    """Один обход за запуск, без venv и прогонов: glob("**/…") на каждую сессию шёл дольше 5 мин, копии из cron копились."""
    found = []
    for base, dirs, _ in os.walk(root):
        dirs[:] = [d for d in dirs if d not in {".git", "node_modules", "site-packages", "__pycache__", "wandb", "runs"} and "venv" not in d]
        if os.path.basename(base) == "journals" and "_sentinel" in dirs:
            found.append(Path(base) / "_sentinel")
    return tuple(sorted(found))


def session_project(role: str, name: str):
    """Папка проекта сессии — там, где лежит её sid_<роль>-<имя>.txt (journals/_sentinel всех проектов хаба; cron один, а сессии — разных
    проектов: sid, corridors.json и usage_log берём из проекта САМОЙ сессии, не из cwd). Сначала проект cron'а. -> (папка, sid) или (None, None)."""
    # sid_<роль>-<имя>.txt; запасной вариант sid_<имя>.txt — так назвал файл tracer-19 (роль-префикс потерян, 2026-11-25: watchdog его не видел → автохендофф не сработал)
    fns = (f"sid_{role}-{name}.txt", f"sid_{name}.txt")
    dirs = [SENTINEL_DIR] + [d for d in sentinel_dirs(PROJECTS_ROOT) if d != SENTINEL_DIR]
    for d in dirs:
        for fn in fns:
            try:
                sid = (d / fn).read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if sid:
                return d.parent.parent, sid
    return None, None


HARD_OF = {"worker": 60, "research": 50, "mechanic": 50, "fixer": 35, "searcher": 50, "watcher": 40, "dispatcher": 40, "meta": 50, "explainer": 50, "senior": 55, "tracer": 40}   # хард класса (pulse.py/ARCH §Коридоры); ориентир — софт от старта не выше харда−1


def soft_of_role(role: str, project=None, name=None) -> int:
    if name and re.fullmatch(r"s\d+", name.rsplit("-", 1)[-1]):
        role = role + "-s"       # worker-s<N> старшего: ключ corridors.json "worker-s", иначе класс worker (45), не проектный софт worker
    try:
        base = Path(project) if project else REPO_ROOT
        v = int(json.loads((base / ".llm" / "chain" / "corridors.json").read_text(encoding="utf-8"))[role]["soft"])
        if v > 0:
            return v
    except Exception:
        pass
    return CLASS_SOFT.get(role.removesuffix('-s'), 40)


def ctx_check(session: str, now=None):
    """-> (sid, текст) если ctx сессии ≥ софта роли или по матрице predict дойдёт до софта за ≤30 мин; иначе None. Любая сессия, с пульсом тоже."""
    role, name = role_of_session(session)
    if not role:
        return None
    proj, sid = session_project(role, name)
    if not sid:
        return None
    now = now or time.time()
    old = PR.LOG_PATH
    PR.LOG_PATH = str(proj / ".claude" / "usage_log.jsonl")   # лог проекта сессии
    try:
        recs = PR.load_records(session_id=sid, lookback_h=2)
    finally:
        PR.LOG_PATH = old
    pts = [(r[0], r[1]) for r in recs]
    if not pts or pts[-1][1] is None or now - pts[-1][0] > 1800:
        return None   # нет свежих данных — сессия простаивает/закрыта
    soft = soft_of_role(role, proj, name); last = pts[-1][1]
    stext = ""
    try:
        import ctx_start as CS
        hard = HARD_OF.get(role, 50)
        ss = CS.start_soft(proj, role, name, pts, hard, now)
        if ss:
            soft, stext = ss[0], " (" + CS.text(ss[1], ss[2], ss[0]) + ")"
        elif CS.pending(proj, role, name):   # как в pulse.py: c46 08.12 сдал смену на 7-й минуте по фиксированным 30%
            soft, stext = hard - 1, " (временный: софт «от старта» ещё не измерен)"
    except Exception:
        pass
    if last < soft:
        return None   # прогноз «темп высокий» заменён тревогой ctx-burn (burn_alarm_checks)
    mt = _fmt_matrix("Прогноз ctx:", pts, [m * 60 for m in PR.FAST_WINDOWS_MIN], now, [m * 60 for m in PR.FAST_WINDOWS_MIN], lambda s: f"{int(s) // 60} мин")
    info = ""
    try:
        st = burn_status(proj, sid, role, name, soft, now)
        info = " " + CB.agent_info(st, role) if st else ""
    except Exception:
        pass
    return sid, (f"[account_watchdog] {name}: ctx {last:.0f}% ≥ софта роли {soft}%{stext}.{info} {mt}"
                 f"Доведи текущий пункт, обнови HANDOFF.md, новой длинной задачи не начинай — готовь смену по своей рутине (§Смена).")


def burn_status(proj, sid, role, name, soft, now=None):
    """Метрики ctx-burn сессии (ctx_burn.status) с базой роли×модель; None — нет данных."""
    now = now or time.time()
    rows = CB.session_rows(proj, sid)
    if not rows:
        return None
    import ctx_start as CS
    key = CS.corridor_key(role, name)
    base = CB.base_for(CB.get_baseline(now), key, rows[-1][3])
    return CB.status(rows, key, soft, base, now, c_start=CB.cached_c_start(proj, name))   # старт — только из кэша ctx_start.py


ACTIVE_MIN = 30   # «активна» = cost_usd сессии вырос за последние 30 мин. Простаивающим НЕ шлём ничего (ни warn/wait, ни СДАВАЙ, ни ctx):
                  # каждое сообщение будит их с холодным кэшем (16:30 18.11: 12 простаивающих → +34% 5ч за 40 с). Статус-строка пишет в usage_log
                  # строку ~раз в минуту и у простаивающих (cost тот же) — поэтому «есть запись» активностью НЕ считается.


def cost_series(proj, sid, lookback_h=2):
    """[(ts, cost_usd)] сессии из usage_log проекта за lookback_h часов, по возрастанию ts."""
    return [(t, c) for t, c, _ in usage_series(proj, sid, lookback_h)]


def usage_series(proj, sid, lookback_h=2):
    """[(ts, cost_usd, ctx_pct|None)] сессии из usage_log проекта за lookback_h часов, по возрастанию ts."""
    import datetime
    out = []
    cut = time.time() - lookback_h * 3600
    try:
        fh = open(Path(proj) / ".claude" / "usage_log.jsonl", encoding="utf-8")
    except OSError:
        return out
    with fh:
        for line in fh:
            if sid not in line:
                continue
            try:
                r = json.loads(line)
                if r.get("session_id") != sid or r.get("cost_usd") is None:
                    continue
                t = datetime.datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            if t >= cut:
                out.append((t, float(r["cost_usd"]), r.get("ctx_pct")))
    return sorted(out)


def is_active(session: str, now=None) -> bool:
    role, name = role_of_session(session)
    if not role:
        return False
    proj, sid = session_project(role, name)
    if not sid or not proj:
        return False
    now = now or time.time()
    ser = cost_series(proj, sid)
    if not ser:
        return False
    before = [c for t, c in ser if t < now - ACTIVE_MIN * 60]
    base = before[-1] if before else ser[0][1]   # стоимость на начало окна (нет записей до окна — сессия моложе 30 мин: от её первой записи)
    return ser[-1][1] > base + 1e-9 and now - ser[-1][0] <= ACTIVE_MIN * 60


IDLE_MIN = 45          # простой без прироста cost_usd ≥ 45 мин (кэш ещё тёплый, TTL 1 ч) → одно сообщение «сдавай»
IDLE_CTX_MIN = 15      # ctx < 15% — пусть спит
IDLE_CTX_BY_ROLE = {"tracer": 10}   # слово пользователя 24.11 (meta-4): у tracer порог ниже — контекст дёшев, а простой дорог
IDLE_EXEMPT = ("dispatcher", "fixer")   # автохендофф по простою не применяется: сменяются только по ctx (слово пользователя 09.12: «пусть живёт, пока смену не сдаст»)


def idle_ctx_min(role) -> int:
    return IDLE_CTX_BY_ROLE.get(role, IDLE_CTX_MIN)
KEEP_H = 24            # keep_<имя> действует 24 ч простоя
WAIT_PULSE_MIN = 50    # пульс ожидания при waiting_bg_<имя>
WAIT_STALE_H = 24      # waiting_bg старше — в сводку dispatcher'у (не чаще раза в 6 ч)


def sentinel_files(session: str, prefix: str):
    """Существующие метки <prefix>_<имя> в journals/_sentinel проекта сессии и проекта cron'а."""
    role, name = role_of_session(session)
    if not name:
        return []
    proj, _ = session_project(role, name)
    dirs = [SENTINEL_DIR] + ([proj / "journals" / "_sentinel"] if proj else [])
    return [d / f"{prefix}_{name}" for d in dirs if (d / f"{prefix}_{name}").exists()]


def idle_info(session: str, now=None):
    """-> (простой_мин, ctx_pct, ключ_простоя) или None. Простой = с момента, когда cost_usd последний раз вырос (нет роста во всём доступном окне — от первой записи).
    Ключ простоя (sid+cost) меняется, как только cost вырос — новый простой = новое сообщение."""
    role, name = role_of_session(session)
    if not role:
        return None
    proj, sid = session_project(role, name)
    if not sid or not proj:
        return None
    now = now or time.time()
    ser = usage_series(proj, sid, lookback_h=30)
    if not ser:
        return None
    last_cost = ser[-1][1]
    t_change = next(t for t, c, _ in ser if abs(c - last_cost) < 1e-9)   # первая запись с итоговой стоимостью
    ctx = next((x for _, _, x in reversed(ser) if x is not None), None)
    return (now - t_change) / 60, ctx, f"{sid}:{last_cost:.4f}"


def idle_checks(sessions, state, now=None, dry=False):
    """Автохендофф по простою + пульс ожидания. -> события для сводки dispatcher'у."""
    now = now or time.time()
    events = []
    isent = state.setdefault("idle_sent", {}); wsent = state.setdefault("wait_pulse", {}); wstale = state.setdefault("wait_stale", {})
    for s in sessions:
        role, name = role_of_session(s)
        if not role or role in IDLE_EXEMPT or is_finished(s):
            continue
        wb = sentinel_files(s, "waiting_bg")
        if wb:
            if now - wsent.get(s, 0) >= WAIT_PULSE_MIN * 60:
                alert(s, f"[account_watchdog] пульс ожидания: проверь фоновую задачу; закончилась — `python3 ~/claude-work/system/infra/chain/roster.py mark {name} working` и работай дальше.", dry)
                wsent[s] = now
            age_h = (now - min(p.stat().st_mtime for p in wb)) / 3600
            if age_h >= WAIT_STALE_H and now - wstale.get(s, 0) >= 6 * 3600:
                events.append((s, None, f"waiting_bg_{name} висит {age_h:.0f} ч — проверь, жива ли фоновая задача", 0))
                wstale[s] = now
            continue
        info = idle_info(s, now)
        if not info:
            continue
        idle, ctx, key = info
        if idle < IDLE_MIN or ctx is None or ctx < idle_ctx_min(role) or isent.get(s) == key:
            continue
        if sentinel_files(s, "keep") and idle < KEEP_H * 3600 / 60:
            continue
        alert(s, f"[account_watchdog] простой {idle:.0f} мин, ctx {ctx:.0f}% — напиши HANDOFF.md по своей рутине и выполни `python3 ~/claude-work/system/infra/chain/roster.py mark {name} handed_off --next нет` "
                 f"(преемника не поднимай — поднимут по событию). Если ждёшь длинную фоновую задачу — вместо этого `python3 ~/claude-work/system/infra/chain/roster.py mark {name} waiting_bg --note \"что жду\"` "
                 f"и включи пульс ожидания; если идёт диалог с пользователем — `python3 ~/claude-work/system/infra/chain/roster.py mark {name} dialog`.", dry)
        isent[s] = key
        print(f"{time.strftime('%F %T')} | ПРОСТОЙ {s} {idle:.0f} мин ctx {ctx:.0f}%")
    live = set(sessions)
    for d in (isent, wsent, wstale):
        for k in [x for x in d if x not in live]:
            del d[k]
    return events


BURN_WINDOW_H = 6      # темп недели — прирост 7д% за последние 6 ч
BURN_MIN_COVER_H = 1.0 # меньше часа данных — не судим (шум)
BURN_SLACK_PP = 10     # линия бюджета: pct7 > wall7×(168−hl7)/168 + 10 п.п. (слово meta-4 24.11)
BURN_REPEAT_H = 6      # одно событие на аккаунт не чаще раза в 6 ч


def burn_forecast(recs, pct7, hl7, now=None):
    """-> (темп п.п./ч, прогноз 7д% к seven_day_resets_at) или None. recs — (ts, five_pct, five_resets_at, seven_pct)."""
    if pct7 is None or hl7 is None:
        return None
    now = now or time.time()
    r, cov, _ = PR.window_rate([(x[0], x[3]) for x in recs], BURN_WINDOW_H * 3600, now)
    if r is None or cov < BURN_MIN_COVER_H * 3600:
        return None
    return r, pct7 + max(r, 0.0) * hl7


def over_budget_line(pct7, hl7, wall) -> bool:
    """Выше линии равномерного расхода недели (wall7 за 168 ч) плюс запас BURN_SLACK_PP."""
    return pct7 > wall * (168 - hl7) / 168 + BURN_SLACK_PP


def project_dispatcher(sessions):
    """Живой dispatcher проекта cron'а (REPO_ROOT; наибольший N) — получатель событий, не привязанных к сессии."""
    best = None
    for x in sessions:
        role, name = role_of_session(x)
        if role != "dispatcher":
            continue
        proj, _ = session_project(role, name)
        if proj is not None and Path(proj).resolve() == REPO_ROOT:
            n = int(name.rsplit("-", 1)[-1])
            if best is None or n > best[0]:
                best = (n, x)
    return best[1] if best else None


def burn_checks(state, sessions, now=None, dry=False):
    """Сигнал недельного темпа (слово пользователя 24.11, meta-4): для каждого enabled аккаунта темп 7д за 6 ч → прогноз к сбросу недели;
    прогноз > стены (wall7 = 98 − reserve_7d_pct) И pct7 выше линии бюджета (over_budget_line) — одно сообщение dispatcher'у проекта, не чаще раза в 6 ч на аккаунт."""
    now = now or time.time()
    bs = state.setdefault("burn_sent", {})
    for n, (cfg, _) in ACCOUNTS.items():
        key = f"acc{n}"
        if allowed_override(n):
            continue
        recs = account_records(cfg)
        a = analyze(cfg, recs)
        pct7, hl7 = a["week"], a["week_hours_left"]
        wall = wall7(n)
        f = burn_forecast(recs, pct7, hl7, now)
        if not f or pct7 >= wall or f[1] <= wall or not over_budget_line(pct7, hl7, wall) or now - bs.get(key, 0) < BURN_REPEAT_H * 3600:
            continue   # уже у стены — это ступени СДАВАЙ, не темп
        d = project_dispatcher(sessions)
        if not d:
            continue
        alert(d, f"[account_watchdog] аккаунт {key} выгорает: 7д {pct7:.0f}%, темп {f[0]:.2f} п.п./ч (за {BURN_WINDOW_H} ч), к сбросу недели "
                 f"(через {hl7:.0f} ч) ~{f[1]:.0f}% при стене {wall:.0f}%; ставь на паузу агентов на нём (слово пользователя 24.11).", dry)
        bs[key] = now
        print(f"{time.strftime('%F %T')} | ВЫГОРАНИЕ {key} 7д={pct7:.0f}% темп={f[0]:.2f}/ч прогноз={f[1]:.0f}% -> {d}")


AUTH_REPEAT_H = 12


def auth_checks(state, sessions, now=None, dry=False):
    """Вход enabled-аккаунта «кончится ≤ DATE» (по кэшу auth_check pick_account, проб не делает): одно сообщение dispatcher'у проекта
    раз в AUTH_REPEAT_H ч на аккаунт — нужен /login пользователя (meta-4, 2026-12-07; сброс кэша после логина: pick_account.py --reauth)."""
    from pick_account import AUTH_CACHE
    now = now or time.time()
    try:
        cache = json.load(open(AUTH_CACHE))
    except (OSError, ValueError):
        return
    asent = state.setdefault("auth_sent", {})
    for n, (cfg, _) in ACCOUNTS.items():
        exp = (cache.get(cfg) or {}).get("exp")
        key = f"acc{n}"
        if not exp or now - asent.get(key, 0) < AUTH_REPEAT_H * 3600:
            continue
        d = project_dispatcher(sessions)
        if not d:
            continue
        alert(d, f"[account_watchdog] {key}: вход кончится ≤ {exp} — нужен /login пользователя (CLAUDE_CONFIG_DIR=~/{cfg} claude → /login); "
                 f"передай пользователю NEEDS-HUMAN; после логина: pick_account.py --reauth {key}.", dry)
        asent[key] = now
        print(f"{time.strftime('%F %T')} | ВХОД {key} кончится ≤ {exp} -> {d}")


def dispatcher_of(session: str, sessions):
    """Живой dispatcher проекта этой сессии (hop-<маш>-<проект>-dispatcher-N, наибольший N); нет — None."""
    import machine
    m = machine.NAME_RE.match(session.removeprefix("hop-"))
    if not m:
        return None
    best = None
    for x in sessions:
        d = machine.NAME_RE.match(x.removeprefix("hop-"))
        if d and d["role"] == "dispatcher" and d["machine"] == m["machine"] and d["project"] == m["project"]:
            n = int(d["n"])
            if best is None or n > best[0]:
                best = (n, x)
    return best[1] if best else None


def meta_of(session: str, sessions):
    """Живая meta проекта (hop-<маш>-<проект>-meta-N без finished_, наибольший N); нет — None."""
    import machine
    m = machine.NAME_RE.match(session.removeprefix("hop-"))
    best = None
    for x in sessions:
        d = machine.NAME_RE.match(x.removeprefix("hop-"))
        if m and d and d["role"] == "meta" and d["machine"] == m["machine"] and d["project"] == m["project"] and not is_finished(x):
            n = int(d["n"])
            if best is None or n > best[0]:
                best = (n, x)
    return best[1] if best else None


def send_checked(to, text, cwd, dry):
    """send_verified из папки проекта (ищет sid_/транскрипт от неё); сбой не роняет watchdog."""
    if dry:
        print(f"[dry-run] would send_verified {to}: {text}")
        return True
    old = os.getcwd()
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mail"))
        from send_verified import send_verified
        os.chdir(cwd)
        ok, info = send_verified(to, text, sender="account_watchdog")
        print(f"{time.strftime('%F %T')} | CTX-BURN send {to}: {'OK' if ok else 'НЕ ДОСТАВЛЕН'} ({info})")
        return ok
    except Exception as e:
        print(f"{time.strftime('%F %T')} | CTX-BURN send {to}: сбой {e!r}")
        return False
    finally:
        os.chdir(old)


def burn_alarm_checks(sessions, state, now=None, dry=False):
    """Тревога ctx-burn (замена «темп высокий»): только активные сессии; раз в REPEAT_S на агента → строка в JOURNAL проекта, send_verified агенту,
    его dispatcher'у, мете (META_INBOX.md + живая сессия). Пишет ctx_burn_table.json для Grafana (/burn)."""
    now = now or time.time()
    bs = state.setdefault("ctx_burn", {})
    table = []
    for s in sessions:
        role, name = role_of_session(s)
        if not role or not is_active(s, now):
            continue
        proj, sid = session_project(role, name)
        if not sid:
            continue
        try:
            soft = soft_of_role(role, proj, name)
            import ctx_start as CS
            pts = [(r[0], r[2]) for r in CB.session_rows(proj, sid)]
            ss = CS.start_soft(proj, role, name, pts, HARD_OF.get(role, 50), now)
            if ss:
                soft = ss[0]
            st = burn_status(proj, sid, role, name, soft, now)
        except Exception as e:
            print(f"{time.strftime('%F %T')} | CTX-BURN {s}: {e!r}")
            continue
        if not st:
            continue
        b = st["base"] or {}
        table.append({"agent": name, "role": role, "ctx": st["ctx"], "r30": st["r30"], "r_life": st["r_life"], "base_r": b.get("r_med"), "c_start": st["c_start"],
                      "age_h": st["age_h"], "eta_soft": st["eta_soft"], "alarm": "; ".join(st["alarms"])})
        if st["ctx"] is not None and st["ctx"] >= soft:
            continue   # софт достигнут — агент уже сдаёт смену, тревога не нужна
        if not st["alarms"] or now - bs.get(s, {}).get("t", 0) < CB.REPEAT_S:
            continue
        es = CB.top_eaters(sid, now - CB.WINDOW_S, now)
        line = CB.line_text(name, role, st, es)
        full = f"[account_watchdog] {line}. {CB.agent_info(st, role)} {CB.ECONOMY}."
        CB.journal_line(proj, line)
        CB.log_alarm(name, role, st, es, now) if not dry else None
        send_checked(s, full, proj, dry)
        d = dispatcher_of(s, sessions)
        if d and d != s:
            send_checked(d, "[account_watchdog] агент жжёт ctx: " + line, proj, dry)
        if not dry:
            CB.meta_report(proj, line)
        m = meta_of(s, sessions)
        if m and m != s:
            send_checked(m, "[account_watchdog] ТЕМП ВЫСОКИЙ у агента: " + line, proj, dry)
        bs[s] = {"t": now, "sid": sid}
        print(f"{time.strftime('%F %T')} | CTX-BURN {s}: {line[:160]}")
    for s in [x for x in bs if x not in set(sessions)]:
        del bs[s]
    if not dry:
        try:
            CB.TABLE_PATH.write_text(json.dumps({"t": now, "rows": table}, ensure_ascii=False))
        except OSError:
            pass


NO_RESEARCH_MIN = 10        # нет живого research столько минут — событие (user 2026-12-09: «рисерчер ДОЛЖЕН быть на месте»)
NO_RESEARCH_REPEAT_MIN = 15
CHAIN_ROLES = ("worker", "dispatcher", "research", "senior", "meta")   # цепочка идёт, пока жива хоть одна такая сессия без finished_


def research_stopped(proj: Path) -> bool:
    """CHAIN_STOPPED / USER_STOP (слово пользователя) или SOLVED в STATUS/JOURNAL — research не нужен."""
    chain = proj / ".llm" / "chain"
    if any((d / f).exists() for d in (proj / "journals" / "_sentinel", chain) for f in ("CHAIN_STOPPED", "USER_STOP")):
        return True
    for f in ("STATUS.md", "JOURNAL.md"):
        try:   # только метка (начало строки или поле «| SOLVED |»), не слово в тексте
            if re.search(r"(?m)(^[#*\- ]*|\| *)SOLVED\b", (chain / f).read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            pass
    return False


def spawn_research(proj: Path, name: str) -> bool:
    """Шаблон RESEARCH_ROUTINE §Финиш."""
    pick = subprocess.run([sys.executable, str(Path(__file__).with_name("pick_account.py")), "--env", "--trust", str(proj), "--role", "research"],
                          cwd=proj, capture_output=True, text=True, timeout=120)
    if pick.returncode != 0:
        print(f"{time.strftime('%F %T')} | RESEARCH {name} не поднят: {pick.stderr.strip()[:300]}")
        return False
    subprocess.run(["tmux", "new-session", "-d", "-s", f"hop-{name}", "-c", str(proj), *shlex.split(pick.stdout), "claude", "-n", name,
                    "--remote-control", name, "--permission-mode", "auto", "--model", "opus", "--effort", "high",
                    f"Цепочка: ты звено {name}. Прочитай ~/claude-work/system/llm/routines/RESEARCH_ROUTINE.md и выполни §Старт."])
    return subprocess.run(["tmux", "has-session", "-t", f"hop-{name}"], capture_output=True).returncode == 0


def research_checks(sessions, state, now=None, dry=False, spawn=spawn_research):
    """Проект с идущей цепочкой без живого research ≥ NO_RESEARCH_MIN: событие dispatcher'у, нет dispatcher'а — поднять самому.
    Проекты берутся по живым сессиям: заброшенные папки с journals/_sentinel не трогаем; где research ни разу не было — тоже."""
    import machine
    now = now or time.time()
    chains = {}   # (папка, маш, проект) -> [(роль, n, сессия)] без finished_
    for s in sessions:
        m = machine.NAME_RE.match(s.removeprefix("hop-"))
        if not m or m["role"] not in CHAIN_ROLES or is_finished(s):
            continue
        proj, _ = session_project(m["role"], s.removeprefix("hop-"))
        if proj:
            chains.setdefault((proj, m["machine"], m["project"]), []).append((m["role"], int(m["n"]), s))
    st = state.setdefault("no_research", {})
    seen = set()
    for (proj, mach, pname), live in chains.items():
        key = f"{mach}-{pname}"
        prefix = f"{key}-research-"
        sdir = proj / "journals" / "_sentinel"
        past = [int(x) for f in sdir.glob(f"*{prefix}*") for x in re.findall(re.escape(prefix) + r"(\d+)", f.name)]
        # живой research ищем по всем tmux-сессиям: у свежей ещё нет sid-файла
        if any(s.startswith(f"hop-{prefix}") and not is_finished(s) and not (sdir / f"finished_{s[4:]}").exists() for s in sessions):
            continue
        if not past or research_stopped(proj):
            continue
        seen.add(key)
        r = st.setdefault(key, {"since": now, "last": 0})
        mins = (now - r["since"]) / 60
        if mins < NO_RESEARCH_MIN or now - r["last"] < NO_RESEARCH_REPEAT_MIN * 60:
            continue
        r["last"] = now
        disp = max(((n, s) for role, n, s in live if role == "dispatcher"), default=None)
        if disp:
            alert(disp[1], f"[account_watchdog] {key}: нет живого research {mins:.0f} мин — подними преемника (RESEARCH §Финиш).", dry)
            print(f"{time.strftime('%F %T')} | НЕТ-RESEARCH {key} {mins:.0f} мин -> {disp[1]}")
            continue
        used = past + [int(s.rsplit("-", 1)[1]) for s in sessions if s.startswith(f"hop-{prefix}") and s.rsplit("-", 1)[1].isdigit()]
        name = f"{prefix}{max(used) + 1}"
        if dry:
            print(f"[dry-run] would spawn {name} in {proj}")
        elif spawn(proj, name):
            with open(proj / ".llm" / "chain" / "JOURNAL.md", "a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%F %T')} | account_watchdog | info | watchdog: поднят research-{max(used) + 1} (нет живого research {mins:.0f} мин, dispatcher'а нет)\n")
            print(f"{time.strftime('%F %T')} | RESEARCH поднят {name}")
    for k in [k for k in st if k not in seen]:
        del st[k]


def roster_checks(sessions, state, now=None, dry=False):
    """Реестр ролей (roster.py): автоотметки dead/idle; «нужен новый» ≥ 10 мин → событие dispatcher'у проекта (research — как в research_checks,
    там же автоподъём, здесь его пропускаем, чтобы не слать дважды). Сбой реестра watchdog не роняет."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "chain"))
        import roster
        now = now or time.time()
        for proj, name, what in roster.tick(now=now, dry=dry):
            print(f"{time.strftime('%F %T')} | ROSTER {what} {name}")
        for proj in roster.all_projects():
            rows = roster.snapshot(proj)
            for r, mins in roster.need_events(proj, rows, state, now=now):
                if r["role"] == "research":
                    continue
                d = next((x for x in rows if x["role"] == "dispatcher" and x["write_to"].startswith("hop-")), None)
                if d:
                    alert(d["write_to"], f"[account_watchdog] реестр ролей: {r['slot']} — нужен новый агент {mins:.0f} мин ({r['need_why']}); "
                                         f"воскресить: {r['resurrect']}. Подними/воскреси (roster.py show).", dry)
                    print(f"{time.strftime('%F %T')} | НУЖЕН-НОВЫЙ {proj.name}:{r['slot']} {mins:.0f} мин -> {d['write_to']}")
    except Exception as e:
        print(f"{time.strftime('%F %T')} | roster_checks сбой: {e!r}")


def give_in_summary(n: int) -> bool:
    """Повтор СДАВАЙ попадает в сводку dispatcher'у только №1, №3 и дальше каждый 6-й (9, 15, … ≈ раз в 30 мин) — иначе застрявшая роль будит его каждые 5 мин."""
    return n in (1, 3) or (n > 3 and (n - 3) % 6 == 0)


def summarize(events, sessions, dry):
    """ОДНА сводка на dispatcher'а проекта за тик (слово пользователя 2026-11-17): кто, аккаунт, ступень, № повтора. Нет событий — тишина
    (каждое сообщение будит dispatcher'а). Нет dispatcher'а проекта — пропуск."""
    by = {}
    for s, key, what, n in events:
        if what == "СДАВАЙ" and not give_in_summary(n):
            continue
        d = dispatcher_of(s, sessions)
        if d:
            by.setdefault(d, []).append((s, key, what, n))
    for d, evs in by.items():
        lines = [f"{s.removeprefix('hop-')} ({key or 'ctx'}): {what}" + (f", повтор №{n}" if n > 1 else "") for s, key, what, n in evs]
        alert(d, f"[account_watchdog → dispatcher] за этот тик ({len(evs)}): " + "; ".join(lines) +
              ". Сдача не выполнена там, где идут повторы — смотри DISPATCHER_ROUTINE §Событие.", dry)
        print(f"{time.strftime('%F %T')} | СВОДКА -> {d}: {len(evs)} событий")


# ---- burn10: жирный расход за 10 мин (слово пользователя 2026-12-09 через meta-4/meta-5; fixer-30) ----
BURN10_PP = 8              # прирост 5ч% аккаунта за 10 мин — «жирно»
BURN10_AGENT_USD = 1.5     # один агент потратил за 10 мин ≥ этой суммы — «жирно»
BURN10_FORECAST_MIN_PP = 2 # прогноз «95% раньше сброса» судим только при приросте ≥ 2 п.п. (иначе шум целых процентов)
BURN10_REPEAT_MIN = 15     # не чаще раза в 15 мин на аккаунт
BURN10_WIN_S = 600


def burn10_delta(recs, now):
    """recs (ts, five_pct, resets_at, seven_pct) -> (pct_сейчас, прирост п.п. за ~10 мин, resets_at) или None (нет данных, дыра, сброс окна внутри)."""
    cur = [r for r in recs if r[0] <= now and r[1] is not None]
    if not cur or now - cur[-1][0] > 300:
        return None
    base = [r for r in cur if r[0] <= now - BURN10_WIN_S]
    if not base or now - base[-1][0] > 2 * BURN10_WIN_S or base[-1][2] != cur[-1][2]:
        return None
    return cur[-1][1], cur[-1][1] - base[-1][1], cur[-1][2]


def burn10_spend(sessions, now):
    """[(сессия, $ за 10 мин)] по usage_log проекта каждой сессии, по убыванию. База — последняя запись ≤ now−10 мин, иначе первая в окне (новая сессия — с её старта)."""
    out = []
    for s in sessions:
        role, name = role_of_session(s)
        if not role:
            continue
        proj, sid = session_project(role, name)
        if not sid:
            continue
        ser = [x for x in usage_series(proj, sid, (time.time() - now) / 3600 + 0.5) if x[0] <= now]
        if not ser or now - ser[-1][0] > BURN10_WIN_S:
            continue
        old = [x for x in ser if x[0] <= now - BURN10_WIN_S]
        d = ser[-1][1] - (old[-1][1] if old else ser[0][1])
        if d > 0.005:
            out.append((s, d))
    return sorted(out, key=lambda x: -x[1])


def burn10_verdict(pct, pp, resets_at, spend, now):
    """-> (причины, eta95|None). Жирно = любое: pp ≥ BURN10_PP; прогноз 95% раньше сброса (при pp ≥ BURN10_FORECAST_MIN_PP); агент ≥ BURN10_AGENT_USD."""
    why, eta = [], None
    if pp > 0:
        eta = now + max(95 - pct, 0) / (pp * 6) * 3600
    if pp >= BURN10_PP:
        why.append(f"прирост {pp:.0f} п.п. ≥ {BURN10_PP}")
    if eta and pp >= BURN10_FORECAST_MIN_PP and resets_at and eta < resets_at:
        why.append("95% раньше сброса")
    if spend and spend[0][1] >= BURN10_AGENT_USD:
        why.append(f"агент ${spend[0][1]:.2f} ≥ ${BURN10_AGENT_USD}")
    return why, eta


def burn10_who(role, proj):
    """roster.py who <роль> из папки проекта -> hop-имя или None."""
    try:
        r = subprocess.run([sys.executable, str(SYSTEM_ROOT / "infra" / "chain" / "roster.py"), "who", role], cwd=str(proj),
                           capture_output=True, text=True, timeout=30)
    except Exception:
        return None
    out = r.stdout.strip().splitlines()
    return out[0] if r.returncode == 0 and out else None


def burn10_senior(leader, proj, sessions):
    """Старший по иерархии: worker/tracer/searcher → research; worker-s → senior; research → senior (нет — dispatcher); остальные → meta."""
    role, name = role_of_session(leader)
    if re.search(r"-worker-s\d+$", name or ""):
        order = ["senior"]
    elif role in ("worker", "tracer", "searcher"):
        order = ["research"]
    elif role == "research":
        order = ["senior", "dispatcher"]
    else:
        order = ["meta"]
    for r in order:
        w = burn10_who(r, proj)
        if w and w in sessions and w != leader:
            return w
    return None


def burn10_checks(sessions, state, sessions_cache, now=None, dry=False):
    """Раз в 5 мин: по каждому enabled аккаунту — прирост 5ч% за 10 мин и $ по сессиям; «жирно» → лидеру, старшему по иерархии, мете (+META_INBOX, JOURNAL проекта)."""
    now = now or time.time()
    bs = state.setdefault("burn10", {})
    for n, (cfg, _) in ACCOUNTS.items():
        key = f"acc{n}"
        if allowed_override(n) or now - bs.get(key, 0) < BURN10_REPEAT_MIN * 60:
            continue
        d = burn10_delta(account_records(cfg), now)
        if not d:
            continue
        pct, pp, resets_at = d
        spend = burn10_spend(sessions_on_account(n, sessions_cache), now)
        why, eta = burn10_verdict(pct, pp, resets_at, spend, now)
        if not why:
            continue
        total = sum(x[1] for x in spend) or 1
        top = ", ".join(f"{role_of_session(s)[1]} ${c:.2f} ({c / total * 100:.0f}%)" for s, c in spend[:3]) or "нет данных по сессиям"
        hm = lambda t: time.strftime("%H:%M", time.localtime(t))
        pace = f"при таком темпе 95% в {hm(eta)}" if eta else "темп нулевой"
        body = (f"аккаунт {key} горит: +{pp:.0f} п.п. за 10 мин (5ч {pct}%), {pace} (сброс {hm(resets_at) if resets_at else '?'}). Топ: {top}. [{'; '.join(why)}]")
        leader = spend[0][0] if spend else None
        lproj = session_project(*role_of_session(leader))[0] if leader else None
        proj = lproj or REPO_ROOT
        line = f"burn10 | {key} | +{pp:.0f} п.п./10 мин | топ: {top}"
        CB.journal_line(proj, line) if not dry else print(f"[dry-run] JOURNAL {proj}: {line}")
        meta = burn10_who("meta", proj) or (meta_of(leader, sessions) if leader else None)
        if not dry:
            try:
                with open(Path(proj) / ".llm" / "chain" / "META_INBOX.md", "a", encoding="utf-8") as fh:
                    fh.write(f"- {time.strftime('%F %H:%M', time.localtime(now))} | burn10 | {body}\n")
            except OSError:
                pass
        senior = burn10_senior(leader, proj, sessions) if leader else None
        sent = set()
        def tell(to, text):
            if to and to not in sent and to in sessions:
                sent.add(to)
                if not send_checked(to, text, proj, dry):
                    alert(to, text, dry)
        tell(leader, f"[account_watchdog] {body}. Ты лидер расхода. Меры (без пользователя, слово 09.12): не запускай тяжёлое, сожми ход, при ctx выше софта сдай смену.")
        tell(senior, f"[account_watchdog] {body}. Меры (без пользователя, слово 09.12): пауза или перенос агентов этого аккаунта на другой (pick_account), новые спавны не на него.")
        tell(meta, f"[account_watchdog] {body}. Старшие уведомлены: {', '.join(sorted(sent - {meta})) or 'никого'}. Меры без пользователя (слово 09.12): проверь, что они приняты; нет — паузь агентов аккаунта сам.")
        bs[key] = now
        print(f"{time.strftime('%F %T', time.localtime(now))} | BURN10 {key} +{pp:.0f}пп топ: {top} -> {sorted(sent)}")


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description=(__doc__ or "account watchdog").strip().splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="не слать алерты в tmux, только печатать")
    ap.add_argument("--burn10-replay", metavar="HH:MM", help="прогнать burn10 на сегодняшний момент (dry, состояния не пишет)")
    args = ap.parse_args()
    dry = args.dry_run
    if args.burn10_replay:
        h, m = map(int, args.burn10_replay.split(":"))
        t = time.mktime(time.localtime()[:3] + (h, m, 0, 0, 0, -1))
        ss = live_hop_sessions()
        burn10_checks(ss, {}, {s: session_account_label(s) for s in ss}, now=t, dry=True)
        return 0
    lock = open("/tmp/.account_watchdog.lock", "w")  # одна копия на хаб
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    state = load_state()
    sessions = live_hop_sessions()
    sessions_cache = {s: session_account_label(s) for s in sessions}

    events = []   # (сессия, аккаунт|None, что, №повтора) — для сводки dispatcher'у
    for n, (cfg, _) in ACCOUNTS.items():
        a = analyze(cfg, account_records(cfg))
        pct5, hl5, pct7, hl7 = a["pct5"], a["hours_left"], a["week"], a["week_hours_left"]
        key = f"acc{n}"
        if allowed_override(n) or (pct5 is None and pct7 is None):
            continue
        wall = wall7(n)
        d = decide(pct5, hl5, pct7 if pct7 is not None else None, wall)
        fc = ""
        if not d:   # порогов ещё нет — смотрим прогноз по темпу аккаунта (ПРЕДУПРЕЖДЕНИЕ раньше порога)
            f = forecast_account(account_records(cfg), pct5, hl5, pct7, hl7, wall)
            if not f:
                continue
            d = ("warn", f[0]); fc = f[1]
        level, axis = d
        wk = window_key(hl5 if axis == "5h" else hl7)
        text = message(key, f"{level}:{axis}", pct5 or 0, pct7 or 0, wall, hl5, hl7)
        if fc:
            text = text.replace(" ПРЕДУПРЕЖДЕНИЕ:", " ПРЕДУПРЕЖДЕНИЕ (раньше порога): " + fc + "Действие:", 1)
        sent = state.setdefault(key, {}).setdefault("sent", {})
        avail = None
        for s in sessions_on_account(n, sessions_cache):
            rec = sent.setdefault(s, {})
            if not is_active(s) or (level != "give" and is_finished(s)):
                continue   # простаивающим не шлём ничего (в т.ч. СДАВАЙ — будит с холодным кэшем); сданным — warn/wait
            if level == "give":
                # СДАВАЙ повторяется каждый тик, пока сессия жива и нет finished_<имя> (слово пользователя 2026-11-17: worker-b20 отложил сдачу на 40 мин)
                if is_finished(s):
                    continue
                g = rec.get("give_state")
                if not g or g.get("wk") != wk:
                    g = rec["give_state"] = {"wk": wk, "t0": time.time(), "n": 0}
                if avail is None:
                    avail = pick_available({m: analyze(c, account_records(c)) for m, (c, _) in ACCOUNTS.items()})
                if not avail:   # сдавать некуда: одно сообщение, дальше тишина до смены окна/появления аккаунта
                    if not g.get("noacc"):
                        g["noacc"] = True
                        alert(s, f"[account_watchdog] {key}: {pct5:.0f}%/{pct7:.0f}% — СДАВАЙ, но pick_account сейчас никого не выбирает (код 1): "
                                 f"аккаунтов нет: хендофф, `python3 ~/claude-work/system/infra/chain/roster.py mark {role_of_session(s)[1]} handed_off --next нет`, преемника не поднимай — поднимет research/dispatcher, "
                                 f"когда pick_account даст аккаунт.", dry)
                        events.append((s, key, "СДАВАЙ: аккаунтов нет", g["n"]))
                        print(f"{time.strftime('%F %T')} | GIVE-НЕКУДА {key} -> {s}")
                    continue
                g.pop("noacc", None)
                g["n"] += 1; rec["give"] = wk
                msg = text if g["n"] == 1 else (f"[ПОВТОР №{g['n']}, сдача не выполнена с {time.strftime('%H:%M', time.localtime(g['t0']))}] " + text)
                alert(s, msg, dry)
                events.append((s, key, "СДАВАЙ", g["n"]))
                print(f"{time.strftime('%F %T')} | GIVE#{g['n']} {key} {axis} 5ч={pct5} 7д={pct7} -> {s}")
                continue
            if rec.get(level) == wk or (level == "warn" and rec.get("give") == wk):
                continue   # эта ступень в этом окне сброса уже слана этой сессии
            alert(s, text, dry)
            events.append((s, key, {"warn": "ПРЕДУПРЕЖДЕНИЕ", "wait": "переждать"}.get(level, level), 0))
            rec[level] = wk
            print(f"{time.strftime('%F %T')} | {level.upper()} {key} {axis} 5ч={pct5} 7д={pct7} -> {s}")
        live = set(sessions)
        for s in [x for x in sent if x not in live]:
            del sent[s]   # сессии нет — запись не копим

    # ctx — у ВСЕХ живых сессий (в т.ч. с пульсом, слово пользователя 2026-11-17): раз за смену (сессия+sid)
    cs = state.setdefault("ctx_sent", {})
    for s in sessions:
        c = ctx_check(s) if is_active(s) else None
        if c and cs.get(s) != c[0]:
            alert(s, c[1], dry)
            events.append((s, None, "ctx", 0))
            cs[s] = c[0]
            print(f"{time.strftime('%F %T')} | CTX {s} -> {c[1][:110]}")
    for s in [x for x in cs if x not in set(sessions)]:
        del cs[s]
    events += idle_checks(sessions, state, dry=dry)
    burn_checks(state, sessions, dry=dry)
    burn_alarm_checks(sessions, state, dry=dry)
    burn10_checks(sessions, state, sessions_cache, dry=dry)
    auth_checks(state, sessions, dry=dry)
    summarize(events, sessions, dry)
    research_checks(sessions, state, dry=dry)
    roster_checks(sessions, state, dry=dry)
    if not dry:
        save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
