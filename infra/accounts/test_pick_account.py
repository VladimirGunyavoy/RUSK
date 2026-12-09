#!/usr/bin/env python3
"""Tests for ~/claude-work/system/infra/accounts/pick_account.py (правила A–G, meta-1/пользователь 2026-10-12) on synthetic data
(no real accounts touched, no probe requests).
Run: python3 ~/claude-work/system/infra/accounts/test_pick_account.py"""
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.argv.append("--no-probe")
import pick_account as P
P.ALL_ACCOUNTS = []      # тесты не зависят от резервов реального accounts.json

H, Q = 3.0, 8.0     # смена 3 ч, новый агент (worker) 8 %5ч/ч


def A(pct5, week, rate=0.0, hl=4.0, h7=100.0, age=0.0):
    return {"pct5": pct5, "hours_left": hl, "rate": rate, "week": week, "week_hours_left": h7, "age_h": age, "source": "status"}

def run(infos, **kw):
    return P.choose(infos, shift_hours=H, q=Q, **kw)[0]

# --- build_accounts: выключенный аккаунт не выбирается, default → env -u
conf = {"accounts": [{"id": 1, "config_dir": ".claude-a", "enabled": True},
                     {"id": 2, "config_dir": ".claude", "default": True, "enabled": False}]}
acc = P.build_accounts(conf)
assert list(acc) == [1] and acc[1][1].endswith("/.claude-a") and "CLAUDE_CONFIG_DIR" in acc[1][1], acc
assert P.build_accounts({"accounts": [{"id": 2, "config_dir": ".claude", "default": True, "enabled": True}]})[2][1] == f"env -u CLAUDE_CONFIG_DIR HOME={P.HOME}"

# --- D: 5ч по простою
# 10% при темпе 0 и q=8: стена через 90/8 = 11 ч > смены → простой 0
assert P._stall_h(A(10, 5), Q, H) == 0.0
# acc3 14:20 из proposal: p5 64, r 18, q 10, сброс через 1.3 ч: стена через 36/28 = 1.29 ч ≈ сброс → простой ~0 → годен
assert P._stall_h(A(64, 5, rate=18, hl=1.3), 10, H) < 0.05
assert run({1: A(64, 5, rate=18, hl=1.3)}) == 1
# стена через 0.5 ч, сброс через 2 ч → простой 1.5 ч > 20 мин → пусто
w, v, mode = P.choose({1: A(60, 5, rate=72, hl=2.0)}, shift_hours=H, q=Q)
assert w is None and mode == "wait" and "простой" in v[1], (w, v)
# сброс 5ч в пределах смены и стена после сброса — не считается: t_ст ≥ h5
assert P._stall_h(A(50, 5, rate=10, hl=1.0), Q, H) == 0.0
# граница 20 мин: простой ровно 20 мин годен, 25 — нет
a = A(60, 5, rate=0.0, hl=1.0)          # t_ст = 40/8 = 5 ч ≥ 1 → 0; подберём стену близко: p5=92 → t=1 ч ≥ h5=1 → 0; p5=96, t=0.5 → простой .5 ч
assert run({1: A(96, 5, hl=1.0)}) is None                    # простой 30 мин
assert run({1: A(96, 5, hl=0.8)}) is None                    # 5ч ≥ five_hour_stop (85): не берём даже при близком сбросе — иначе платные кредиты

