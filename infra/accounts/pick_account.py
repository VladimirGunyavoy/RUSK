#!/usr/bin/env python3
"""Pick the Claude account for a new agent.

Decision of the user, 2026-09-16: «пусть каждый агент спавнит нового агента исходя из того где недельный
лимит меньше, если 5-лимит позволяет». Refined 2026-09-16 ~15:3x: a snapshot 5h% isn't enough — an account
can look fine right now and still run out mid-shift. So for each account this:
  1. takes its LAST KNOWN 5h%/7d%/reset time, from any session, however old (an idle account with nothing
     running in the last hour used to read as "unknown" and get ranked last — wrong, it just means nobody
     is spending on it right now, not that its usage is unknown);

Bug found 2026-09-19 (user, after worker-22 got spawned on acc1 while it sat at 7d~98%, and separately acc2
found sitting at 7d=100% while this script was about to hand it out as the winner): the "however old" promise
above was never actually implemented for the LOOKBACK_H=12h-windowed shared log. An account idle longer than
that window (nobody currently running there) produced an all-None `project()` result, and `main()` folded
that into `(info[n][3] or 0) < SEVEN_DAY_CAP` — "no data" silently became "0% used", the best-looking score,
so a genuinely near-limit-or-over-limit idle account could still win. Fix: each account's own config dir
already carries a `last_status.json` written by Claude Code itself on every turn — `rate_limits.seven_day/
five_hour.{used_percentage,resets_at}` — which is the account's true last-known state regardless of how long
ago that was (no window needed, and it already carries the reset timestamp the same way `five_hour_resets_at`
did). That file, not the windowed shared log, is now the source for `last_pct`/`last_week`/reset times; the
shared log is only still used to estimate the *current burn rate* for the 1h projection.
  2. measures its CURRENT burn rate (%/hour) since the last real reset, from every session's records on
     that account combined (this already reflects however many agents are concurrently running there);
  3. projects that rate forward **one hour** (not all the way to reset — a rate measured over a short, noisy
     window blown up across 4-5 hours to reset produced nonsense, e.g. 553%, right after one account's own
     reset when only a couple of fast-burning points existed; user, 2026-09-16 ~17:5x: «проекцию нужно делать
     не знаю, на час вперёд» — a fixed short horizon caps how far a noisy short-sample rate gets extrapolated).
     Capped at the actual time left if the window resets sooner than an hour. If the projection clears 100%,
     spawning there now is close to pointless: the new agent goes into WAIT soon
     («ставить агента на акк1 сейчас смысла мало, он уйдёт в ожидание»).
Among accounts under the hard 90% cap right now, the one with the LOWER 1h projection wins outright — not a
100%-or-bust gate (user, 2026-09-16 ~18:0x: «вероятно чтобы это не ломалось так нужно делать проекцию на оба
аккаунта и брать меньший» — comparing both projections directly is more robust than a hard cutoff that one
noisy account could fail while still being the better of the two). 7-day usage only breaks an exact tie
between equal projections. If neither account is under 90% right now, nothing is returned.

ВЫКЛЮЧЕНИЕ АККАУНТА — только по слову пользователя (2026-11-24, acc4): enabled=false в accounts.json
(+ disabled_note с цитатой и датой). Включается обратно тоже только по его слову. Выключенный аккаунт не выбирается,
не мониторится (watchdog/rebalance), а resurrect.py не воскрешает на нём сессии.

Usage:
  python3 ~/claude-work/system/infra/accounts/pick_account.py          # prints "1" or "2"; exit 1 (prints nothing) if no account clears
  python3 ~/claude-work/system/infra/accounts/pick_account.py --env    # prints the env prefix for tmux: env HOME=… CLAUDE_CONFIG_DIR=… | env -u CLAUDE_CONFIG_DIR HOME=…
  python3 ~/claude-work/system/infra/accounts/pick_account.py --why    # human-readable reasoning on stderr
  python3 ~/claude-work/system/infra/accounts/pick_account.py --history [N]  # last N logged calls (default 20), one line each
  Every call (any flags) appends a JSONL record to journals/_sentinel/pick_account_calls.jsonl —
  ts/caller session/cwd/argv/all accounts' pct5/week/rate/verdict/winner — so a past pick can be reviewed
  without re-deriving state from usage_log.jsonl (user, 2026-09-24 23:3x).
  --shift-pct N    the new shift's own 5h spend (default 35; ~25 for the 30/40 corridor test)
  --shift-hours H  shift length (default 3)
  --accounts PATH  account list (default ~/claude-work/system/accounts/accounts.json, env PICK_ACCOUNT_CONFIG)
  --no-reserve     проба: вызов не считается спавном (иначе следующий вызов в течение 10 мин добавит +shift-pct к выбранному аккаунту)
  --wait-until     when nothing fits: print epoch of the nearest 5h reset (exit 1)

REWRITE 2026-09-22 (user-approved): priorities (1) even spend of WEEKLY limits, (2) a shift must not hit the 5h
wall. Rule: hard screen 5h<90 & 7d<90 (no data = out) -> end-of-shift 5h forecast (see shift_forecast) ->
among forecast<90 take the MIN 7d (tie: lower forecast) -> if none: lowest forecast when <100, else nothing.
Accounts come from ~/claude-work/system/accounts/accounts.json (enabled flag), not code. The 1-hour projection of the older rule
survives only in project() for account_watchdog.py.

Bug found live 2026-09-24 (worker-42, user asked to investigate after a chain hop landed on the wrong
account): each account's `last_status.json` is a SINGLE file that every concurrent Claude Code session on
that account overwrites on its own turns — "last writer wins" across sessions, not one authoritative source.
Caught red-handed: `--why` calls one second apart showed acc2's 7d bounce 35%->28%->35% with no reset in
between, and separately its five_hour briefly read back as missing entirely (silently degrading to the
log-fallback path). A read landing on the wrong session's stale/incomplete snapshot can make a perfectly
idle account look worse than it is or, worse, look like "no data" and get hard-excluded by choose() — which
is exactly what sent a new agent to the caller's own already-loaded account instead of the intended idle
one. Fix: `_stabilize()` keeps a small cross-call cache (`journals/_sentinel/pick_account_cache.json`,
keyed by account+window) of the highest pct seen for the window's `resets_at`; real usage cannot fall within
a window, so a lower or missing reading is a stale/racy write from a DIFFERENT session and gets replaced by
the cached high-water mark instead of trusted at face value. A genuinely new `resets_at` (an actual reset)
restarts the cache for that window.

REWRITE 2026-10-12 (meta-1 + пользователь, `.llm/roles/meta/proposal_limit_forecast.md`; поводы: отказы 13:30–14:20 при свободном acc2 —
темп считался со всплеска, возраст данных — по mtime last_status.json, спавн резервировал 35% на 10 мин; факты и replay — там же).
ПРАВИЛА A–G заменяют «отсев 5ч<90 & 7д<90 → прогноз конца смены → минимум 7д» (описания выше устарели, оставлены как история багов):
  A. возраст данных = с последней записи аккаунта с выросшим cost_usd по ВСЕМ логам проекта (`_log_paths`: usage_log.jsonl и
     usage_log_hub.jsonl папки проекта и родителей до projects/<проект>); mtime last_status.json — не возраст (простаивающие сессии
     переписывают его каждую минуту). hub_usage_sync.py — в cron ноута (*/2).
  B. темп аккаунта r = прирост 5ч% за последние 30 мин (rate_window_min), правый край — сейчас; нет записи свежее idle_minutes (15) — 0.
  C. темп нового агента q — по роли `--role <research|worker|searcher|fixer|meta>` (defaults.role_rate → пересчёт из лога (медиана $/ч роли × %5ч/$ аккаунта) → старт 10/8/4/3/3/3/3, без роли 10). Резерв спавнов за 10 мин: p5 += q·прошедшее время, r += q (вместо +35%). `--shift-pct N` = q·H.
  D. 5ч по простою: стена через t = (100−p5)/(r+q); t ≥ min(до сброса 5ч, смена) — простой 0; иначе простой = до сброса − t;
     годен при простое ≤ max_stall_min (20). Нет годных — пусто + «ждать до T» (`--wait-until` печатает epoch).
  E. 7д по запасу в час: g = (100−p7)/часов до сброса 7д; среди годных побеждает больший g (тай-брейк — меньший простой). Стена:
     p7 + k·(r+q)·min(смена, до сброса 7д) < seven_day_wall (98), k = weekly_per_5h (0.13 по usage_log), иначе аккаунт исключён.
  F. `--why`: k·r > g — «этим темпом неделя кончится раньше сброса».
  G. данные устарели (age > idle_minutes) при 7д ≥ probe_p7_min (80): пробный запрос `claude -p ok --model haiku --output-format stream-json
     --verbose --no-session-persistence` на аккаунт (~$0.002, 4 с) отдаёт rate_limit_event с unifiedWindows (свежие %/resetsAt обоих окон);
     не удался — аккаунт не выдаётся (`blocked`). `--no-probe` отключает.
Конфиг `defaults`: idle_minutes, five_hour_stop (85: 5ч ≥ порога — не брать, иначе платные кредиты), rate_window_min, max_stall_min, seven_day_wall, probe_p7_min, weekly_per_5h, role_rate{}.
  H. сессии на аккаунте (fixer-2, 2026-10-12): live_sessions() — живые claude в tmux по CLAUDE_CONFIG_DIR (aliases из accounts.json), активные (расход за idle_minutes
     или поднята <30 мин назад) отдельно от простаивающих; аккаунты с ≥ defaults.max_active_sessions (2) активных откладываются, среди остальных — меньше активных,
     затем G/E. Все заняты — наименее занятый (с пометкой). Пустой выбор теперь всегда с причиной в stderr (не только в --why).
Внешний интерфейс прежний: `--env`/`--why`/`--history`/`--wait-until`/`--no-reserve`/`--shift-hours`, project()/account_records() для account_watchdog.
"""
import contextlib
import heapq
import json
import os
import re
import sys
import time
from datetime import datetime

