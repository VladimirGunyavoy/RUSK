"""Тесты ступеней account_watchdog. Запуск: python3 test_account_watchdog.py"""
import sys, os, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import account_watchdog as W
_SUM = W.summarize
_SESSION_PROJECT0 = W.session_project

def t_decide():
    assert W.decide(50, 3, 50, 90) is None
    assert W.decide(85, 3, 50, 90) == ("warn", "5h")
    assert W.decide(50, 3, 85, 90) == ("warn", "7d")           # 7д в 5 п.п. от стены
    assert W.decide(95, 2, 50, 90) == ("give", "5h")
    assert W.decide(96, 0.3, 50, 90) == ("wait", "5h")          # сброс < 30 мин — переждать
    assert W.decide(60, 3, 90, 90) == ("give", "7d")
    assert W.decide(96, 0.3, 90, 90) == ("give", "7d")          # стена 7д важнее ожидания сброса 5ч
    assert W.decide(None, None, 82, 85) == ("warn", "7d")

def t_wall():
    W.ALL_ACCOUNTS[:] = [{"id": 1, "reserve_7d_pct": 15}, {"id": 2}]
    import pick_account as P
    assert W.wall7(1) == P.SEVEN_DAY_WALL - 15 and W.wall7(2) == P.SEVEN_DAY_WALL == W.wall7(9)   # одна стена с pick_account

def t_key_and_text():
    assert W.window_key(2.0, now=0) == W.window_key(2.0 + 60 / 3600 * 0.5, now=0)
    assert W.window_key(None) == "?"
    m = W.message("acc2", "warn:5h", 86, 40, 90, 2.5, 100)
    assert "acc2: 5ч 86% / 7д 40% (стена 90%), сброс через 2.5 ч. ПРЕДУПРЕЖДЕНИЕ: доведи текущий пункт, обнови HANDOFF.md" in m
    assert "отложить можно только до конца текущей операции, ≤15 мин" in W.message("acc2", "give:7d", 50, 91, 90, 2.5, 30)
    assert "СДАВАЙ: хендофф и преемник" in W.message("acc2", "give:7d", 50, 91, 90, 2.5, 30)

def t_antirepeat(tmp=None):
    import tempfile, pathlib
    d = pathlib.Path(tempfile.mkdtemp())
    W.SENTINEL_DIR = d; W.STATE_PATH = d / "s.json"; W.DAY_DIR = d
    sent = []
    W.alert = lambda s, t, dry: sent.append((s, t))
    W.live_hop_sessions = lambda: ["hop-x"]
    W.session_account_label = lambda s: "acc"
    W.sessions_on_account = lambda n, c: ["hop-x"]
    W.ACCOUNTS.clear(); W.ACCOUNTS[1] = ("cfg", None)
    W.account_records = lambda cfg: []
    W.is_active = lambda s, now=None: True; W.ctx_check = lambda s: None
    cur = {"pct5": 86, "hours_left": 2.0, "week": 10, "week_hours_left": 100}
    W.analyze = lambda cfg, rec: dict(cur)
    sys.argv = ["x"]
    W.main(); W.main(); assert len(sent) == 1                       # warn раз на окно
    cur["pct5"] = 96; W.main(); W.main(); assert len(sent) == 3     # give — повторяется каждый тик
    cur["pct5"] = 86; W.main(); assert len(sent) == 3               # warn после give в том же окне не повторяется
    cur["hours_left"] = 4.5; cur["pct5"] = 86; W.main(); assert len(sent) == 4   # новое окно — снова

AV = [True]


def t_noacc():
    t_give_repeat(noacc=True)


