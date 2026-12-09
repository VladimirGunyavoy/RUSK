#!/usr/bin/env python3
"""Тесты to_tracer.py: python3 ~/claude-work/system/infra/chain/test_to_tracer.py"""
import json, os, sys, tempfile
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import to_tracer as T

proj = Path(tempfile.mkdtemp()) / "demo"
(proj / "journals" / "_sentinel").mkdir(parents=True); (proj / ".claude").mkdir()
sent = proj / "journals" / "_sentinel"

def setup(ctx, finished=False, sidname="sid_tracer-hub-demo-tracer-3.txt"):
    for f in sent.iterdir():
        f.unlink()
    (sent / sidname).write_text("sid3")
    if finished:
        (sent / "finished_hub-demo-tracer-3").touch()
    (proj / ".claude" / "usage_log.jsonl").write_text(json.dumps({"session_id": "sid3", "ctx_pct": ctx}) + "\n")

calls = []
T.deliver = lambda n, t, s: (calls.append(("send", n, t)) or (0, "ok"))
T.spawn = lambda p, n, t: (calls.append(("spawn", n, t)) or (True, f"hub-demo-tracer-{n}"))
T.live_tracers = lambda p: [(3, "hub-demo-tracer-3")]

setup(9); calls.clear()
code, name, _ = T.route(proj, "разбери s227", "hub-demo-research-1")
assert code == 0 and name == "hub-demo-tracer-3" and [c[0] for c in calls] == ["send"] and "разбери s227" in calls[0][2], (code, name, calls)
setup(42, sidname="sid_hub-demo-tracer-3.txt"); calls.clear()      # запасное имя sid-файла + ctx ≥ 15
code, name, _ = T.route(proj, "разбери s228", "hub-demo-research-1")
assert name == "hub-demo-tracer-4" and [c[0] for c in calls] == ["send", "spawn"] and "сдай смену" in calls[0][2] and "ctx 42%" in calls[0][2] and calls[1][1] == 4, calls
setup(5, finished=True); calls.clear()                              # finished_ → считается неживым
code, name, _ = T.route(proj, "x", "c")
assert [c[0] for c in calls] == ["spawn"] and name == "hub-demo-tracer-4", calls
T.live_tracers = lambda p: []; calls.clear()                        # нет живого
code, name, _ = T.route(proj, "y", "c")
assert [c[0] for c in calls] == ["spawn"], calls
(sent / "AUTONOMOUS").write_text("режим\n"); calls.clear()
T.route(proj, "z", "c"); assert "АВТОНОМНЫЙ РЕЖИМ" in calls[0][2], calls
# send_verified: отказ без прослойки
import send_verified as sv
assert sv.tracer_refusal("hop-hub-demo-tracer-3", "hub-demo-worker-1")
assert sv.tracer_refusal("hub-demo-tracer-3", "user") is None and sv.tracer_refusal("hub-demo-tracer-3", "hub-demo-meta-1") is None
assert sv.tracer_refusal("hub-demo-worker-1", "hub-demo-worker-2") is None
os.environ["TO_TRACER_PROXY"] = "1"; assert sv.tracer_refusal("hub-demo-tracer-3", "x") is None
print("ok to_tracer")