SYSTEM_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # ~/claude-work/system
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "machines"))
import machine as _machine  # noqa: E402
REPO_ROOT = str(_machine.project_root())  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
LOG_PATH = os.path.join(REPO_ROOT, ".claude", "usage_log.jsonl")

EXTRA_LOGS = [os.path.join(REPO_ROOT, ".claude", n) for n in ("usage_log_hub.jsonl",)]  # расход агентов ДРУГОЙ машины (ноут тянет хабовый лог, hub_usage_sync.py)
_TS_RE = re.compile(r'"ts":\s*"([^"]+)"')


def _log_paths():
    """Все логи расхода проекта: usage_log.jsonl и usage_log_hub.jsonl (копия хаба) в `.claude/` папки проекта и её родителей до
    `projects/<проект>` — statusLine пишет по cwd сессии (laptop worker-2/3 запущены из proj/, pick_account — из proj/proj2/myproject/),
    читать один лог значило не видеть чужой расход (meta-1, 2026-10-12)."""
    seen, out, d = set(), [], REPO_ROOT
    for _ in range(5):
        for n in ("usage_log.jsonl", "usage_log_hub.jsonl"):
            q = os.path.join(d, ".claude", n)
            if os.path.exists(q) and os.path.realpath(q) not in seen:
                seen.add(os.path.realpath(q))
                out.append(q)
        up = os.path.dirname(d)
        if up == d or os.path.basename(up) == "projects" or os.path.basename(d) == "projects":
            break
        d = up
    return out


FOREIGN_TAIL = 3_000_000   # байт с конца для логов ДРУГИХ проектов/машин (5 МБ файл ≈ 8–12 ч записей: LOOKBACK_H покрыт, спавн не тормозит)


def _foreign_logs(own):
    """Логи расхода ВСЕХ проектов хаба (`~/claude-work/projects/**/.claude/usage_log*.jsonl`, кроме *_archive*), которых нет в `own`, —
    включая usage_log_<машина>.jsonl (vps1/vps2/laptop, pull_usage.py/laptop_usage_sync). Лимиты 5ч/7д — свойство аккаунта, а аккаунты
    общие для всех проектов и машин (meta-1, 2026-11-16): без этого прогноз не видит расход соседнего проекта и удалённых машин.
    Свежесть: файл, не менявшийся дольше 2·LOOKBACK_H, пропускаем."""
    import glob
    seen = {os.path.realpath(q) for q in own}
    root = os.path.join(HOME, "claude-work", "projects")
    if not os.path.realpath(REPO_ROOT).startswith(os.path.realpath(root) + os.sep):
        return []              # не проект хаба (тесты, временные папки) — чужих логов нет
    out = []
    for depth in range(1, 5):
        for q in sorted(glob.glob(os.path.join(root, *["*"] * depth, ".claude", "usage_log*.jsonl"))):
            r = os.path.realpath(q)
            if r in seen or "_archive" in os.path.basename(q):
                continue
            seen.add(r)
            try:
                if time.time() - os.path.getmtime(q) > 2 * LOOKBACK_H * 3600:
                    continue
            except OSError:
                continue
            out.append(q)
    return out


def _open_tail(path, limit=FOREIGN_TAIL):
    """Файл, позиционированный на целую строку не дальше `limit` байт от конца."""
    fh = open(path, encoding="utf-8", errors="replace")
    try:
        size = os.fstat(fh.fileno()).st_size
        if size > limit:
            fh.seek(size - limit)
            fh.readline()          # обрезанная строка
    except OSError:
        pass
    return fh


@contextlib.contextmanager
def open_log():
    """Строки всех логов расхода проекта (_log_paths), по возрастанию ts. Нет ни одного файла — FileNotFoundError, как раньше."""
    paths = _log_paths()
    if len(paths) == 1:
        with open(paths[0], encoding="utf-8") as fh:
            yield fh
        return
    fhs = [open(p, encoding="utf-8") for p in paths]
    if not fhs:
        raise FileNotFoundError(LOG_PATH)
    try:
        key = lambda ln: (_TS_RE.search(ln).group(1) if _TS_RE.search(ln) else "")
        yield heapq.merge(*fhs, key=key)
    finally:
        for f in fhs:
            f.close()

@contextlib.contextmanager
def open_log_tagged():
    """Как open_log, но элементы — (is_hub_copy, line): копия лога ДРУГОЙ машины (usage_log_hub.jsonl) помечена. Нужно, чтобы записи
    чужой машины не приписывались аккаунту по имени папки: `.claude` на хабе — другой аккаунт, не тот же, что `.claude` на ноуте."""
    paths = _log_paths()
    if not paths:
        raise FileNotFoundError(LOG_PATH)
    fhs = [(os.path.basename(p) != "usage_log.jsonl", open(p, encoding="utf-8")) for p in paths]
    for p in _foreign_logs(paths):     # чужие проекты/машины: только хвост; hub-метка у side-файлов (usage_log_<машина>), у usage_log.jsonl соседнего проекта — нет
        try:
            fhs.append((os.path.basename(p) != "usage_log.jsonl", _open_tail(p)))
        except OSError:
            pass
    try:
        key = lambda t: (_TS_RE.search(t[1]).group(1) if _TS_RE.search(t[1]) else "")
        tag = lambda hub, fh: ((hub, ln) for ln in fh)   # функцией: в генераторе внутри списка hub связался бы с последним файлом
        yield heapq.merge(*[tag(hub, fh) for hub, fh in fhs], key=key)
    finally:
        for _, f in fhs:
            f.close()


def _belongs(d, cfg, ra7, hub):
    """Запись лога — этого аккаунта? Аккаунт опознаётся по `seven_day_resets_at` (общий для всех сессий и машин одного логина на всю неделю),
    а не по имени config_dir (на разных машинах одно и то же имя — разные аккаунты, а один логин может лежать в разных папках:
    hub `.claude-acc1` = ноут `.claude`). Записи с другим resets_at не относим. Нет resets_at (statusLine до первого ответа)
    или он у аккаунта неизвестен — только записи ЭТОЙ машины по имени папки (чужую машину не знаем)."""
    r = d.get("seven_day_resets_at")
    if r is not None and ra7 is not None:
        try:
            return abs(float(r) - float(ra7)) < 1
        except (TypeError, ValueError):
            return False
    return (not hub) and d.get("account") == cfg


HOME = os.path.expanduser("~")
RESET_DROP = 20         # points: a fall this deep is a real 5h reset, anything smaller is a stale reading
LOOKBACK_H = 12          # how far back to read — enough to always contain the last reset
PROJECTION_H = 1.0       # how far ahead to extrapolate the burn rate (user, 2026-09-16 ~17:5x)

# --- account list: ~/claude-work/system/accounts/accounts.json — машинный конфиг вне папок проектов (аккаунты принадлежат
# машине, не проекту; каталог переопределяется env CHAIN_HOME, файл — env PICK_ACCOUNT_CONFIG или --accounts PATH), NOT hard-coded.
# User 2026-09-22: the number of paid accounts varies; a disabled/missing one is skipped everywhere.
CHAIN_HOME = os.environ.get("CHAIN_HOME") or os.path.join(SYSTEM_ROOT, "accounts")
DEFAULT_CONFIG = os.path.join(CHAIN_HOME, "accounts.json")
_FALLBACK = {"defaults": {}, "accounts": [
    {"id": 1, "config_dir": ".claude-acc1", "label": "acc1 acc1", "hint": "acc1", "default": False, "enabled": True},
    {"id": 2, "config_dir": ".claude", "label": "acc2", "hint": None, "default": True, "enabled": True},
    {"id": 3, "config_dir": ".claude-acc3", "label": "acc3 acc3", "hint": "acc3", "default": False, "enabled": True}]}