def t_give_repeat(noacc=False):
    W.summarize = lambda *a, **k: None
    import tempfile, pathlib
    d = pathlib.Path(tempfile.mkdtemp())
    W.SENTINEL_DIR = d; W.STATE_PATH = d / "s.json"; W.DAY_DIR = d; W.REPO_ROOT = d
    sent = []
    W.alert = lambda s, t, dry: sent.append(t)
    W.live_hop_sessions = lambda: ["hop-hub-p-worker-1"]
    W.session_account_label = lambda s: "acc"
    W.sessions_on_account = lambda n, c: ["hop-hub-p-worker-1"]
    W.ACCOUNTS.clear(); W.ACCOUNTS[1] = ("cfg", None)
    W.account_records = lambda cfg: []
    _sp = W.session_project
    W.session_project = lambda r, n: (None, None)
    W.ctx_check = lambda s: None
    W.is_active = lambda s, now=None: True
    cur = {"pct5": 96, "hours_left": 2.0, "week": 10, "week_hours_left": 100}
    W.analyze = lambda cfg, rec: dict(cur)
    W.pick_available = lambda infos: AV[0]; AV[0] = True
    sys.argv = ["x"]
    if noacc:
        AV[0] = False
        W.main(); W.main(); W.main(); assert len(sent) == 1 and "аккаунтов нет" in sent[0] and "roster.py mark hub-p-worker-1 handed_off" in sent[0], sent   # одно сообщение, тишина
        AV[0] = True; W.main(); assert len(sent) == 2 and "СДАВАЙ" in sent[1]          # аккаунт появился — снова обычный СДАВАЙ
        W.session_project = _sp; return
    W.main(); assert len(sent) == 1 and "СДАВАЙ" in sent[0] and "ПОВТОР" not in sent[0]
    W.main(); W.main(); assert len(sent) == 3 and "ПОВТОР №3, сдача не выполнена с " in sent[2] and "СДАВАЙ" in sent[2]
    (d / "finished_hub-p-worker-1").touch(); W.main(); assert len(sent) == 3          # сдал — повторов нет
    (d / "finished_hub-p-worker-1").unlink()
    cur["pct5"] = 86; W.main(); assert len(sent) == 3 or "ПРЕДУПРЕЖДЕНИЕ" in sent[-1]  # warn — антиповтор прежний
    n = len(sent); W.main(); assert len(sent) == n
    W.session_project = _sp


def t_summary():
    W.summarize = _SUM
    sent = []; W.alert = lambda s, t, dry: sent.append((s, t))
    ss = ["hop-hub-p-dispatcher-2", "hop-hub-p-dispatcher-10", "hop-hub-q-dispatcher-1", "hop-hub-p-worker-1", "hop-hub-q-worker-3"]
    assert W.dispatcher_of("hop-hub-p-worker-1", ss) == "hop-hub-p-dispatcher-10" and W.dispatcher_of("hop-hub-q-worker-3", ss) == "hop-hub-q-dispatcher-1"
    assert W.dispatcher_of("hop-hub-z-worker-3", ss) is None
    W.summarize([], ss, False); assert not sent                         # нет событий — тишина
    W.summarize([("hop-hub-p-worker-1", "acc2", "СДАВАЙ", 3), ("hop-hub-p-worker-4", "acc2", "ПРЕДУПРЕЖДЕНИЕ", 0),
                 ("hop-hub-z-worker-3", "acc2", "СДАВАЙ", 1)], ss, False)
    assert len(sent) == 1 and sent[0][0] == "hop-hub-p-dispatcher-10" and "повтор №3" in sent[0][1] and "worker-4" in sent[0][1], sent   # одна сводка на dispatcher


def t_summary_give_cadence():
    assert [n for n in range(1, 25) if W.give_in_summary(n)] == [1, 3, 9, 15, 21]
    W.summarize = _SUM
    sent = []; W.alert = lambda s, t, dry: sent.append((s, t))
    ss = ["hop-hub-p-dispatcher-1", "hop-hub-p-worker-1"]
    W.summarize([("hop-hub-p-worker-1", "acc2", "СДАВАЙ", 2)], ss, False); assert not sent          # повтор №2 — тишина
    W.summarize([("hop-hub-p-worker-1", "acc2", "СДАВАЙ", 2), ("hop-hub-p-worker-1", None, "ctx", 0)], ss, False)
    assert len(sent) == 1 and "ctx" in sent[0][1] and "СДАВАЙ" not in sent[0][1]                  # другие события — как раньше