# --- E: 7д по запасу в час и стена 98
# выше g (запас в час) побеждает: acc1 7д 10 / сброс через 96 ч → g 0.94; acc2 7д 60 / сброс через 10 ч → g 4
# E' (2026-11-01, слово пользователя): g в ранжировании ограничен WEEK_GAP_CAP (0.6 %/ч) — «выжигание» аккаунта у сброса не перекашивает нагрузку
assert P.WEEK_GAP_CAP == 0.6
assert run({1: A(10, 10, h7=96.0), 2: A(10, 60, h7=10.0)}) == 1        # оба g ≥ 0.6 → равны → меньший 7д% (10 против 60)
assert run({1: A(10, 74, h7=18.0), 2: A(0, 7, h7=132.0), 3: A(2, 5, h7=113.0)}) == 3   # кейс 2026-11-01: acc1 (g 1.4) больше не побеждает безусловно
_cap = P.WEEK_GAP_CAP; P.WEEK_GAP_CAP = 1e9                            # старое поведение (чистый max g) — для проверки остальных правил
assert run({1: A(10, 10, h7=96.0), 2: A(10, 60, h7=10.0)}) == 2
# 7д 96%, сброс через 1.7 ч, аккаунт простаивает: стена 96 + .13*8*1.7 = 97.8 < 98 → годен и выигрывает (g = 2.4%/ч)
assert run({1: A(10, 8, h7=96.0), 2: A(9, 96, h7=1.7)}) == 2
# тот же аккаунт, но с темпом 22%/ч: 96 + .13*30*1.7 = 102.6 ≥ 98 → исключён
w, v, mode = P.choose({1: A(40, 8, rate=5, h7=96.0), 2: A(9, 96, rate=22.0, h7=1.7)}, shift_hours=H, q=Q)
assert w == 1 and "недельная стена" in v[2], (w, v)
P.WEEK_GAP_CAP = _cap
# 7д 91% с далёким сбросом (30 ч): 91 + .13*8*3 = 94 < 98 — НЕ отсев (раньше жёстко 90)
assert run({1: A(10, 91, h7=30.0)}) == 1
# 7д 97% с далёким сбросом: 97 + 3.1 = 100.1 ≥ 98 → исключён
assert run({1: A(10, 97, h7=30.0)}) is None
# тай-брейк при равном g — меньший простой
assert run({1: A(10, 50, h7=50.0), 2: A(10, 50, h7=50.0, hl=4.0), 3: A(95, 50, h7=50.0, hl=0.3)}) in (1, 2)
# нет данных
assert run({1: A(None, None), 2: A(10, 30)}) == 2
w, v, mode = P.choose({1: A(None, None), 2: A(None, None)}, shift_hours=H, q=Q)
assert w is None and mode == "wait"

# --- F: предупреждение, если k·r > g (темп съест неделю раньше сброса)
w, v, mode = P.choose({1: A(10, 50, rate=20, h7=50.0)}, shift_hours=H, q=Q)    # g = 1%/ч, k·r = 2.6
assert "⚠" in v[1] and "раньше сброса" in v[1], v

# --- G: устаревшие данные при 7д ≥ 80 — blocked → не выдаётся
b = A(10, 90, h7=1.0, age=2.0); b["blocked"] = "данные устарели"
w, v, mode = P.choose({1: b}, shift_hours=H, q=Q)
assert w is None and "данные устарели" in v[1]
# refresh_stale: пробный запрос освежает данные / не удался → blocked (без сети: подмена probe)
P.ACCOUNTS.clear(); P.ACCOUNTS[1] = (".claude", "env -u CLAUDE_CONFIG_DIR")
sys.argv.remove("--no-probe")
now = time.time()
P.probe = lambda cfg, timeout=60: (12.0, now + 3600, 96.0, now + 6000)
P.auth_check = lambda cfg, *a, **k: (None, None)   # не зависеть от /login на машине теста (свежая машина: «Not logged in» -> blocked)
infos = {1: A(9, 96, h7=1.7, age=3.0)}
P.refresh_stale(infos)
assert infos[1]["source"] == "probe" and infos[1]["age_h"] == 0.0 and abs(infos[1]["pct5"] - 12) < 1e-9 and abs(infos[1]["week_hours_left"] - 6000 / 3600 + (now - time.time()) / 3600) < 0.01
P.probe = lambda cfg, timeout=60: None
infos = {1: A(9, 96, h7=1.7, age=3.0)}
P.refresh_stale(infos)
assert "пробный запрос не удался" in infos[1]["blocked"]
infos = {1: A(9, 60, h7=50.0, age=3.0)}     # 7д < 80 — не пробуем
P.refresh_stale(infos); assert "blocked" not in infos[1]
infos = {1: A(9, 96, h7=1.7, age=0.0)}      # свежие данные — не пробуем
P.refresh_stale(infos); assert "blocked" not in infos[1]
sys.argv.append("--no-probe")