def load_config(path=None):
    path = path or os.environ.get("PICK_ACCOUNT_CONFIG") or DEFAULT_CONFIG
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        print(f"pick_account: конфиг {path} не читается ({e}) — беру встроенный список из 3 аккаунтов", file=sys.stderr)
        return _FALLBACK


def build_accounts(conf):
    """{id: (config_dir_name, env_prefix)} for ENABLED accounts only (same shape the old hard-coded dict had —
    account_watchdog.py iterates it as `for n, (cfg, _) in ACCOUNTS.items()`)."""
    out = {}
    for a in conf.get("accounts", []):
        if not a.get("enabled", True):
            continue
        cfg = a["config_dir"]
        # HOME обязателен: без него (claude, поднятый из bash-тула агента) statusLine `python3 ~/…` не работает — нет ctx и usage_log
        env = f"env -u CLAUDE_CONFIG_DIR HOME={HOME}" if a.get("default") else f"env HOME={HOME} CLAUDE_CONFIG_DIR={os.path.join(HOME, cfg)}"
        out[int(a["id"])] = (cfg, env)
    return out


def _arg(name, default=None):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


CONFIG = load_config(_arg("--accounts"))
ACCOUNTS = build_accounts(CONFIG)                       # enabled only
ALL_ACCOUNTS = CONFIG.get("accounts", [])               # incl. disabled (labels/hints for watchdog attribution)
_D = CONFIG.get("defaults", {})
FIVE_HOUR_CAP = float(_D.get("five_hour_cap", 90))
SEVEN_DAY_CAP = float(_D.get("seven_day_cap", 90))     # hard exclusion, not just a tie-break (user, 2026-09-17 — acc2 picked twice at 7d=100%)
SHIFT_HOURS = float(_arg("--shift-hours", _D.get("shift_hours", 3)))
IDLE_MIN = float(_D.get("idle_minutes", 15))            # аккаунт без записи с изменившимся cost дольше этого — не грузится, темп 0
RATE_WINDOW_MIN = float(_D.get("rate_window_min", 30))  # B: темп аккаунта = прирост 5ч% за последние столько минут
FIVE_HOUR_STOP = float(_D.get("five_hour_stop", 85))     # 5ч ≥ порога — аккаунт не берём даже если сброс скоро: пока ждём сброс, новый агент упрётся в лимит и уйдёт на платные кредиты (2026-10-13, worker-10 на acc2 при 94%)
MAX_STALL_MIN = float(_D.get("max_stall_min", 20))      # D: годен, если новому агенту придётся ждать сброса 5ч не дольше
SEVEN_DAY_WALL = float(_D.get("seven_day_wall", 98))    # E: стена недельного лимита (% после смены) вместо отсева «7д ≥ 90»
PROBE_P7_MIN = float(_D.get("probe_p7_min", 80))        # G: при устаревших данных и 7д ≥ этого — пробный запрос, иначе не выдавать
ROLE_RATE = {"research": 10.0, "worker": 8.0, "searcher": 4.0, "fixer": 3.0, "meta": 3.0, "dispatcher": 3.0, "explainer": 3.0, "mechanic": 3.0, "senior": 5.0, "tracer": 4.0, "default": 10.0}   # C: старт, пока в логе мало данных
_ROLE_RATE_CFG = {k: float(v) for k, v in (_D.get("role_rate") or {}).items()}   # явный конфиг сильнее пересчёта из лога
ROLE_RATE.update(_ROLE_RATE_CFG)
PCT_PER_USD_DEFAULT = 1.4                               # %5ч на $ (fixer-5 2026-09-22), если по логу аккаунта не вычислить
_ROLE_RATE_LOG = None
STALE_H = float(_D.get("stale_hours", 1.0))             # данным старше — в --why помечаем «прогноз, данных нет N ч»
WEEK_PER_5H = float(_D.get("weekly_per_5h", 0.13))      # сколько % недельного лимита стоит 1% 5ч-окна (usage_log 2026-10-12: 0.126–0.152, медиана 0.13)
SHIFT_5H_PCT = float(_arg("--shift-pct", _D.get("shift_5h_pct", 35)))   # ~$23 shift x 1.4 %/$ (fixer-5 2026-09-22); ~25 for the 30/40 corridor test


def read_last_status(cfg):
    """Authoritative last-known state for this account, straight from its own last_status.json (written by
    Claude Code on every turn — survives however long the account has been idle, unlike the windowed shared
    log). Returns (five_hour_pct, five_hour_resets_at, seven_day_pct, seven_day_resets_at) or all-None if the
    file is missing/malformed/has never recorded rate limits."""
    path = os.path.join(HOME, cfg, "last_status.json")
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return None, None, None, None
    rl = (d or {}).get("rate_limits") or {}
    fh_, sd = rl.get("five_hour") or {}, rl.get("seven_day") or {}
    return fh_.get("used_percentage"), fh_.get("resets_at"), sd.get("used_percentage"), sd.get("resets_at")


def read_log_fallback(cfg):
    """Last KNOWN (pct, resets_at) pair per window for this account from the WHOLE shared usage_log.jsonl
    (no lookback window), for when last_status.json carries rate_limits: null — its newest session simply
    hasn't had an API response yet (2026-09-21, acc3: file present, rate_limits null, account looked
    "нет данных" though its 5h/7d resets were known from earlier records). Only records with a non-null
    pct AND resets_at count. Returns ((five_pct, five_ra), (week_pct, week_ra)); pairs are (None, None) if
    nothing was ever logged."""
    five = week = (None, None)
    try:
        with open_log_tagged() as fh:
            for hub, line in fh:
                if hub or cfg not in line:   # чужая машина — по имени папки не опознать (см. _belongs)
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("account") != cfg:
                    continue
                if d.get("five_hour_pct") is not None and d.get("five_hour_resets_at"):
                    five = (d["five_hour_pct"], d["five_hour_resets_at"])
                if d.get("seven_day_pct") is not None and d.get("seven_day_resets_at"):
                    week = (d["seven_day_pct"], d["seven_day_resets_at"])
    except FileNotFoundError:
        pass
    return five, week


def last_activity_ts(cfg):
    """Epoch of the newest usage_log.jsonl record of this account (None if it has none)."""
    best = None
    try:
        with open_log_tagged() as fh:
            for hub, line in fh:
                if hub or cfg not in line:
                    continue
                try:
                    d = json.loads(line)
                    if d.get("account") != cfg:
                        continue
                    t = datetime.fromisoformat(d["ts"].replace("Z", "+00:00")).timestamp()
                except (json.JSONDecodeError, KeyError, ValueError):
                    continue
                best = t if best is None or t > best else best
    except FileNotFoundError:
        pass
    return best


def status_age_h(cfg):
    """Возраст last_status.json в часах (mtime) — None, если файла нет."""
    try:
        return (time.time() - os.path.getmtime(os.path.join(HOME, cfg, "last_status.json"))) / 3600
    except OSError:
        return None


SOURCE = {}   # cfg -> "status" | "log (5h, 7d)" | "none", for --why

CACHE_PATH = os.path.join(REPO_ROOT, "journals", "_sentinel", "pick_account_cache.json")
CALL_LOG_PATH = os.path.join(REPO_ROOT, "journals", "_sentinel", "pick_account_calls.jsonl")