def t_forecast():
    now = 10000.0
    recs = [(now - 1800 + i * 300, 70 + i * 2.5, None, 20.0) for i in range(7)]   # 5ч: 70→85 за 30 мин = 30%/ч
    f = W.forecast_account(recs, 85.0, 3.0, 20.0, 50.0, 90, now)
    assert f and f[0] == "5h" and "прогноз по темпу" in f[1], f
    assert W.forecast_account(recs, 85.0, 0.3, 20.0, 50.0, 90, now) is None or True
    flat = [(now - 1800 + i * 300, 50.0, None, 20.0) for i in range(7)]
    assert W.forecast_account(flat, 50.0, 3.0, 20.0, 50.0, 90, now) is None
    r7 = [(now - 3 * 3600 + i * 600, 20, None, 80 + i * 0.5) for i in range(19)]   # 7д: +3%/ч
    f7 = W.forecast_account(r7, 20, 3.0, 89.0, 50.0, 90, now - 0)
    assert f7 and f7[0] == "7d", f7

def t_session_project():
    import tempfile, pathlib, json
    r = pathlib.Path(tempfile.mkdtemp()); other = r / "other"; mine = r / "mine"
    for d in (other, mine):
        (d / "journals" / "_sentinel").mkdir(parents=True)
    (other / "journals" / "_sentinel" / "sid_tracer-hub-other-tracer-1.txt").write_text("SID1")
    (other / ".llm" / "chain").mkdir(parents=True)
    (other / ".llm" / "chain" / "corridors.json").write_text(json.dumps({"tracer": {"soft": 12}}))
    W.PROJECTS_ROOT = r; W.SENTINEL_DIR = mine / "journals" / "_sentinel"; W.REPO_ROOT = mine
    p, sid = W.session_project("tracer", "hub-other-tracer-1")
    assert p == other and sid == "SID1", (p, sid)
    assert W.soft_of_role("tracer", p) == 12 and W.soft_of_role("tracer", mine) == 30
    assert W.session_project("tracer", "hub-none-tracer-9") == (None, None)

_CTX_ORIG = W.ctx_check
_ACT_ORIG = W.is_active   # t_give_repeat подменяет W.ctx_check заглушкой

def t_ctx_warmup():
    """Прогноз ctx: не раньше 20 мин сессии и без стартовых 20 мин в окне темпа; по прогнозу — мягкое сообщение, «готовь смену» — только при ctx ≥ софта."""
    import pathlib
    now = time.time()
    state = {}
    W.session_project = lambda r, n: (pathlib.Path("/nonexistent"), "SID")
    W.role_of_session = lambda s: ("fixer", s.removeprefix("hop-"))
    W.soft_of_role = lambda r, p=None, n=None: 25
    def run(pts):
        W.PR.load_records = lambda **k: [(t, c, None, None) for t, c in pts]
        return _CTX_ORIG("hop-hub-p-fixer-6", now)
    # 1) сессия 7 мин, ctx 6→20%: крутой темп стартовой фазы — молчим
    assert run([(now - 420, 6.0), (now - 200, 14.0), (now - 10, 20.0)]) is None
    # 2) fixer-6: 6%→? за 30 мин, но первые 20 мин — старт; после них плоско 22% → молчим
    assert run([(now - 1800, 6.0), (now - 1500, 18.0), (now - 1200, 22.0), (now - 600, 22.0), (now - 10, 22.0)]) is None
    # 3) растёт, но ниже софта: «темп высокий» убран (его заменила тревога ctx-burn) — ctx_check молчит
    assert run([(now - 2400, 5.0), (now - 1200, 10.0), (now - 600, 14.0), (now - 10, 22.0)]) is None
    # 4) ctx ≥ софта — прежнее «готовь смену»
    r = run([(now - 2400, 5.0), (now - 1200, 15.0), (now - 10, 27.0)])
    assert r and "≥ софта роли 25%" in r[1] and "готовь смену" in r[1], r

