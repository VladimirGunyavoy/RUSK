#!/usr/bin/env python3
"""Тест idle_machines на подставном состоянии (без ssh и отправки)."""
import idle_machines as I
idle = {"util": 0, "procs": 0, "load": "0.1"}
st = {}
got = [I.step("gpu1", st, idle, t * 600) for t in range(3)]
assert got[:2] == [None, None] and "простаивает 20 мин: GPU 0%, процессов 0" in got[2], got
print(got[2])
st["sent"] = 1200
assert I.step("gpu1", st, idle, 1800) is None and I.step("gpu1", st, idle, 4800)
assert I.step("gpu1", st, {"util": 90, "procs": 0, "load": "9"}, 5400) is None and not st        # GPU занята
assert I.step("gpu1", st, {"util": 0, "procs": 3, "load": "9"}, 6000) is None and not st         # эвал на CPU
o = {}
I.step("pc2", o, {"offline": "refused"}, 0); m = I.step("pc2", o, {"offline": "refused"}, 1200)
assert "недоступна" in m; print(m)
o["sent"] = 1200
assert I.step("pc2", o, {"offline": "refused"}, 99999) is None
assert I.step("pc2", o, {"stopped": True}, 100000) is None and not o
print("ok")