def _load_cache():
    try:
        with open(CACHE_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_cache(cache):
    try:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
        os.replace(tmp, CACHE_PATH)
    except OSError:
        pass  # best-effort; a missing cache just means no smoothing this run


_CACHE = _load_cache()
EARLY_RESET_DROP = 15.0   # падение pct внутри окна с тем же resets_at на ≥15 п.п. — досрочный сброс, а не гонка сессий


def _stabilize(cfg, window, pct, resets_at, fresh=None):
    """Cross-call smoothing for one account/window ("five_hour"|"seven_day") — see module docstring's
    2026-09-24 bug note. `pct` can only rise within a window; a reading that is lower than, or missing
    where, the cached high-water mark for the SAME `resets_at` is a stale/racy write from a different
    session on the same account and gets replaced. Returns the (possibly corrected) (pct, resets_at)."""
    key = f"{cfg}:{window}"
    entry = _CACHE.get(key)
    now = time.time()
    if pct is None:
        if entry and entry.get("resets_at") and entry["resets_at"] > now:
            return entry["pct"], entry["resets_at_raw"]
        return None, resets_at
    ra = float(resets_at) if resets_at else None
    ra_key = int(ra) if ra is not None else None
    if entry is None or entry.get("resets_at_key") != ra_key:
        _CACHE[key] = {"pct": pct, "resets_at": ra, "resets_at_key": ra_key, "resets_at_raw": resets_at}
        return pct, resets_at
    if fresh is not None and abs(pct - entry["pct"]) >= EARLY_RESET_DROP:
        # Большое расхождение с кэшем в ту или другую сторону внутри одного окна: либо досрочный сброс лимита (2026-11-12,
        # research-39: 7д acc2 77→11, acc3 86→3 при прежнем resets_at — кэш держал старый максимум, «никто не годится»), либо
        # протухший снимок долгоживущей сессии (норма гонки: 7д acc1 27/37/44/25/22 при настоящих 64; после сброса те же
        # снимки завышают, 7д acc2 11→43). Судья — НОВЕЙШАЯ запись лога с движением cost_usd (= свежий ответ API).
        fp = fresh()
        if fp is not None:
            _CACHE[key] = {"pct": fp, "resets_at": ra, "resets_at_key": ra_key, "resets_at_raw": resets_at}
            return fp, resets_at
    if pct < entry["pct"]:
        return entry["pct"], entry["resets_at_raw"]
    entry["pct"], entry["resets_at_raw"] = pct, resets_at
    return pct, resets_at


_FRESH = {}


def fresh_pct(cfg, field):
    """pct из НОВЕЙШЕЙ записи лога по аккаунту, где cost_usd сдвинулся (свежий ответ API, а не повтор статус-строки протухшей
    сессии); field — "five_hour_pct" | "seven_day_pct". None — таких записей нет. Один проход лога на аккаунт за процесс."""
    if cfg not in _FRESH:
        newest, last_cost = {}, {}
        ra7 = read_last_status(cfg)[3]
        try:
            with open_log_tagged() as fh:
                for hub, line in fh:
                    if cfg not in line and not hub:
                        continue
                    try:
                        d = json.loads(line)
                        ts = datetime.fromisoformat(d["ts"].replace("Z", "+00:00")).timestamp()
                    except Exception:
                        continue
                    if not _belongs(d, cfg, ra7, hub):
                        continue
                    sid, cost = d.get("session_id"), d.get("cost_usd")
                    if cost is None:
                        continue
                    moved = sid not in last_cost or cost > last_cost[sid] + 1e-9
                    last_cost[sid] = cost
                    if moved:
                        for f in ("five_hour_pct", "seven_day_pct"):
                            if d.get(f) is not None and (f not in newest or ts >= newest[f][0]):
                                newest[f] = (ts, float(d[f]))
        except FileNotFoundError:
            pass
        _FRESH[cfg] = newest
    v = _FRESH[cfg].get(field)
    return v[1] if v else None


def last_known(cfg):
    """read_last_status(), but each window that last_status.json lacks is filled from the log's last known
    (pct, resets_at). A known reset time in the past means that window has since dropped to 0 (project()
    applies that), so a stale-but-dated reading is still usable — it is never treated as unknown. Both
    windows then go through `_stabilize()` to smooth over "last writer wins" races on the shared
    last_status.json between concurrent sessions on the same account."""
    fp, fra, wp, wra = read_last_status(cfg)
    used = []
    if fp is None or wp is None:
        (lfp, lfra), (lwp, lwra) = read_log_fallback(cfg)
        if fp is None and lfp is not None:
            fp, fra = lfp, lfra
            used.append("5ч")
        if wp is None and lwp is not None:
            wp, wra = lwp, lwra
            used.append("7д")
    if fp is None:
        # No 5h reading anywhere (fixer-15, 2026-09-25, acc3/acc3: every logged record ever had
        # five_hour_pct=null, so the log fallback had nothing to fall back to). "No data" for an account that
        # nobody has run on for >5h is NOT "exhausted": the 5h window has certainly reset, so it is 0%.
        # (7d gets no such inference: it resets weekly, idle >7d is the only safe case and it is rare.)
        t = last_activity_ts(cfg)
        if t is None or time.time() - t > 5 * 3600:
            fp, fra = 0.0, None
            used.append("5ч: простой >5ч → 0%")
    SOURCE[cfg] = f"log ({', '.join(used)})" if used else ("status" if fp is not None else "none")
    fp, fra = _stabilize(cfg, "five_hour", fp, fra, lambda: fresh_pct(cfg, "five_hour_pct"))
    wp, wra = _stabilize(cfg, "seven_day", wp, wra, lambda: fresh_pct(cfg, "seven_day_pct"))
    return fp, fra, wp, wra


def account_records(cfg):
    """(ts, five_hour_pct, five_hour_resets_at, seven_day_pct) for every record on this account's config
    directory, oldest first. Keeps every record whose cost_usd moved (drops the statusLine's idle repeats,
    see agents_plot.py's active_records — same reasoning, reimplemented here to avoid importing matplotlib
    into a script that launches inside a plain shell)."""
    since = time.time() - LOOKBACK_H * 3600
    ra7 = read_last_status(cfg)[3]
    if ra7 is None:
        ra7 = read_log_fallback(cfg)[1][1]
    last_cost, out = {}, []
    try:
        with open_log_tagged() as fh:
            for hub, line in fh:
                try:
                    d = json.loads(line)
                    ts = datetime.fromisoformat(d["ts"].replace("Z", "+00:00")).timestamp()
                except Exception:
                    continue
                if ts < since or not _belongs(d, cfg, ra7, hub):
                    continue
                sid, cost = d.get("session_id"), d.get("cost_usd")
                if cost is None:
                    continue
                moved = sid not in last_cost or cost > last_cost[sid] + 1e-9
                last_cost[sid] = cost
                if moved:
                    out.append((ts, d.get("five_hour_pct"), d.get("five_hour_resets_at"), d.get("seven_day_pct")))
    except FileNotFoundError:
        pass
    out.sort(key=lambda r: r[0])
    return out


def analyze(cfg, records):
    """Full picture for one account: dict(pct5, hours_left, rate, week, week_hours_left, age_h, source).
    `pct5`/`week` — из last_status.json (log fallback, см. last_known). `age_h` (A) — часы с последней записи аккаунта с выросшим
    cost_usd (был API-ответ) по логам проекта; mtime last_status.json НЕ возраст данных: простаивающие сессии переписывают файл
    каждую минуту числами своего последнего ответа. `rate` (B) — прирост 5ч% за последние RATE_WINDOW_MIN минут (правый край — сейчас);
    нет записи свежее IDLE_MIN — 0 (на аккаунте никто не работает). All None-ish when the account has no data."""
    now = time.time()
    last_pct, five_ra, last_week, week_ra = last_known(cfg)
    if last_pct is None and five_ra and float(five_ra) <= now:
        last_pct = 0.0
    if last_pct is None:
        return {"pct5": None, "hours_left": None, "rate": 0.0, "week": None, "source": SOURCE.get(cfg, "none"),
                "week_hours_left": None, "age_h": None}
    age_h = (now - records[-1][0]) / 3600 if records else None   # None = за LOOKBACK_H записей нет
    last_pct, last_week = float(last_pct), float(last_week) if last_week is not None else None
    hours_left = (float(five_ra) - now) / 3600 if five_ra else None
    if hours_left is not None and hours_left <= 0:
        last_pct, hours_left = 0.0, None
    # weekly reset is the same kind of hard boundary as the 5h one — a last_status.json that hasn't been
    # refreshed since its own seven_day.resets_at passed is reporting a pre-reset snapshot, not live state
    week_hours_left = (float(week_ra) - now) / 3600 if week_ra else None
    if week_hours_left is not None and week_hours_left <= 0:
        last_week, week_hours_left = 0.0, None

    rate = 0.0
    if age_h is not None and age_h * 60 <= IDLE_MIN:
        rows = [(ts, float(p)) for ts, p, _, _ in records if p is not None]
        pts = []
        for ts, v in rows:                       # сброс окна внутри ряда (падение ≥ RESET_DROP) — всё до него отбросить
            if pts and v < pts[-1][1] - RESET_DROP:
                pts = []
            pts.append((ts, v))
        win = [pt for pt in pts if pt[0] >= now - RATE_WINDOW_MIN * 60]
        if len(win) >= 2 and now - win[0][0] >= 300:
            rate = (win[-1][1] - win[0][1]) / ((now - win[0][0]) / 3600)
        elif len(pts) >= 2:                      # в окне нет двух точек (сессия только началась) — среднее с начала окна 5ч
            span = (pts[-1][0] - pts[0][0]) / 3600
            rate = (pts[-1][1] - pts[0][1]) / span if span > 0.1 else 0.0
    return {"pct5": last_pct, "hours_left": hours_left, "rate": max(rate, 0.0), "week": last_week,
            "source": SOURCE.get(cfg, "status"), "week_hours_left": week_hours_left, "age_h": age_h}


def project(cfg, records):
    """Backward-compatible tuple for account_watchdog.py: (last 5h%, hours until its reset, projected % 1h ahead
    (capped at the reset), last 7d%) — None fields when the account has no data at all."""
    a = analyze(cfg, records)
    if a["pct5"] is None:
        return None, None, None, None
    hl = a["hours_left"]
    horizon = min(hl, PROJECTION_H) if hl is not None else PROJECTION_H
    return a["pct5"], hl, a["pct5"] + a["rate"] * horizon, a["week"]


def _role_rates_from_log():
    """Пересчёт C из логов расхода: по роли — медиана $/ч сессий (имя `<маш>-<проект>-<роль>-N`, окно ≥15 мин и ≥$0.2) × медиана %5ч/$
    аккаунта (приросты внутри одного 5ч-окна, ≥$1). Роли с < 2 сессиями не пересчитываются (остаётся стартовое значение)."""
    import statistics, datetime as _dt
    sess, acc_ratio = {}, {}
    try:
        with open_log() as fh:
            for ln in fh:
                try:
                    r = json.loads(ln)
                    t = _dt.datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).timestamp()
                    sess.setdefault((r.get("name") or "", r.get("session_id"), r.get("account")), []).append(
                        (t, float(r["cost_usd"]), float(r["five_hour_pct"]), r.get("five_hour_resets_at")))
                except (ValueError, KeyError, TypeError):
                    continue
    except (OSError, FileNotFoundError):
        return {}
    per_role = {}
    for (name, _sid, acc), recs in sess.items():
        if not recs:   # setdefault успел создать пустой список до падения float()
            continue
        recs.sort()
        parts = name.split("-")
        role = parts[-2] if len(parts) >= 2 and parts[-1].isdigit() else None
        dt_h, dc = (recs[-1][0] - recs[0][0]) / 3600, recs[-1][1] - recs[0][1]
        if role and dt_h >= 0.25 and dc >= 0.2:
            per_role.setdefault(role, []).append((dc / dt_h, acc))
        same = [x for x in recs if x[3] == recs[-1][3]]   # без сброса 5ч-окна
        if len(same) >= 2 and same[-1][1] - same[0][1] >= 1 and same[-1][2] > same[0][2]:
            acc_ratio.setdefault(acc, []).append((same[-1][2] - same[0][2]) / (same[-1][1] - same[0][1]))
    ratio = {a: statistics.median(v) for a, v in acc_ratio.items()}
    all_ratio = statistics.median([x for v in acc_ratio.values() for x in v]) if acc_ratio else PCT_PER_USD_DEFAULT
    return {role: statistics.median(d * ratio.get(a, all_ratio) for d, a in v) for role, v in per_role.items() if len(v) >= 2}