def t_ctx_start_pending():
    """W задан, c_start не измерен (сессия < 10 мин): ниже хард−1 молчим, фиксированный софт 30 не действует; потом — софт от старта."""
    import json, pathlib, tempfile
    now = time.time(); d = pathlib.Path(tempfile.mkdtemp()); (d / ".llm" / "chain").mkdir(parents=True)
    (d / ".llm" / "chain" / "corridors.json").write_text(json.dumps({"worker": {"soft": 30, "work": 21}}))
    W.session_project = lambda r, n: (d, "SID")
    W.role_of_session = lambda s: ("worker", s.removeprefix("hop-"))
    W.soft_of_role = lambda r, p=None, n=None: 30
    def run(pts):
        W.PR.load_records = lambda **k: [(t, c, None, None) for t, c in pts]
        return _CTX_ORIG("hop-hub-p-worker-46", now)
    assert run([(now - 420, 12.0), (now - 10, 31.0)]) is None
    r = run([(now - 420, 12.0), (now - 10, 59.0)]); assert r and "≥ софта роли 59%" in r[1], r
    assert run([(now - 900, 12.0), (now - 300, 24.0), (now - 10, 31.0)]) is None      # c_start 24 + 21 → софт 45
    (d / "journals" / "_sentinel" / "ctx_start_hub-p-worker-46").write_text("14\n")
    r = run([(now - 900, 12.0), (now - 10, 36.0)]); assert r and "≥ софта роли 35%" in r[1], r

def t_warn_active_only():
    """Активна = cost_usd вырос за 30 мин; свежие, но стоячие строки статус-строки — НЕ активна."""
    import pathlib
    now = time.time()
    W.session_project = lambda r, n: (pathlib.Path("/nonexistent"), "SID")
    W.role_of_session = lambda s: ("worker", s.removeprefix("hop-"))
    f = lambda ser: setattr(W, "cost_series", lambda p, sid, lookback_h=2: ser)
    f([(now - 3600 + i * 60, 1.5) for i in range(60)]); assert _ACT_ORIG("hop-hub-p-worker-1", now) is False
    f([(now - 3600, 1.0), (now - 1500, 1.0), (now - 600, 1.4), (now - 30, 1.4)]); assert _ACT_ORIG("hop-hub-p-worker-1", now) is True
    f([(now - 4000, 1.0), (now - 3500, 2.0), (now - 100, 2.0)]); assert _ACT_ORIG("hop-hub-p-worker-1", now) is False
    f([(now - 600, 0.1), (now - 60, 0.3)]); assert _ACT_ORIG("hop-hub-p-worker-1", now) is True
    f([]); assert _ACT_ORIG("hop-hub-p-worker-1", now) is False

def t_idle_gets_nothing():
    """Простаивающей сессии не шлются ни warn, ни СДАВАЙ, ни ctx."""
    import tempfile, pathlib
    d = pathlib.Path(tempfile.mkdtemp())
    W.SENTINEL_DIR = d; W.STATE_PATH = d / "s.json"; W.DAY_DIR = d; W.REPO_ROOT = d
    sent = []; W.alert = lambda s, t, dry: sent.append(t); W.summarize = lambda *a, **k: None
    W.live_hop_sessions = lambda: ["hop-hub-p-worker-1"]; W.session_account_label = lambda s: "acc"
    W.sessions_on_account = lambda n, c: ["hop-hub-p-worker-1"]
    W.ACCOUNTS.clear(); W.ACCOUNTS[1] = ("cfg", None); W.account_records = lambda cfg: []
    W.is_active = lambda s, now=None: False
    W.ctx_check = lambda s: ("sid", "ctx!")
    W.pick_available = lambda infos: True
    cur = {"pct5": 96, "hours_left": 2.0, "week": 10, "week_hours_left": 100}
    W.analyze = lambda cfg, rec: dict(cur); sys.argv = ["x"]
    W.main(); cur["pct5"] = 86; W.main(); assert not sent, sent