# --- A/B: возраст по последней записи с выросшим cost; темп — за последние 30 мин; простой > idle_minutes → 0
_now = time.time()
_lk = P.last_known
P.last_known = lambda cfg: (50.0, _now + 3600, 20.0, _now + 100000)
def R(*pairs):      # (минут назад, 5ч%)
    return [(_now - m * 60, float(p), _now + 3600, 20.0) for m, p in pairs]
# 3 ч назад жгли быстро, с тех пор тишина → возраст ~3 ч, темп 0
an = P.analyze("x", R((200, 10), (190, 30), (180, 50)))
assert an["rate"] == 0.0 and 2.9 < an["age_h"] < 3.2, an
# работает: за последние 30 мин 40→50 = 10%/30мин = 20%/ч (а с начала окна было бы гораздо меньше)
an = P.analyze("x", R((300, 0), (120, 20), (28, 40), (14, 45), (1, 50)))
assert abs(an["rate"] - 10 / (28 / 60)) < 0.5 and an["age_h"] * 60 < 2, an
# записей за окно нет совсем → age None, темп 0
an = P.analyze("x", [])
assert an["age_h"] is None and an["rate"] == 0.0
# сброс окна внутри ряда не даёт отрицательного/огромного темпа
an = P.analyze("x", R((100, 90), (20, 5), (1, 15)))
assert 0 <= an["rate"] < 100, an
P.last_known = _lk

# --- C: резерв по роли (вместо +35% на 10 мин): p5 += q·время, темп += q
inf = {1: A(10, 10, rate=0.0)}
eff = P.apply_reserve(inf, {1: [(_now - 360, 8.0)]}, now=_now)       # спавн 6 мин назад, worker 8%/ч
assert abs(eff[1]["pct5"] - 10.8) < 1e-9 and eff[1]["rate"] == 8.0 and inf[1]["rate"] == 0.0
assert P.role_rate("searcher") == 4.0 and P.role_rate(None) == P.ROLE_RATE["default"] and P.role_rate("нет такой") == P.ROLE_RATE["default"]
# старый флаг --shift-pct N = расход смены целиком → q = N/H
assert P.choose({1: A(10, 10)}, shift_hours=3.0, shift_pct=30.0)[0] == 1

# --- wait_until: ближайший момент, когда станет годен
t = P.wait_until({1: A(96, 5, hl=1.0)}, shift_hours=H, q=Q)
assert t is not None and 0.9 < (t - time.time()) / 3600 < 1.1      # 5ч 96% ≥ five_hour_stop → ждать сброса окна (1 ч)
t = P.wait_until({1: A(10, 97, h7=2.0)}, shift_hours=H, q=Q)
assert t is not None and abs((t - time.time()) / 3600 - 2.0) < 0.01   # недельная стена снимется сбросом 7д через 2 ч
assert P.wait_until({1: A(None, None)}, shift_hours=H, q=Q) is None
# резерв пользователя: wait_until использует те же пороги, что choose() (stop5 = FIVE_HOUR_STOP − резерв)
_aa = P.ALL_ACCOUNTS
P.ALL_ACCOUNTS = [{"id": 1, "reserve_5h_pct": 40}]
try:
    _r = {1: A(50, 5, hl=1.0)}
    assert P.choose(_r, shift_hours=H, q=Q)[0] is None
    t = P.wait_until(_r, shift_hours=H, q=Q)
    assert t is not None and 0.9 < (t - time.time()) / 3600 < 1.1, "резерв: 5ч 50% ≥ 85−40 → ждать сброса, а не «годен сейчас»"
finally:
    P.ALL_ACCOUNTS = _aa

# --- project() для account_watchdog — прежний формат кортежа
P.last_known = lambda cfg: (40.0, _now + 7200, 10.0, _now + 100000)
pr = P.project("x", R((1, 40)))
assert len(pr) == 4 and pr[0] == 40.0 and abs(pr[1] - 2.0) < 0.05 and pr[3] == 10.0, pr
P.last_known = _lk