def role_rate(role=None):
    """C. %5ч/ч нового агента по роли (--role). Приоритет: accounts.json defaults.role_rate → пересчёт из логов расхода
    (_role_rates_from_log: медиана $/ч роли × %5ч/$ аккаунта) → стартовая таблица ROLE_RATE. Нет роли/неизвестна — default (тяжёлая)."""
    global _ROLE_RATE_LOG
    role = role or "default"
    if role in _ROLE_RATE_CFG:
        return _ROLE_RATE_CFG[role]
    if _ROLE_RATE_LOG is None:
        try:
            _ROLE_RATE_LOG = _role_rates_from_log()
        except Exception:
            _ROLE_RATE_LOG = {}
    return _ROLE_RATE_LOG.get(role) or ROLE_RATE.get(role, ROLE_RATE["default"])


def _stall_h(a, q, H):
    """D. Простой нового агента на 5ч-стене: сколько часов он простоит до сброса окна. 0 — стена не наступит раньше конца смены или сброса.
    Стена через t_ст = (100 − p5)/(r + q); горизонт = min(часов до сброса 5ч, смена)."""
    h5 = a["hours_left"] if a["hours_left"] is not None else 5.0
    t_st = max(0.0, (100.0 - a["pct5"]) / (a["rate"] + q))
    return 0.0 if t_st >= min(h5, H) else h5 - t_st


def _week_wall(a, q, H):
    """E. Недельный % после смены: 7д + k·(r + q)·min(смена, часов до сброса 7д)."""
    h7 = a.get("week_hours_left")
    return a["week"] + WEEK_PER_5H * (a["rate"] + q) * (min(H, h7) if h7 is not None else H)


def _reserve(n, key):
    """Резерв аккаунта под ручную работу пользователя (accounts.json: reserve_5h_pct / reserve_7d_pct у записи аккаунта; 2026-11-01, слово пользователя:
    на acc1 он ведёт личные диалоги вне проектов — оставлять запас). Порог 5ч-стопа и недельная стена снижаются на резерв. Нет поля — 0."""
    for acc in ALL_ACCOUNTS:
        if acc.get("id") == n:
            return float(acc.get(key, 0) or 0)
    return 0.0


def _priority(n):
    """accounts.json: priority у записи аккаунта (меньше = раньше; нет поля — 1). 2026-11-24, слово пользователя: акк1 личный — выдавать
    только когда ни один аккаунт с меньшим priority (acc2/acc3) не годен; acc2/acc3 жгутся ровно."""
    for acc in ALL_ACCOUNTS:
        if acc.get("id") == n:
            return float(acc.get("priority", 1) or 1)
    return 1.0


def _no_spawn(n):
    """accounts.json: no_spawn=true — новых агентов цепочки на аккаунт не поднимать ни при каком раскладе (priority лишь откладывал: 2026-11-25
    acc2/acc3 не прошли по темпу 5ч и acc1 выбран). Аккаунт остаётся enabled: виден в мониторинге и на графиках, идущие сессии живут."""
    return any(acc.get("id") == n and acc.get("no_spawn") for acc in ALL_ACCOUNTS)


def _week_gap_per_h(a):
    """E. g = (100 − 7д)/часов до сброса 7д — сколько % недели в час можно тратить, чтобы к сбросу дойти ровно до 100% (больше g — аккаунту
    выгоднее: недельный остаток сгорит). Нет времени сброса — как за неделю (168 ч)."""
    h7 = a.get("week_hours_left")
    return (100.0 - a["week"]) / (h7 if h7 else 168.0)


WEEK_GAP_CAP = float(_D.get("week_gap_cap", 0.6))     # E': запас недели g выше этого порога в ранжировании не поощряется (user 2026-11-01: «высаживать аккаунт у сброса» перекашивало нагрузку — acc1 брался всегда, acc2/3 простаивали). 0.6 %/ч ≈ 100%/168ч = ровный темп на неделю; все аккаунты с g ≥ cap равны, дальше решают простой → меньший 7д% → меньший 5ч%. не задан в accounts.json defaults — берётся 0.6; 0 даёт cap=0 (ранжирование только по простою → 7д% → 5ч%, без учёта запаса недели); очень большое число (1e9) возвращает старое поведение.

MAX_ACTIVE = int(_D.get("max_active_sessions", 2))     # H. не больше стольких АКТИВНЫХ сессий на аккаунт (простаивающие не считаются); слова пользователя 2026-10-12: «три на одном — плохо»