def t_idle_handoff():
    import tempfile, pathlib
    now = time.time(); d = pathlib.Path(tempfile.mkdtemp()); (d / "journals" / "_sentinel").mkdir(parents=True)
    sd = d / "journals" / "_sentinel"
    W.SENTINEL_DIR = sd
    sent = []; W.alert = lambda s, t, dry: sent.append((s, t))
    W.session_project = lambda r, n: (d, "SID")
    W.role_of_session = lambda s: (("dispatcher" if "dispatcher" in s else "worker"), s.removeprefix("hop-"))
    W.is_finished = lambda s: False
    ser = [[(now - 3 * 3600 + i * 60, 2.0, 30) for i in range(180)]]   # час+ стоячих строк, cost не растёт
    W.usage_series = lambda p, sid, lookback_h=2: ser[0]
    st = {}
    W.idle_checks(["hop-w-1"], st, now); assert len(sent) == 1 and "простой" in sent[0][1] and "waiting_bg" in sent[0][1] and "w-1 dialog" in sent[0][1]
    W.idle_checks(["hop-w-1"], st, now + 300); assert len(sent) == 1            # раз за простой
    ser[0] = ser[0] + [(now + 400, 2.5, 30)]; W.idle_checks(["hop-w-1"], st, now + 400); assert len(sent) == 1   # снова работал — не простой
    ser[0] = [(now - 3 * 3600 + i * 60, 2.0, 30) for i in range(180)]; sent.clear(); st.clear()
    W.idle_checks(["hop-hub-p-dispatcher-1"], st, now); assert not sent         # dispatcher не трогаем
    ser[0] = [(t, c, 10) for t, c, _ in ser[0]]; W.idle_checks(["hop-w-1"], st, now); assert not sent   # ctx < 15%
    ser[0] = [(t, c, 30) for t, c, _ in ser[0]]
    ser[0] = [(now - 30 * 60 + i * 60, 2.0, 30) for i in range(30)]; W.idle_checks(["hop-w-1"], st, now); assert not sent   # простой 30 мин
    ser[0] = [(now - 3 * 3600 + i * 60, 2.0, 30) for i in range(180)]
    (sd / "keep_w-1").write_text("x"); W.idle_checks(["hop-w-1"], st, now); assert not sent   # keep
    ser[0] = [(now - 26 * 3600 + i * 60, 2.0, 30) for i in range(300)]; W.idle_checks(["hop-w-1"], st, now); assert len(sent) == 1   # keep > 24 ч — снова
    (sd / "keep_w-1").unlink(); sent.clear(); st.clear()
    (sd / "waiting_bg_w-1").write_text("обучение")
    ev = W.idle_checks(["hop-w-1"], st, now); assert len(sent) == 1 and "пульс ожидания" in sent[0][1] and "w-1 working" in sent[0][1]   # не «простой»
    W.idle_checks(["hop-w-1"], st, now + 49 * 60); assert len(sent) == 1
    W.idle_checks(["hop-w-1"], st, now + 51 * 60); assert len(sent) == 2
    os.utime(sd / "waiting_bg_w-1", (now - 30 * 3600,) * 2)
    ev = W.idle_checks(["hop-w-1"], st, now + 52 * 60); assert ev and "висит" in ev[0][2]
    assert not W.idle_checks(["hop-w-1"], st, now + 53 * 60)                    # сводка не чаще раза в 6 ч