# --- записи другой машины: аккаунт опознаётся по seven_day_resets_at, а не по имени config_dir (hub `.claude` ≠ ноут `.claude`)
import tempfile
_td = tempfile.mkdtemp()
def _w(name, rows):
    path = os.path.join(_td, name)
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return path
def _iso(ago_min):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - ago_min * 60))
RA_LAPTOP, RA_HUB = 1791810000, 1792220400
def rec(ago, acc, p5, ra7, sid, cost):
    return {"ts": _iso(ago), "account": acc, "session_id": sid, "cost_usd": cost, "five_hour_pct": p5, "five_hour_resets_at": time.time() + 3600,
            "seven_day_pct": 96 if ra7 == RA_LAPTOP else 1, "seven_day_resets_at": ra7}
local = _w("usage_log.jsonl", [rec(25, ".claude", 9, RA_LAPTOP, "w5", 0.1), rec(15, ".claude", 11, RA_LAPTOP, "w5", 0.5), rec(2, ".claude", 14, RA_LAPTOP, "w5", 1.0),
                               {**rec(1, ".claude", None, None, "w6", 0.2), "seven_day_pct": None, "seven_day_resets_at": None}])
hubcopy = _w("usage_log_hub.jsonl", [rec(20, ".claude", 14, RA_HUB, "h1", 1.0), rec(10, ".claude", 7, RA_HUB, "h1", 2.0), rec(4, ".claude", 9, RA_HUB, "h1", 3.0),
                                      rec(3, ".claude-acc1", 12, RA_LAPTOP, "h2", 0.3)])   # хабовая папка другого имени, но тот же логин (resets_at ноута)
_lp, _rs = P._log_paths, P.read_last_status
P._log_paths = lambda: [local, hubcopy]
P.read_last_status = lambda cfg: (14.0, time.time() + 3600, 96.0, RA_LAPTOP)
r = P.account_records(".claude")
assert [x[1] for x in r if x[1] is not None] == [9.0, 11.0, 12.0, 14.0], r     # хабовый `.claude` (resets_at другой) не приписан; хабовый acc1 с тем же resets_at — приписан
assert len(r) == 5, r      # + запись без resets_at этой машины (w6) по имени папки
P.last_known = lambda cfg: (14.0, time.time() + 3600, 96.0, RA_LAPTOP)
an = P.analyze(".claude", r)
assert an["rate"] > 10, an     # реальный темп ~(14−9)/25мин ≈ 12–20 %/ч, а не 0 от перемешанных рядов 14,7,9
# чужая машина без resets_at — не приписывается ни по имени
hub_none = _w("usage_log_hub.jsonl", [{**rec(2, ".claude", 50, None, "x", 9.0), "seven_day_resets_at": None}])
P._log_paths = lambda: [local, hub_none]
assert len(P.account_records(".claude")) == 4
P._log_paths, P.read_last_status, P.last_known = _lp, _rs, _lk

print("ok: все тесты pick_account пройдены")
# 5ч ≥ five_hour_stop — аккаунт исключён, даже если сброс скоро (иначе новый агент уходит на платные кредиты)
_a = {"pct5": 94.0, "rate": 5.0, "hours_left": 0.1, "week": 20.0, "week_hours_left": 100.0, "blocked": None}
_w, _v, _st = P.choose({1: dict(_a)}, shift_hours=3, q=10.0)
assert _w is None and _st == "wait" and "платные кредиты" in _v[1], (_w, _v)
_t = P.wait_until({1: dict(_a)}, shift_hours=3, q=10.0)
assert _t is not None and abs(_t - time.time() - 0.1 * 3600) < 5, _t
_w, _v, _st = P.choose({1: dict(_a, pct5=40.0, hours_left=3.0)}, shift_hours=3, q=10.0)
assert _w == 1, (_w, _v)
print("ok: five_hour_stop")

# --- резерв пользователя (2026-11-01): reserve_5h_pct / reserve_7d_pct снижают порог 5ч-стопа и недельную стену аккаунта
P.ALL_ACCOUNTS = [{"id": 1, "reserve_5h_pct": 45, "reserve_7d_pct": 15}]
assert P._reserve(1, "reserve_5h_pct") == 45 and P._reserve(2, "reserve_5h_pct") == 0
assert run({1: A(30, 10), 2: A(30, 10)}) in (1, 2)              # 30% < 85−45=40 → acc1 годен
w, v, mode = P.choose({1: A(50, 10), 2: A(60, 10)}, shift_hours=H, q=Q)
assert w == 2 and "резерв пользователя" in v[1], (w, v)          # acc1 50% ≥ 40 → отсев, acc2 60% < 85
assert run({1: A(10, 90, h7=10.0)}) is None                      # 7д 90 + k·.. ≥ 98−15=83 → acc1 исключён резервом
P.ALL_ACCOUNTS = []
print("ok: резерв пользователя")