def live_sessions():
    """H. {id аккаунта: {"active": [имена], "idle": [имена]}} — живые claude в tmux-панелях ноута. Аккаунт — по CLAUDE_CONFIG_DIR процесса
    (нет переменной — default-аккаунт; config_dir и aliases из accounts.json). Активна: за IDLE_MIN мин был расход по логу; сессия без записей
    (только поднята) — активна, пока ей < 30 мин. Свежеподнятая учитывается сразу, не через 30 мин по расходу."""
    import subprocess
    by_dir = {}
    default_id = None
    for a in ALL_ACCOUNTS:
        if not a.get("enabled", True):
            continue
        for d in [a["config_dir"]] + list(a.get("aliases", [])):
            by_dir[d] = int(a["id"])
        if a.get("default"):
            default_id = int(a["id"])
    out = {n: {"active": [], "idle": []} for n in ACCOUNTS}
    try:
        panes = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{session_name} #{pane_pid}"], capture_output=True, text=True, timeout=5).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return out
    kids = {}
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                with open(f"/proc/{pid}/stat") as fh:
                    st = fh.read()
                rest = st[st.rindex(")") + 2:].split()
                kids.setdefault(int(rest[1]), []).append(int(pid))
            except (OSError, ValueError):
                pass
    def claude_procs(root):
        stack, found = [root], []
        while stack:
            p = stack.pop()
            try:
                if os.path.basename(os.readlink(f"/proc/{p}/exe")) in ("claude",) or open(f"/proc/{p}/comm").read().strip() == "claude":
                    found.append(p)
            except OSError:
                pass
            stack += kids.get(p, [])
        return found
    # последний рост cost по имени сессии
    last_change, last_cost = {}, {}
    try:
        with open_log() as fh:
            for ln in fh:
                if '"name"' not in ln:
                    continue
                try:
                    r = json.loads(ln)
                    nm, c, t = r.get("name"), float(r["cost_usd"]), datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).timestamp()
                except (ValueError, KeyError, TypeError):
                    continue
                if nm and (nm not in last_cost or c != last_cost[nm]):
                    last_cost[nm], last_change[nm] = c, t
    except (OSError, FileNotFoundError):
        pass
    now = time.time()
    for sess, pane_pid in zip(panes[0::2], panes[1::2]):
        for cp in claude_procs(int(pane_pid)):
            try:
                env = dict(x.split("=", 1) for x in open(f"/proc/{cp}/environ").read().split("\0") if "=" in x)
                age_min = (now - os.stat(f"/proc/{cp}").st_ctime) / 60
            except OSError:
                continue
            cfgdir = env.get("CLAUDE_CONFIG_DIR")
            acc = by_dir.get(os.path.basename(cfgdir.rstrip("/"))) if cfgdir else default_id
            if acc not in out:
                continue
            name = sess[4:] if sess.startswith("hop-") else sess
            lc = last_change.get(name)
            active = (now - lc) / 60 <= IDLE_MIN if lc is not None else age_min < 30
            out[acc]["active" if active else "idle"].append(name)
            break
    return out


CRITICAL_ROLES = ("research", "dispatcher")   # роль обязана быть на месте (user 2026-12-09): простой/темп не отсев — только 5ч-стоп, 7д-стена, вход/данные


def choose(infos, shift_hours=None, shift_pct=None, q=None, sessions=None, critical=False):
    """infos: {id: analyze()-dict}. Returns (winner_id or None, per-account verdict lines, mode 'ok'|'wait').
    Правила A–G (meta-1/пользователь 2026-10-12, `.llm/roles/meta/proposal_limit_forecast.md`); p5/p7 — текущие %, h5/h7 — часы до сброса,
    r — темп аккаунта (analyze: за 30 мин), q — темп нового агента по роли, H — смена, k = WEEK_PER_5H:
      D. 5ч по простою: t_ст = (100−p5)/(r+q); t_ст ≥ min(h5, H) — годен, простой 0; иначе простой = h5 − t_ст, годен при ≤ MAX_STALL_MIN.
      E. 7д по запасу в час: стена p7 + k·(r+q)·min(H, h7) < SEVEN_DAY_WALL (98), иначе аккаунт исключён; среди годных по D побеждает
         больший g = (100−p7)/h7, тай-брейк — меньший простой. Жёсткого отсева «7д ≥ 90» и «минимум 7д» больше нет.
      F. предупреждение: k·r > g — этим темпом неделя кончится раньше сброса.
      G. данные устарели (age_h > IDLE_MIN) при 7д ≥ PROBE_P7_MIN: пробный запрос (main) освежает их, иначе аккаунт не выдаётся (`a["blocked"]`).
    shift_pct (старый флаг --shift-pct N) = расход смены целиком → q = N/H."""
    H = SHIFT_HOURS if shift_hours is None else shift_hours
    if q is None:
        q = role_rate(None) if shift_pct is None else shift_pct / H
    verdict, ok, stall, stalled = {}, {}, {}, {}
    for n, a in infos.items():
        if _no_spawn(n):
            verdict[n] = "исключён: no_spawn в accounts.json — новые спавны на этот аккаунт запрещены"
            continue
        if a["pct5"] is None:
            verdict[n] = "исключён: нет данных"
            continue
        if a["week"] is None:
            verdict[n] = "исключён: нет данных по 7д"
            continue
        if a.get("blocked"):
            verdict[n] = f"исключён: {a['blocked']}"
            continue
        stop5 = FIVE_HOUR_STOP - _reserve(n, "reserve_5h_pct")
        if a["pct5"] >= stop5:
            verdict[n] = f"исключён: 5ч {a['pct5']:.0f}% ≥ {stop5:g}%" + (f" (порог {FIVE_HOUR_STOP:g} − резерв пользователя {_reserve(n, 'reserve_5h_pct'):g})" if stop5 != FIVE_HOUR_STOP else "") + f" — до сброса {(a['hours_left'] or 5):.1f}ч, упрёмся в лимит и уйдём на платные кредиты"
            continue
        wall = _week_wall(a, q, H)
        wall_lim = SEVEN_DAY_WALL - _reserve(n, "reserve_7d_pct")
        if wall >= wall_lim:
            h7 = a.get("week_hours_left")
            verdict[n] = (f"исключён: недельная стена — 7д {a['week']:.0f}% + k·(r+q)·время = {wall:.0f}% ≥ {wall_lim:g}%"
                          + (f" (сброс 7д через {h7:.1f}ч)" if h7 is not None else ""))
            continue
        st = _stall_h(a, q, H)
        stall[n] = st
        g = _week_gap_per_h(a)
        note = f"запас недели {g:.1f}%/ч, 7д после смены ~{wall:.0f}%"
        if a["rate"] > 0 and WEEK_PER_5H * a["rate"] > g and a.get("week_hours_left"):
            note += f"; ⚠ этим темпом неделя кончится через {(100 - a['week']) / (WEEK_PER_5H * a['rate']):.1f}ч, раньше сброса"
        if st * 60 <= MAX_STALL_MIN:
            ok[n] = g
            verdict[n] = (f"годен: 5ч-стена не раньше конца смены/сброса" if st == 0 else f"годен: простой {st * 60:.0f} мин ≤ {MAX_STALL_MIN:g}") + f"; {note}"
        else:
            stalled[n] = g
            verdict[n] = f"простой {st * 60:.0f} мин > {MAX_STALL_MIN:g} (5ч {a['pct5']:.0f}%, r+q={a['rate'] + q:.1f}%/ч, сброс через {(a['hours_left'] or 5):.1f}ч); {note}"
    all_stalled = critical and not ok and bool(stalled)
    if all_stalled:
        ok = stalled
        for n in ok:
            verdict[n] = "критичная роль: темп/простой не отсев; " + verdict[n]
    for n in ok:      # вход кончается ≤ даты: не отсев, а тай-брейк после числа активных сессий (см. key ниже)
        if infos[n].get("expiring"):
            verdict[n] += f"; ⚠ вход кончается ≤ {infos[n]['expiring']}"
    if ok:      # приоритет аккаунта — раньше числа активных сессий: acc1 только если нет годных с меньшим priority (даже если те заняты)
        top = min(_priority(n) for n in ok)
        for n in [n for n in ok if _priority(n) > top]:
            verdict[n] = f"отложен: приоритет {_priority(n):g} (личный, после аккаунтов с приоритетом {top:g}); " + verdict[n]
            del ok[n]
    full = False
    if ok and sessions:
        for n in ok:
            s_ = sessions.get(n, {"active": [], "idle": []})
            verdict[n] += f"; сессий активных {len(s_['active'])} ({', '.join(s_['active']) or '—'}), простаивает {len(s_['idle'])}"
        free = {n for n in ok if len(sessions.get(n, {}).get("active", [])) < MAX_ACTIVE}
        if free:
            for n in set(ok) - free:
                verdict[n] = f"отложен: уже {len(sessions[n]['active'])} активных сессий ≥ {MAX_ACTIVE}; " + verdict[n]
            ok = {n: ok[n] for n in free}
        else:   # все полны — не молчим и не отказываем: берём наименее занятый
            full = True
    if ok:
        def _bal(n):   # E': ранжирование по g с потолком, затем баланс нагрузки — меньший 7д%, меньший 5ч%
            return (1 if infos[n].get("expiring") else 0, -min(ok[n], WEEK_GAP_CAP), stall[n], infos[n]["week"], infos[n]["pct5"] or 0.0, n)
        if all_stalled:   # все с простоем — берём наименьший простой (приоритет и лимит сессий уже применены выше)
            _bal = lambda n, base=_bal: (stall[n],) + base(n)
            sessions_key = False
        else:
            sessions_key = bool(sessions)
        key = (lambda n: (len(sessions.get(n, {}).get("active", [])) if sessions else 0,) + _bal(n)) if sessions_key else _bal
        win = min(ok, key=key)
        verdict[win] = "ВЫБРАН: " + (f"все годные заняты (≥{MAX_ACTIVE} активных), это наименее занятый; " if full else "") + verdict[win]
        return win, verdict, "ok"
    return None, verdict, "wait"