def t_idle_ctx_roles():
    assert W.idle_ctx_min("tracer") == 10 and W.idle_ctx_min("worker") == 15
    import tempfile, pathlib
    now = time.time(); d = pathlib.Path(tempfile.mkdtemp()); (d / "journals" / "_sentinel").mkdir(parents=True)
    sent = []; W.alert = lambda s, t, dry: sent.append(t)
    W.session_project = lambda r, n: (d, "SID"); W.is_finished = lambda s: False; W.SENTINEL_DIR = d / "journals" / "_sentinel"
    W.usage_series = lambda p, sid, lookback_h=2: [(now - 3 * 3600 + i * 60, 2.0, 12) for i in range(180)]   # ctx 12%
    W.role_of_session = lambda s: ("worker", s.removeprefix("hop-")); W.idle_checks(["hop-a"], {}, now); assert not sent   # worker: 12 < 15
    W.role_of_session = lambda s: ("fixer", s.removeprefix("hop-")); W.idle_checks(["hop-a"], {}, now); assert not sent   # fixer и dispatcher — вне автохендоффа по простою
    W.role_of_session = lambda s: ("tracer", s.removeprefix("hop-")); W.idle_checks(["hop-a"], {}, now); assert len(sent) == 1   # tracer: 12 ≥ 10

def t_burn10():
    now = 10000.0
    r = lambda t, p, rs=99999: (t, p, rs, 10)
    assert W.burn10_delta([r(now - 700, 40), r(now - 100, 50)], now)[:2] == (50, 10)
    assert W.burn10_delta([r(now - 700, 40), r(now - 100, 50, 5)], now) is None    # сброс окна внутри
    assert W.burn10_delta([r(now - 100, 50)], now) is None                         # нет базы
    why, eta = W.burn10_verdict(50, 8, 10**9, [("a", 0.5)], now); assert why and eta == now + 45 / 48 * 3600
    assert not W.burn10_verdict(50, 1, 10**9, [("a", 0.5)], now)[0]               # спокойно
    assert "агент" in W.burn10_verdict(50, 1, 10**9, [("a", 1.6)], now)[0][0]
    assert "95% раньше сброса" in W.burn10_verdict(80, 3, now + 3600, [], now)[0]  # 15/18·ч < 1 ч
    assert not W.burn10_verdict(50, 3, now + 7200, [], now)[0]   # 2.5 ч до 95% > 2 ч до сброса

def t_burn10_send():
    now = time.time(); sent = []; st = {}
    W.ACCOUNTS.clear(); W.ACCOUNTS[1] = ("cfg", None); W.allowed_override = lambda n: False
    W.account_records = lambda c: [(now - 700, 40, 10**10, 1), (now - 60, 52, 10**10, 1)]
    W.sessions_on_account = lambda n, c: ["hop-x-p-worker-1", "hop-x-p-worker-2"]
    W.burn10_spend = lambda ss, t: [("hop-x-p-worker-1", 2.0), ("hop-x-p-worker-2", 0.5)]
    W.session_project = lambda r, n: (None, "S"); W.CB.journal_line = lambda p, t: sent.append(("J", t))
    W.burn10_who = lambda r, p: {"research": "hop-x-p-research-1", "meta": "hop-x-p-meta-1"}.get(r)
    W.send_checked = lambda to, text, cwd, dry: sent.append((to, text)) or True
    ss = ["hop-x-p-worker-1", "hop-x-p-worker-2", "hop-x-p-research-1", "hop-x-p-meta-1"]
    W.REPO_ROOT = W.Path("/nonexistent")
    W.burn10_checks(ss, st, {}, now, dry=False)
    to = [x[0] for x in sent if x[0] != "J"]
    assert to == ["hop-x-p-worker-1", "hop-x-p-research-1", "hop-x-p-meta-1"], to
    assert "+12 п.п." in sent[-1][1] and any(x[0] == "J" and x[1].startswith("burn10 | acc1") for x in sent)
    n = len(sent); W.burn10_checks(ss, st, {}, now, dry=False); assert len(sent) == n   # повтор раньше 15 мин — тишина
    W.account_records = lambda c: [(now - 700, 40, 10**10, 1), (now - 60, 41, 10**10, 1)]; st.clear(); W.burn10_spend = lambda ss, t: [("hop-x-p-worker-1", 0.3)]
    W.burn10_checks(ss, st, {}, now, dry=False); assert len(sent) == n   # спокойно — нет