# --- _stabilize: досрочный сброс лимита при прежнем resets_at (research-39, 2026-11-12: 7д acc2 77→11, acc3 86→3)
RA = time.time() + 3 * 86400
P._CACHE.clear()
assert P._stabilize("t", "seven_day", 77, RA) == (77, RA)
assert P._stabilize("t", "seven_day", 70, RA) == (77, RA)        # гонка сессий (малое падение) — держим максимум
assert P._stabilize("t", "seven_day", 11, RA) == (77, RA)        # большое падение БЕЗ свежей записи — протухший снимок сессии
assert P._stabilize("t", "seven_day", 11, RA, lambda: 64) == (64, RA)   # свежий ответ API говорит 64 — верим ему, не снимку 11
P._CACHE.clear(); P._stabilize("t", "seven_day", 77, RA)
assert P._stabilize("t", "seven_day", 11, RA, lambda: 10) == (10, RA)   # свежий ответ API подтверждает → реальный досрочный сброс
assert P._stabilize("t", "seven_day", 43, RA, lambda: 10) == (10, RA)   # после сброса протухший снимок 43 не завышает кэш
assert P._stabilize("t", "seven_day", 12, RA) == (12, RA)        # окно началось заново: дальше растёт от 10
assert P._stabilize("t", "seven_day", 11, RA) == (12, RA)        # …и малое падение снова сглаживается
P._CACHE.clear()
print("OK: _stabilize early reset")

# --- все проекты/машины: логи соседнего проекта и usage_log_<машина>.jsonl двигают лимиты аккаунта (meta-1, 2026-11-16)
_hm, _rr = P.HOME, P.REPO_ROOT
_d = tempfile.mkdtemp()
for rel, name, rec in (("A", "usage_log.jsonl", {"session_id": "a", "cost_usd": 1.0}), ("B", "usage_log_vps1.jsonl", {"session_id": "s", "cost_usd": 5.0, "seven_day_pct": 77, "seven_day_resets_at": 999999}),
                       ("B", "usage_log_archive.jsonl", {"session_id": "old", "cost_usd": 9.0}), ("C/D", "usage_log.jsonl", {"session_id": "c", "cost_usd": 2.0})):
    _p = os.path.join(_d, "claude-work", "projects", rel, ".claude"); os.makedirs(_p, exist_ok=True)
    with open(os.path.join(_p, name), "a") as _f:
        _f.write(json.dumps({"ts": "2099-01-01T00:00:00Z", "account": ".claude", **rec}) + "\n")
P.HOME = _d; P.REPO_ROOT = os.path.join(_d, "claude-work", "projects", "A"); P.LOG_PATH = os.path.join(P.REPO_ROOT, ".claude", "usage_log.jsonl")
_own = P._log_paths()
_fl = sorted(os.path.relpath(x, _d) for x in P._foreign_logs(_own))
assert _fl == sorted(["claude-work/projects/B/.claude/usage_log_vps1.jsonl", "claude-work/projects/C/D/.claude/usage_log.jsonl"]), _fl   # архив — нет
with P.open_log_tagged() as _fh:
    _got = {json.loads(l)["session_id"]: h for h, l in _fh}
assert _got == {"a": False, "s": True, "c": False}, _got      # side-файл помечен hub (по resets_at), соседний проект той же машины — нет
_now = time.time()
with open(os.path.join(_d, "claude-work", "projects", "B", ".claude", "usage_log_vps1.jsonl"), "a") as _f:   # запись acc с vps1: 7д 80%, тот же resets_at, что у аккаунта хаба
    _f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_now - 60)), "session_id": "s2", "account": ".claude-x", "cost_usd": 3.0, "five_hour_pct": 33,
                          "five_hour_resets_at": _now + 7200, "seven_day_pct": 80, "seven_day_resets_at": 555555}) + "\n")