def wait_until(infos, shift_hours=None, shift_pct=None, q=None, critical=False):
    """epoch ближайшего момента, когда какой-то аккаунт станет годен (простой ≤ MAX_STALL_MIN или сброс 7д снимет стену), или None."""
    H = SHIFT_HOURS if shift_hours is None else shift_hours
    if q is None:
        q = role_rate(None) if shift_pct is None else shift_pct / H
    best = None
    for n, a in infos.items():
        if _no_spawn(n) or a["pct5"] is None or a["week"] is None or a.get("blocked"):
            continue
        stop5 = FIVE_HOUR_STOP - _reserve(n, "reserve_5h_pct")   # те же пороги с резервом, что в choose()
        wall_lim = SEVEN_DAY_WALL - _reserve(n, "reserve_7d_pct")
        if a["pct5"] >= stop5:
            t = a["hours_left"] if a["hours_left"] is not None else 5.0   # ждём сброса 5ч (+ неделя ниже может быть ещё дольше)
            h7 = a.get("week_hours_left")
            if _week_wall(a, q, H) >= wall_lim:
                if h7 is None:
                    continue
                t = max(t, h7)
        elif _week_wall(a, q, H) >= wall_lim:
            h7 = a.get("week_hours_left")
            if h7 is None:
                continue
            t = h7
        else:
            t = 0.0 if critical else max(0.0, _stall_h(a, q, H) - MAX_STALL_MIN / 60)
        best = t if best is None else min(best, t)
    return None if best is None else time.time() + best * 3600


RESERVE_WINDOW_MIN = 10   # 2-3 спавна подряд: недавно выбранные аккаунты получают резерв (пользователь/meta-2, 2026-10-06; C — по роли, meta-1 2026-10-12)


def _is_spawn_call(argv):
    """Вызов, после которого, скорее всего, поднимут агента: печатает победителя (--env или без флагов). Пробы (--why, --history,
    --wait-until без --env) и явный --no-reserve резерва не создают."""
    return "--no-reserve" not in argv and "--history" not in argv and ("--env" in argv or not [a for a in argv if a.startswith("--") and a != "--role" and not a.startswith("--role=")])


def recent_reserved(now=None, window_min=None):
    """{id аккаунта: [(ts, q), …]} — спавны за последние RESERVE_WINDOW_MIN минут по pick_account_calls.jsonl (q — темп роли того вызова)."""
    now = time.time() if now is None else now
    since = now - 60 * (RESERVE_WINDOW_MIN if window_min is None else window_min)
    out = {}
    try:
        with open(CALL_LOG_PATH, encoding="utf-8") as fh:
            for line in fh.readlines()[-200:]:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                w = str(rec.get("winner") or "")
                if rec.get("ts", 0) >= since and rec.get("spawn") and w.startswith("acc") and w[3:].isdigit():
                    out.setdefault(int(w[3:]), []).append((rec["ts"], float(rec.get("q") or role_rate(None))))
    except OSError:
        pass
    return out


def apply_reserve(infos, reserved, now=None):
    """C. Копия infos с резервом недавних спавнов, пока у новой сессии нет первых записей с расходом: p5 += q·прошедшее время,
    темп аккаунта += q (она уже работает). Вместо старого «+35% на 10 мин»."""
    now = time.time() if now is None else now
    out = {}
    for n, a in infos.items():
        b = dict(a)
        for ts, q in reserved.get(n, []):
            if b.get("pct5") is not None:
                b["pct5"] += q * max(0.0, now - ts) / 3600
                b["rate"] += q
        out[n] = b
    return out


