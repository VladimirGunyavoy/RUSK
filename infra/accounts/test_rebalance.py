#!/usr/bin/env python3
"""Тесты rebalance.py на синтетических infos (как test_pick_account.py; аккаунты и tmux не трогаем).
Run: python3 ~/claude-work/system/infra/accounts/test_rebalance.py"""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.argv.append("--no-probe")
import rebalance as R
R.P.ALL_ACCOUNTS = []


def A(pct5, week, rate=0.0, hl=4.0, h7=100.0, age=0.0):
    return {"pct5": pct5, "hours_left": hl, "rate": rate, "week": week, "week_hours_left": h7, "age_h": age, "source": "status"}

def S(**kw):
    return {n: {"active": v, "idle": []} for n, v in kw.items()}

NOW = time.time()
panes = {n: (f"/p/{n}", 120.0) for n in ("hub-x-worker-1", "hub-x-worker-2", "hub-x-meta-1", "hub-x-fixer-3", "hub-x-research-1", "myown")}
panes["hub-x-worker-9"] = ("/p/new", 5.0)
costs = {"hub-x-worker-1": 3.0, "hub-x-worker-2": 9.0, "hub-x-research-1": 6.0}
allact = ["hub-x-worker-1", "hub-x-worker-2", "hub-x-meta-1", "hub-x-fixer-3", "hub-x-research-1", "myown", "hub-x-worker-9"]
def pl(infos, sessions, sent=None, fixers=()):
    return R.plan(infos, sessions, panes, costs, sent or {}, set(fixers), now=NOW)

# need_move: пороги
assert R.need_move(A(56, 5), A(5, 5))                          # 5ч ≥50 и разница ≥30
assert not R.need_move(A(49, 5), A(5, 5))                      # p5(A) < 50
assert not R.need_move(A(60, 5), A(40, 5))                     # разница 20 < 30
assert R.need_move(A(10, 60, h7=48), A(10, 30))                # 7д: разница 30 ≥ 25, сброс > суток
assert not R.need_move(A(10, 60, h7=10), A(10, 30))            # сброс 7д скоро — не двигаем
assert not R.need_move(A(10, 50), A(10, 30))                   # разница 20 < 25
assert R.need_move(A(None, 5), A(5, 5)) is None

# перекос: тяжёлые первыми; meta, интерактивная (имя не по схеме), моложе 30 мин — пропущены; fixer без пульса — не «посреди задачи», шлём
act = {1: {"active": allact, "idle": []}, 2: {"active": [], "idle": []}, 3: {"active": [], "idle": []}}
todo, notes = pl({1: A(56, 10), 2: A(4, 10), 3: A(5, 10)}, act)
assert [t[0] for t in todo] == ["hub-x-worker-2", "hub-x-research-1", "hub-x-worker-1", "hub-x-fixer-3"], todo
assert all(t[1] == 1 and t[3] == 2 for t in todo)                   # B = лучший годный (acc2: 5ч ниже)
assert todo[0][4] == "/p/hub-x-worker-2"                            # cwd панели сессии
txt = " ".join(notes)
assert "meta" in txt and "myown" in txt and "моложе" in txt, notes
# fixer посреди задачи (пульс в crontab) — не трогаем
todo, _ = pl({1: A(56, 10), 2: A(4, 10), 3: A(5, 10)}, act, fixers=["hub-x-fixer-3"])
assert "hub-x-fixer-3" not in [t[0] for t in todo]
# антиповтор 3 ч
todo, notes = pl({1: A(56, 10), 2: A(4, 10), 3: A(5, 10)}, act, sent={"hub-x-worker-2": NOW - 3600})
assert "hub-x-worker-2" not in [t[0] for t in todo] and "hub-x-worker-1" in [t[0] for t in todo]
todo, _ = pl({1: A(56, 10), 2: A(4, 10), 3: A(5, 10)}, act, sent={"hub-x-worker-2": NOW - 4 * 3600})
assert "hub-x-worker-2" in [t[0] for t in todo]
# нет перекоса / нет годного B / нет активных — пусто
assert pl({1: A(40, 10), 2: A(4, 10)}, act)[0] == []                  # 40 < 50
assert pl({1: A(56, 10), 2: A(30, 10)}, act)[0] == []                 # разница 26 < 30
assert pl({1: A(56, 10), 2: A(80, 10)}, act)[0] == []                 # B не годен (5ч ≥ стоп)
assert pl({1: A(56, 10), 2: A(4, 10)}, {1: {"active": [], "idle": allact}, 2: {"active": [], "idle": []}})[0] == []
assert pl({1: A(56, 10)}, act)[0] == []                               # единственный аккаунт
# резерв пользователя: B с резервом 5ч, из-за которого он негоден, не принимает
R.P.ALL_ACCOUNTS = [{"id": 2, "reserve_5h_pct": 84}]
assert pl({1: A(56, 10), 2: A(4, 10)}, act)[0] == [], "B негоден по резерву"
R.P.ALL_ACCOUNTS = []
# 7д-перекос
todo, _ = pl({1: A(10, 70, h7=60), 2: A(10, 30)}, act)
assert todo and "7д" in todo[0][2], todo
# текст сигнала самодостаточен
t = R.signal_text("hub-x-worker-1", "acc1", "5ч 56% против 5% (разница 51 п.п.)", "acc2")
assert all(w in t for w in ("HANDOFF", "§Смена", "rebalance", "acc1", "acc2", "не бросай"))
print("ok: все тесты rebalance пройдены")