_rl = P.read_last_status; P.read_last_status = lambda cfg: (None, None, None, 555555)
_ar = P.account_records(".claude")
P.read_last_status = _rl
assert any(r[3] == 80 and r[1] == 33 for r in _ar), _ar      # расход с vps1 виден лимитам аккаунта хаба (по resets_at, имя папки не важно)
P.HOME, P.REPO_ROOT = _hm, _rr
print("OK: логи всех проектов/машин видны лимитам")

# --- --env при отказе: stdout `false` (иначе `tmux … $(pick_account --env) claude` стартует на дефолтном acc2), код 1 (fixer-6, 2026-11-18)
import io, contextlib
_ch, _argv, _lg = P.choose, sys.argv, P._log_call
P.choose = lambda *a, **k: (None, {n: "тест: не годится" for n in P.ACCOUNTS}, "test")
P._log_call = lambda *a, **k: None
for _flags, _want in ((["--env"], "false\n"), (["--env", "--role", "worker"], "false\n"), ([], "")):
    sys.argv = ["pick_account.py"] + _flags
    _o, _e = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(_o), contextlib.redirect_stderr(_e):
        _rc = P.main()
    assert _rc == 1 and _o.getvalue() == _want and "никто не годится" in _e.getvalue(), (_flags, _rc, _o.getvalue(), _e.getvalue())
P.choose, sys.argv, P._log_call = _ch, _argv, _lg
print("OK: --env при отказе печатает false")

# --- приоритет аккаунта (meta-4, 2026-11-24): acc1 (priority 2) только если нет годных acc2/acc3 (priority 1)
_all = P.ALL_ACCOUNTS
P.ALL_ACCOUNTS = [{"id": 1, "priority": 2}, {"id": 2, "priority": 1}, {"id": 3, "priority": 1}]
def _snap(**o):   # снимок pick_account_calls.jsonl 13:37 (worker, q=8): acc1 5ч28/7д12, acc2 20/25, acc3 50/9
    d = {1: A(28, 12, rate=8.99, hl=0.55, h7=146.4), 2: A(20, 25, rate=13.44, hl=0.38, h7=92.4), 3: A(50, 9, rate=20.8, hl=0.22, h7=73.4)}
    d.update(o); return d
_S = {1: {"active": [], "idle": ["x"] * 4}, 2: {"active": [], "idle": ["x"] * 3}, 3: {"active": ["senior-5"], "idle": ["x"]}}
w, v, _m = P.choose(_snap(), shift_hours=H, q=Q, sessions=_S)
assert w == 2, (w, v)
assert "приоритет 2" in v[1] and "отложен" in v[1], v[1]
# acc2 и acc3 оба заняты (≥ MAX_ACTIVE) — всё равно наименее занятый из них, не acc1
_F = {1: {"active": [], "idle": []}, 2: {"active": ["a", "b"], "idle": []}, 3: {"active": ["c", "d", "e"], "idle": []}}
assert P.choose(_snap(), shift_hours=H, q=Q, sessions=_F)[0] == 2
# acc2 5ч ≥ 85 (стоп) и acc3 простой > 20 мин → acc1
_i = _snap(**{"2": None}); _i.pop("2", None)
_i[2] = A(86, 25, rate=13.4, hl=0.4, h7=92.4)
_i[3] = A(80, 9, rate=30.0, hl=4.0, h7=73.4)       # стена через 20/38 ≈ 0.5 ч, сброс через 4 ч → простой ≫ 20 мин
assert P._stall_h(_i[3], Q, H) * 60 > P.MAX_STALL_MIN
assert P.choose(_i, shift_hours=H, q=Q, sessions=_S)[0] == 1
# без priority (все по умолчанию 1) — поведение прежнее: меньший 7д% (acc3 9 < acc1 12, но acc3 активен → acc1)
P.ALL_ACCOUNTS = []
assert P.choose(_snap(), shift_hours=H, q=Q, sessions=_S)[0] == 1
P.ALL_ACCOUNTS = _all
print("OK: priority")

