"""Тест ctx_start: софт = c_start + W (fixer-17, 07.12)."""
import os, sys, json, time, tempfile
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ctx_start as C
d = Path(tempfile.mkdtemp()); (d / ".llm" / "chain").mkdir(parents=True); (d / "journals" / "_sentinel").mkdir(parents=True)
n = time.time()
pts = [(n - 3000 + i * 60, 12 + i * 0.5) for i in range(50)]          # старт 50 мин назад, через 10 мин ctx = 17
assert C.c_start_from_pts(pts, n) == 17.0
assert C.c_start_from_pts(pts[:5], pts[4][0]) is None                    # < 10 мин — рано
assert C.start_soft(d, "worker", "p-worker-7", pts, 40, n) is None       # W не задан → фиксированный софт
(d / ".llm" / "chain" / "corridors.json").write_text(json.dumps({"worker": {"work": 12}, "worker-s": {"work": 20}}))
assert C.start_soft(d, "worker", "p-worker-7", pts, 40, n) == (29, 17.0, 12)
assert (d / "journals" / "_sentinel" / "ctx_start_p-worker-7").read_text().strip() == "17"
assert C.start_soft(d, "worker", "p-worker-7", [], 40, n)[0] == 29      # из кэша
assert C.start_soft(d, "worker", "p-worker-s1", pts, 40, n)[0] == 37    # worker-s: свой W
assert C.start_soft(d, "worker", "p-worker-s2", [(t, c + 15) for t, c in pts], 40, n)[0] == 39   # не выше харда−1
assert C.text(17, 12, 29) == "старт 17% + запас 12 = софт 29%"
print("ok ctx_start")