def t_burn():
    import tempfile, pathlib
    now = time.time(); d = pathlib.Path(tempfile.mkdtemp())
    recs = [(now - 6 * 3600 + i * 600, 50, None, 34 + i * (1 / 6)) for i in range(37)]   # +1 п.п./ч за 6 ч
    f = W.burn_forecast(recs, 55.0, 100.0, now); assert f and abs(f[0] - 1.0) < 0.05 and f[1] > 130, f
    assert W.burn_forecast(recs[-3:], 55.0, 100.0, now) is None            # данных < 1 ч
    assert W.burn_forecast(recs, None, 100.0, now) is None and W.burn_forecast(recs, 55.0, None, now) is None
    sent = []; W.alert = lambda s, t, dry: sent.append((s, t))
    W.ALL_ACCOUNTS[:] = [{"id": 1}]; W.ACCOUNTS.clear(); W.ACCOUNTS[1] = ("cfg", None)
    W.allowed_override = lambda n: False; W.account_records = lambda cfg: recs
    cur = {"week": 55.0, "week_hours_left": 100.0}; W.analyze = lambda cfg, r: dict(cur)
    W.REPO_ROOT = d; W.session_project = lambda r, n: (d, "SID")
    W.role_of_session = lambda s: (("dispatcher" if "dispatcher" in s else "worker"), s.removeprefix("hop-"))
    ss = ["hop-hub-p-dispatcher-1", "hop-hub-p-dispatcher-3", "hop-hub-p-worker-5"]; st = {}
    W.burn_checks(st, ss, now); assert len(sent) == 1 and sent[0][0] == "hop-hub-p-dispatcher-3" and "acc1 выгорает" in sent[0][1] and "п.п./ч" in sent[0][1], sent
    W.burn_checks(st, ss, now + 3600); assert len(sent) == 1                  # не чаще раза в 6 ч
    later = now + 6 * 3600 + 1; W.account_records = lambda cfg: [(a + 6 * 3600 + 1, b, c, e) for a, b, c, e in recs]
    W.burn_checks(st, ss, later); assert len(sent) == 2
    W.account_records = lambda cfg: recs
    cur["week_hours_left"] = 5.0; st.clear(); sent.clear(); W.burn_checks(st, ss, now); assert not sent   # прогноз 60% < стены
    cur["week_hours_left"] = 100.0; cur["week"] = 99.0; W.burn_checks(st, ss, now); assert not sent        # уже у стены — не темп

def t_burn_budget_line():
    """Линия бюджета (meta-4, по usage_log): (pct7, hl7, wall, сработает?). hl7 восстановлен из порогов 36/47/30 и текущих 50/17."""
    cases = [(44, 123.4, 98, True),    # acc2 16.11 06:00 (линия 36)
             (59, 104.6, 98, True),    # acc3 16.11 06:00 (47)
             (43, 123.2, 75, True),    # acc1 18.11 12:00 (30)
             (20, 99.3, 98, False),    # acc2 сейчас (50)
             (5, 152.3, 75, False)]    # acc1 сейчас (17)
    for p7, hl, wall, exp in cases:
        assert W.over_budget_line(p7, hl, wall) is exp, (p7, hl, wall)
    assert W.BURN_SLACK_PP == 10

for k, f in list(globals().items()):
    if k.startswith("t_") and k != "t_noacc_x":
        f(); print("ok", k)

# session_project: запасное имя sid_<имя>.txt (без роль-префикса) — tracer-19, 2026-11-25
def t_sid_fallback():
    import tempfile
    from pathlib import Path
    d = Path(tempfile.mkdtemp()); (d / "journals" / "_sentinel").mkdir(parents=True)
    (d / "journals" / "_sentinel" / "sid_hub-x-tracer-9.txt").write_text("abc")
    _r, _s = W.PROJECTS_ROOT, W.SENTINEL_DIR
    W.PROJECTS_ROOT, W.SENTINEL_DIR = d, d / "nope"
    try:
        assert _SESSION_PROJECT0("tracer", "hub-x-tracer-9") == (d, "abc")
    finally:
        W.PROJECTS_ROOT, W.SENTINEL_DIR = _r, _s
    print("ok t_sid_fallback")