# --- no_spawn (fixer-13, 2026-11-25): аккаунт не выдаётся, даже когда остальные не годны; wait_until его не считает
P.ALL_ACCOUNTS = [{"id": 1, "no_spawn": True}]
w, v, mode = P.choose({1: A(0, 5), 2: A(96, 5, hl=1.0)}, shift_hours=H, q=Q)
assert w is None and mode == "wait" and "no_spawn" in v[1], (w, v)
assert P.wait_until({1: A(0, 5)}, shift_hours=H, q=Q) is None
P.ALL_ACCOUNTS = _all
print("OK: no_spawn")

# --- expiring (fixer-17, 2026-12-07, meta-4): вход кончается — не отсев, а тай-брейк после числа активных сессий
def _E(a, exp):
    a = dict(a); a["expiring"] = exp; return a
_all = P.ALL_ACCOUNTS; P.ALL_ACCOUNTS = []
_S0 = {n: {"active": [], "idle": []} for n in (1, 2, 3)}
# acc1/acc2 expiring и свободны, acc3 тоже свободен, но с «простоем» → не выпадает: при равной занятости берём не-expiring acc3
_i = {1: _E(A(20, 30), "2026-12-08"), 2: _E(A(20, 30), "2026-12-09"), 3: A(40, 40)}
assert P.choose(_i, shift_hours=H, q=Q, sessions=_S0)[0] == 3
# acc3 занят больше — число активных сессий сильнее expiring: берём expiring с меньшей занятостью
_S1 = {1: {"active": [], "idle": []}, 2: {"active": ["x"], "idle": []}, 3: {"active": ["y", "z"], "idle": []}}
w, v, _m = P.choose(_i, shift_hours=H, q=Q, sessions=_S1)
assert w == 1 and "вход кончается" in v[1], (w, v)
# все expiring — выбираем как обычно, предупреждение в verdict
w, v, _m = P.choose({1: _E(A(20, 30), "2026-12-08"), 2: _E(A(10, 20), "2026-12-09")}, shift_hours=H, q=Q)
assert w in (1, 2) and "⚠ вход кончается" in v[w], (w, v)
# --reauth: сброс кэша
_c = P.AUTH_CACHE; P.AUTH_CACHE = "/tmp/_test_auth_cache.json"
_acc = P.ACCOUNTS; P.ACCOUNTS = {1: (".claude-a", ""), 2: (".claude-b", "")}
json.dump({".claude-a": {"ts": 1, "err": None, "exp": "x"}, ".claude-b": {"ts": 1, "err": None, "exp": None}}, open(P.AUTH_CACHE, "w"))
P._reauth(["acc1"])
assert list(json.load(open(P.AUTH_CACHE))) == [".claude-b"]
P._reauth([]); assert json.load(open(P.AUTH_CACHE)) == {}
os.remove(P.AUTH_CACHE); P.AUTH_CACHE = _c; P.ACCOUNTS = _acc; P.ALL_ACCOUNTS = _all
print("OK: expiring")

# --- критичная роль (research/dispatcher, user 2026-12-09): снимок 03:00 — всем отказ по простою, research аккаунт получает
_all = P.ALL_ACCOUNTS; P.ALL_ACCOUNTS = []
_i = {1: A(13, 23, rate=27.0, hl=3.99, h7=133.0), 2: A(16, 41, rate=22.6, hl=3.49, h7=79.0), 3: A(13, 45, rate=37.8, hl=4.65, h7=60.0)}
assert P.choose(_i, shift_hours=3.0, q=10.0)[0] is None
w, v, m = P.choose(_i, shift_hours=3.0, q=10.0, critical=True, sessions={n: {"active": [], "idle": []} for n in _i})
assert w == 2 and m == "ok" and "критичная роль: темп/простой не отсев" in v[2], (w, v)   # наименьший простой (55 мин)
assert P.choose({1: A(90, 5), 2: A(10, 97, h7=30.0)}, shift_hours=H, q=Q, critical=True)[0] is None   # 5ч-стоп и 7д-стена остаются
P.ALL_ACCOUNTS = _all
print("OK: critical role")

# call_fixer.py обязан звать pick_account с --role fixer (без роли q=10 «прочие» → отказ «простой >20 мин»; fixer-27, meta-4)
_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mail", "call_fixer.py"), encoding="utf-8").read()
assert '"--env", "--trust", str(REPO_ROOT), "--role", "fixer"' in _src, "call_fixer: pick_account без --role fixer"
print("ok call_fixer --role fixer")