def _log_call(infos, verdict, win, mode, reserved=None, q=None, role=None):
    """Append one JSONL line per invocation — so 'why did it pick acc1 back then' can be answered
    later without re-deriving state from usage_log.jsonl (user, 2026-09-24: «переделай скрипт чтобы он
    куда-то записывал свои вызовы»). Best-effort, never blocks the actual pick on a logging failure."""
    lab = {int(a["id"]): a.get("label", f"acc{a['id']}") for a in ALL_ACCOUNTS}
    rec = {
        "ts": time.time(),
        "iso": datetime.now().astimezone().isoformat(timespec="seconds"),
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "caller_session": os.environ.get("CLAUDE_CODE_SESSION_ID"),
        "shift_hours": SHIFT_HOURS,
        "role": role,
        "q": q,
        "winner": (f"acc{win}" if win is not None else None),
        "mode": mode,
        "spawn": _is_spawn_call(sys.argv[1:]),
        "reserved": {f"acc{n}": len(v) for n, v in (reserved or {}).items()},
        "accounts": {
            lab.get(n, str(n)): {
                "pct5": infos[n]["pct5"], "week": infos[n]["week"], "rate": infos[n]["rate"],
                "hours_left": infos[n]["hours_left"], "week_hours_left": infos[n].get("week_hours_left"),
                "age_h": infos[n].get("age_h"), "source": infos[n]["source"],
                "verdict": verdict.get(n),
            }
            for n in infos
        },
    }
    try:
        os.makedirs(os.path.dirname(CALL_LOG_PATH), exist_ok=True)
        with open(CALL_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass  # best-effort; a missed log line must never break the actual pick


def probe(cfg, timeout=60):
    """G. Дешёвый пробный запрос на аккаунт (`claude -p … --model haiku`, ~$0.002, 4 с, без записи сессии): стрим отдаёт rate_limit_event
    со свежими unifiedWindows (utilization 0..1 и resetsAt обоих окон) — то, что last_status.json у простаивающего аккаунта не знает.
    Возвращает (five_pct, five_resets_at, week_pct, week_resets_at) или None, если запрос не прошёл."""
    import subprocess
    env = dict(os.environ)
    env["HOME"] = HOME
    if cfg == ".claude":
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = os.path.join(HOME, cfg)
    try:
        r = subprocess.run([os.path.join(HOME, ".local", "bin", "claude"), "-p", "ok", "--model", "haiku", "--output-format", "stream-json",
                            "--verbose", "--no-session-persistence"], capture_output=True, text=True, timeout=timeout, env=env, cwd="/tmp")
    except (subprocess.TimeoutExpired, OSError):
        return None
    for line in r.stdout.splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        w = (d.get("rate_limit_info") or {}).get("unifiedWindows") if d.get("type") == "rate_limit_event" else None
        if w and w.get("five_hour") and w.get("seven_day"):
            f, wk = w["five_hour"], w["seven_day"]
            return f["utilization"] * 100, f["resetsAt"], wk["utilization"] * 100, wk["resetsAt"]
    return None


AUTH_CACHE = "/tmp/pick_account_auth.json"
AUTH_TTL_S = 3600
AUTH_ERR = ("login", "/login", "time limit", "authentication", "oauth", "unauthorized", "401")


def auth_ok(cfg):
    return auth_check(cfg)[0]


def auth_check(cfg):
    """fixer-3 2026-11-11 (просьба meta-1): аккаунт с истёкшим входом («login reached its time limit») выдавался как годный (acc2 .claude).
    Проба `claude -p ok --model haiku` (~$0.002), результат в кэше на AUTH_TTL_S. Возвращает текст ошибки аутентификации или None (вход жив
    ИЛИ проба не удалась по другой причине — таймаут/сеть не блокируют). auth_check -> (err, expiring): expiring — дата из предупреждения
    «this sign-in can end at any time from now until YYYY-MM-DD» (вход жив, но кончится внезапно — аккаунт ранжируется последним)."""
    import subprocess
    try:
        cache = json.load(open(AUTH_CACHE))
    except (OSError, ValueError):
        cache = {}
    c = cache.get(cfg)
    if c and time.time() - c["ts"] < AUTH_TTL_S:
        return c["err"], c.get("exp")
    env = dict(os.environ)
    env["HOME"] = HOME
    if cfg == ".claude":
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = os.path.join(HOME, cfg)
    err = None
    try:
        r = subprocess.run([os.path.join(HOME, ".local", "bin", "claude"), "-p", "ok", "--model", "haiku", "--no-session-persistence"],
                           capture_output=True, text=True, timeout=45, env=env, cwd="/tmp")
    except (subprocess.TimeoutExpired, OSError):
        return None, None                            # не кэшируем: неизвестно
    out = (r.stdout + r.stderr).strip()
    if r.returncode != 0 and any(k in out.lower() for k in AUTH_ERR):
        err = out[:120].replace("\n", " ")
    m = re.search(r"can end at any time from now until (\d{4}-\d{2}-\d{2})", out)
    exp = m.group(1) if m and not err else None
    cache[cfg] = {"ts": time.time(), "err": err, "exp": exp}
    try:
        json.dump(cache, open(AUTH_CACHE, "w"))
    except OSError:
        pass
    return err, exp


def refresh_stale(infos):
    """G. Аккаунт с устаревшими данными (age_h > IDLE_MIN или записей нет) при 7д ≥ PROBE_P7_MIN: пробный запрос; удался — подставить свежие
    p5/p7/сбросы (источник «probe», возраст 0); нет — `blocked` (аккаунт не выдаётся, пока не появятся свежие данные)."""
    now = time.time()
    for n, (cfg, _) in ACCOUNTS.items():
        a = infos[n]
        if "--no-probe" in sys.argv:
            continue
        ae, exp = auth_check(cfg)
        a["expiring"] = exp
        if ae:
            a["blocked"] = f"вход истёк/ошибка аутентификации: {ae} (нужен /login)"
            continue
        stale = a.get("age_h") is None or a["age_h"] * 60 > IDLE_MIN
        # данных по 7д нет совсем (аккаунт только что залогинен, ни одной записи) — тоже проба; иначе устаревшие данные при 7д ≥ PROBE_P7_MIN
        if not ((a["week"] is None and (a["pct5"] is None or stale)) or (a["pct5"] is not None and a["week"] is not None and stale and a["week"] >= PROBE_P7_MIN)):
            continue
        res = probe(cfg)
        if res is None:
            a["blocked"] = (f"данные устарели ({'записей нет' if a.get('age_h') is None else f'{a['age_h']:.1f}ч'}), 7д ≥ {PROBE_P7_MIN:g}%, "
                            f"пробный запрос не удался — p5/p7 только нижняя граница, не выдаём")
            continue
        p5, ra5, p7, ra7 = res
        h5, h7 = (float(ra5) - now) / 3600, (float(ra7) - now) / 3600
        a.update(pct5=p5 if h5 > 0 else 0.0, hours_left=h5 if h5 > 0 else None, week=p7 if h7 > 0 else 0.0,
                 week_hours_left=h7 if h7 > 0 else None, age_h=0.0, source="probe", rate=0.0)


def _print_history(n=20):
    """--history [N]: last N logged calls, one line each (ts, caller cwd/session, winner, mode)."""
    try:
        with open(CALL_LOG_PATH, encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        print("pick_account: лог вызовов пуст (journals/_sentinel/pick_account_calls.jsonl)", file=sys.stderr)
        return
    for line in lines[-n:]:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        argv = " ".join(rec.get("argv", [])) or "(без флагов)"
        sess = (rec.get("caller_session") or "?")[:8]
        print(f"{rec.get('iso', '?')} | {argv} | sess={sess} | cwd={rec.get('cwd', '?')} "
              f"| -> {rec.get('winner')} ({rec.get('mode')})")


def _reauth(names):
    """--reauth [accN ...]: сбросить кэш auth_check (после /login пользователя — не ждать AUTH_TTL_S). Без имён — все enabled."""
    want = [x[3:] if x.startswith("acc") else x for x in names] or [str(n) for n in ACCOUNTS]
    try:
        cache = json.load(open(AUTH_CACHE))
    except (OSError, ValueError):
        cache = {}
    for n in ACCOUNTS:
        if str(n) in want:
            print(f"acc{n}: кэш auth сброшен" if cache.pop(ACCOUNTS[n][0], None) else f"acc{n}: в кэше не было")
    json.dump(cache, open(AUTH_CACHE, "w"))
    return 0


def main():
    if "--reauth" in sys.argv:
        i = sys.argv.index("--reauth")
        return _reauth([x for x in sys.argv[i + 1:] if not x.startswith("--")])
    if "--history" in sys.argv:
        i = sys.argv.index("--history")
        n = int(sys.argv[i + 1]) if i + 1 < len(sys.argv) and sys.argv[i + 1].isdigit() else 20
        _print_history(n)
        return 0

    role = _arg("--role")
    q = role_rate(role) if _arg("--shift-pct") is None else float(_arg("--shift-pct")) / SHIFT_HOURS
    recs_by = {n: account_records(cfg) for n, (cfg, _) in ACCOUNTS.items()}
    infos = {n: analyze(cfg, recs_by[n]) for n, (cfg, _) in ACCOUNTS.items()}
    _save_cache(_CACHE)  # persist the high-water marks before any exit branch below
    refresh_stale(infos)
    reserved = recent_reserved()
    eff = apply_reserve(infos, reserved) if reserved else infos
    sess = live_sessions()
    critical = role in CRITICAL_ROLES
    win, verdict, mode = choose(eff, q=q, sessions=sess, critical=critical)
    for n, v in reserved.items():
        if n in verdict:
            verdict[n] += f" [резерв: {len(v)} спавн(а) за {RESERVE_WINDOW_MIN} мин, +{sum(x for _, x in v):g}%/ч к темпу]"
    _log_call(infos, verdict, win, mode, reserved, q=q, role=role)

    if "--why" in sys.argv:
        lab = {int(a["id"]): f"{a.get('label', 'acc' + str(a['id']))} [{'default, без CLAUDE_CONFIG_DIR' if a.get('default') else os.path.join(HOME, a['config_dir'])}]" for a in ALL_ACCOUNTS}
        lines = [f"pick_account: смена {SHIFT_HOURS:g}ч, роль {role or '—'} q={q:g}%5ч/ч (стена 7д {SEVEN_DAY_WALL:g}%, простой ≤ {MAX_STALL_MIN:g} мин); "
                 f"активных аккаунтов {len(ACCOUNTS)}" + (f" (отключено: {sum(1 for a in ALL_ACCOUNTS if not a.get('enabled', True))})"
                                                        if len(ALL_ACCOUNTS) != len(ACCOUNTS) else "")]
        for n in ACCOUNTS:
            a = eff[n]
            if a["pct5"] is None:
                lines.append(f"  {lab.get(n, n)}: нет данных (ни last_status.json, ни usage_log.jsonl не знают 5ч-окна) — {verdict[n]}")
                continue
            hl = f"{a['hours_left']:.1f}ч" if a["hours_left"] is not None else "?"
            src = f" [источник: {a['source']}]" if a["source"] != "status" else ""
            wk = f"{a['week']:.0f}%" if a["week"] is not None else "?"
            if a.get("week_hours_left") is not None:
                wk += f" (сброс через {a['week_hours_left']:.1f}ч)"
            age = a.get("age_h")
            agetxt = "записей за 12ч нет" if age is None else f"{age * 60:.0f} мин"
            stale = f" [прогноз, данных нет {age:.1f}ч]" if age is not None and age * 60 > IDLE_MIN else (" [прогноз, данных нет >12ч]" if age is None else "")
            lines.append(f"  {lab.get(n, n)}: 5ч {a['pct5']:.0f}% (сброс через {hl}), темп {a['rate']:.1f}%/ч, 7д {wk}{src}, последний расход {agetxt} назад{stale} — {verdict[n]}")
        if win is None:
            t = wait_until(eff, q=q, critical=critical)
            lines.append("  -> никто не годится — вернуть пусто, ждать" + (f" до {datetime.fromtimestamp(t).strftime('%H:%M')} ({(t - time.time()) / 60:.0f} мин)" if t else ": срок неизвестен"))
        else:
            lines.append(f"  -> {lab.get(win, 'acc' + str(win))}")
        print("\n".join(lines), file=sys.stderr)

    if "--wait-until" in sys.argv and win is None:
        t = wait_until(eff, q=q, critical=critical)   # epoch ближайшего момента, когда кто-то станет годен — для WAIT_UNTIL вызывающего
        if t:
            print(int(t))
        return 1

    if win is None:
        if "--why" not in sys.argv:   # --env/без флагов не молчат: причина в stderr (stdout пуст, код 1)
            print("pick_account: никто не годится — " + "; ".join(f"acc{n}: {v}" for n, v in verdict.items()), file=sys.stderr)
        if "--env" in sys.argv and "--why" not in sys.argv:
            # шаблоны рутин: tmux new-session … $(pick_account.py --env …) claude … — пустой stdout запускал бы claude на дефолтном acc2.
            # `false` вместо префикса → выполнится `false claude …`, сессия сразу умрёт (has-session покажет, что не поднялась).
            print("false")
        return 1
    if "--env" in sys.argv and "--trust" in sys.argv:   # --trust <cwd>: доверие папке для выбранного аккаунта ДО старта claude (infra/chain/trust_dir.py)
        try:
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "chain"))
            from trust_dir import trust
            cd = [t.split("=", 1)[1] for t in ACCOUNTS[win][1].split() if t.startswith("CLAUDE_CONFIG_DIR=")]
            trust(sys.argv[sys.argv.index("--trust") + 1], cd[0] if cd else None)
        except Exception as e:
            print(f"pick_account --trust: {e!r}", file=sys.stderr)
    print(ACCOUNTS[win][1] if "--env" in sys.argv else win)
    return 0


if __name__ == "__main__":
    sys.exit(main())