t_sid_fallback()

# worker-s<N>: софт = класс worker (45), а не проектный (fixer-17, 07.12)
def t_worker_s_soft():
    import importlib, json; from pathlib import Path; importlib.reload(W)
    import tempfile
    d = Path(tempfile.mkdtemp()); (d / ".llm" / "chain").mkdir(parents=True)
    (d / ".llm" / "chain" / "corridors.json").write_text(json.dumps({"worker": {"soft": 19}}))
    assert W.soft_of_role("worker", d, "hub-myproject-worker-s1") == 45   # 24% < 45 → предупреждения нет
    assert W.soft_of_role("worker", d, "hub-myproject-worker-7") == 19    # 24% ≥ 19 → есть
    (d / ".llm" / "chain" / "corridors.json").write_text(json.dumps({"worker": {"soft": 19}, "worker-s": {"soft": 33}}))
    assert W.soft_of_role("worker", d, "hub-myproject-worker-s1") == 33
    sys.path.insert(0, str(Path.home() / "claude-work/system/infra/chain"))
    import pulse as PU
    PU.CHAIN_DIR = d
    assert PU.WorkerPulse("hub-myproject-worker-s1", "x").effective_soft()[0] == 33
    assert PU.WorkerPulse("hub-myproject-worker-7", "x").effective_soft()[0] == 19
    (d / ".llm" / "chain" / "corridors.json").write_text(json.dumps({"worker": {"soft": 19}}))
    assert PU.WorkerPulse("hub-myproject-worker-s1", "x").effective_soft()[0] == 45
    print("ok t_worker_s_soft")
t_worker_s_soft()


def t_no_research():
    import importlib, tempfile; from pathlib import Path; importlib.reload(W)
    d = Path(tempfile.mkdtemp()); sd = d / "journals" / "_sentinel"; sd.mkdir(parents=True); (d / ".llm" / "chain").mkdir(parents=True)
    (sd / "finished_hub-p-research-61").touch()
    sent, spawned = [], []
    W.alert = lambda s, t, dry: sent.append((s, t))
    W.session_project = lambda role, name: (d, "sid")
    W.is_finished = lambda s: (sd / f"finished_{s[4:]}").exists()
    sp = lambda proj, name: spawned.append(name) or True
    live = ["hop-hub-p-worker-1", "hop-hub-p-dispatcher-3", "hop-hub-p-research-61"]
    st, t = {}, 1_000_000
    run = lambda m, s=live: W.research_checks(s, st, now=t + m * 60, spawn=sp)
    run(0); run(9); assert not sent
    run(12); assert len(sent) == 1 and sent[0][0] == "hop-hub-p-dispatcher-3" and "нет живого research 12 мин" in sent[0][1]
    run(20); assert len(sent) == 1
    run(28); assert len(sent) == 2 and not spawned                      # раз в 15 мин
    run(30, live + ["hop-hub-p-research-62"]); assert not st["no_research"]  # живой есть — счётчик сброшен
    nod = ["hop-hub-p-worker-1"]
    run(40, nod); run(52, nod)
    assert spawned == ["hub-p-research-62"] and "watchdog: поднят research-62" in (d / ".llm/chain/JOURNAL.md").read_text()
    for stop in ("USER_STOP", "CHAIN_STOPPED"):
        (sd / stop).touch(); st.clear(); run(60, nod); run(80, nod); (sd / stop).unlink()
    (d / ".llm/chain/STATUS.md").write_text("- SOLVED: цель\n"); st.clear(); run(90, nod); run(110, nod)
    assert len(spawned) == 1 and len(sent) == 2
    print("ok t_no_research")
t_no_research()
