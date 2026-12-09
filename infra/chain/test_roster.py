"""Тесты реестра ролей. Запуск: python3 test_roster.py"""
import os, sys, tempfile, pathlib, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import roster as R

NOW = 1_800_000_000.0
M = "hub-p"
def mk():
    d = pathlib.Path(tempfile.mkdtemp()); (d / "journals" / "_sentinel").mkdir(parents=True); (d / ".llm" / "chain").mkdir(parents=True); return d
def ev(d, name, st, ago_min=0, nxt=None, by="t"):
    R.record(d, name, st, next=nxt, t=NOW - ago_min * 60, by=by)
def snap(d, tmux, stopped=False, ages=None):
    return {r["slot"]: r for r in R.snapshot(d, tmux=tmux, usage={}, t_age=lambda sid: (ages or {}).get(sid), now=NOW, stopped=stopped, jlast={})}

def t_names():
    assert R.parse_name("hub-p-worker-b61")["slot"] == ("worker", "B")
    assert R.parse_name("hub-p-worker-s6")["slot"] == ("worker", "s")
    assert R.parse_name("hub-p-worker-132")["slot"] == ("worker", "A")
    assert R.parse_name("hub-p-research-66")["slot"] == ("research", "")

def t_snapshot_now():          # состояние «сейчас»: dispatcher спит, research работает, worker b/c/s, fixer-27 сдал
    d = mk()
    ev(d, f"{M}-dispatcher-33", "idle", 60); ev(d, f"{M}-research-66", "working", 5)
    for n in ("b61", "c56", "s6"): ev(d, f"{M}-worker-{n}", "working", 30)
    ev(d, f"{M}-fixer-27", "handed_off", 10, nxt=f"{M}-fixer-28"); ev(d, f"{M}-fixer-28", "started", 8)
    tm = {f"{M}-{x}": "" for x in ("dispatcher-33", "research-66", "worker-b61", "worker-c56", "worker-s6", "fixer-28")}
    s = snap(d, tm)
    assert not any(r["need"] for r in s.values())
    assert s["dispatcher"]["write_to"] == f"hop-{M}-dispatcher-33" and s["fixer"]["agent"] == f"{M}-fixer-28"
    assert s["worker/B"]["write_to"].endswith("worker-b61") and s["worker/s"]["agent"].endswith("worker-s6")

def t_dead_resurrect():        # dead -> можно воскресить, нужен новый
    d = mk(); ev(d, f"{M}-worker-b9", "working", 30)
    (d / "journals/_sentinel" / f"sid_worker-{M}-worker-b9.txt").write_text("sid9")
    s = snap(d, {}, ages={"sid9": 2})["worker/B"]
    assert s["need"] and s["resurrect"].startswith("да") and s["write_to"].startswith("нет")
    assert snap(d, {}, ages={"sid9": 30})["worker/B"]["resurrect"].startswith("нет (транскрипт")
    assert snap(d, {})["worker/B"]["resurrect"].startswith("нет (")

def t_handed_off_next():       # handed_off с next -> нет; не поднялся за 15 мин -> да
    d = mk(); ev(d, f"{M}-worker-b9", "handed_off", 3, nxt=f"{M}-worker-b10")
    r = snap(d, {})["worker/B"]; assert not r["need"] and r["resurrect"].startswith("нет (handed")
    d = mk(); ev(d, f"{M}-worker-b9", "handed_off", 20, nxt=f"{M}-worker-b10")
    assert snap(d, {})["worker/B"]["need"]
    d = mk(); ev(d, f"{M}-worker-b9", "handed_off", 20, nxt=f"{M}-worker-b10"); ev(d, f"{M}-worker-b10", "started", 1)
    assert not snap(d, {f"{M}-worker-b10": ""})["worker/B"]["need"]

def t_closed_line():           # закрытая линия -> не нужен; открыта снова новым started
    d = mk(); ev(d, f"{M}-worker-b9", "closed", 5)
    assert not snap(d, {})["worker/B"]["need"]
    ev(d, f"{M}-worker-b10", "started", 1)
    assert snap(d, {})["worker/B"]["need"]           # started, но tmux нет -> dead -> нужен

def t_research_always():
    d = mk(); ev(d, f"{M}-research-5", "handed_off", 100, nxt="нет")
    assert snap(d, {})["research"]["need"]
    assert not snap(d, {}, stopped=True)["research"]["need"]

def t_stale_slot():
    d = mk(); ev(d, f"{M}-worker-c3", "handed_off", 60 * 48, nxt="нет"); assert not snap(d, {})["worker/C"]["need"]
    d = mk(); ev(d, f"{M}-worker-c3", "handed_off", 60 * 48); assert not snap(d, {})["worker/C"]["need"]

def t_mark_files():
    d = mk(); n = f"{M}-worker-b1"; sd = d / "journals/_sentinel"
    R.record(d, n, "handed_off", next="x", files=True); assert (sd / f"finished_{n}").exists()
    R.record(d, n, "started", files=True); assert not (sd / f"finished_{n}").exists()
    R.record(d, n, "dialog", files=True); assert (sd / f"keep_{n}").exists()
    R.record(d, n, "waiting_bg", note="жду L2", files=True); assert (sd / f"waiting_bg_{n}").read_text().strip() == "жду L2"
    R.record(d, n, "working", files=True); assert not (sd / f"waiting_bg_{n}").exists() and (sd / f"keep_{n}").exists()

def t_tick_dead_idle():
    d = mk(); n = f"hub-p-worker-b1"; ev(d, n, "working", 10)
    assert R.tick(tmux={}, projects=[d], now=NOW, dry=True, local_machine="hub") == [(str(d), n, "dead")]
    assert R.tick(tmux={}, projects=[d], now=NOW, dry=True, local_machine="gpu1") == []      # чужая машина
    ev(d, "hub-p-worker-b2", "handed_off", 10)
    assert len(R.tick(tmux={}, projects=[d], now=NOW, dry=True, local_machine="hub")) == 1    # handed_off не dead

def t_need_events():
    st = {}; rows = [{"slot": "worker/B", "need": True}]
    assert R.need_events("p", rows, st, now=NOW) == []
    assert len(R.need_events("p", rows, st, now=NOW + 11 * 60)) == 1
    assert R.need_events("p", rows, st, now=NOW + 12 * 60) == []                              # повтор не чаще 30 мин
    R.need_events("p", [{"slot": "worker/B", "need": False}], st, now=NOW + 13 * 60); assert not st["roster_need"]

if __name__ == "__main__":
    for k, f in sorted(globals().items()):
        if k.startswith("t_"):
            f(); print("ok", k)
