"""Тесты ctx_burn: метрики, тревога (быстрый рост / старт выше p90 / норма), текст агенту."""
import time, ctx_burn as CB
now = 1_800_000_000.0
BASE = {"n": 10, "r_med": 20.0, "r_p90": 40.0, "life_med_h": 2.0, "c_start_med": 15.0, "c_start_p90": 25.0}

def rows(rate_pct_h, c0=10.0, minutes=60, step=60):
    """ходы каждую минуту: cost растёт, ctx растёт с темпом rate_pct_h; сессия началась minutes назад."""
    out, t0 = [], now - minutes * 60
    for i in range(minutes * 60 // step + 1):
        t = t0 + i * step; out.append((t, 0.1 * (i + 1), c0 + rate_pct_h * (t - t0) / 3600, "m"))
    return out

# норма: 20 %/ч при медиане 20 — тревоги нет
st = CB.status(rows(20), "fixer", 40, BASE, now)
assert st and not st["alarms"] and abs(st["r_life"] - 20) < 1, st
# быстро: 60 %/ч > 2×20 и ≥5 п.п. за окно — тревога r30 (и прогноз жизни)
st = CB.status(rows(60, c0=5), "fixer", 40, BASE, now)
assert any("r30" in a for a in st["alarms"]), st["alarms"]
# старт выше p90 роли
st = CB.status(rows(5, c0=35), "fixer", 60, BASE, now)
assert any("старт" in a for a in st["alarms"]), st["alarms"]
# без базы тревог нет; первые 20 мин тревог нет
assert not CB.status(rows(60), "fixer", 40, None, now)["alarms"]
assert not CB.status(rows(200, minutes=15), "fixer", 40, BASE, now)["alarms"]
# простой не считается: пауза 2 ч между ходами не разбавляет темп
r = rows(20, minutes=40); r += [(t + 7200, c, x + 5, m) for t, c, x, m in rows(20, minutes=40)][:0]
assert CB.active_rate(CB.growth(rows(20)), now - 3600 + 1200, now)[0] > 15
# текст агенту: жизнь, прогноз, средний темп, норма, пояснение
st = CB.status(rows(30, c0=10), "fixer", 60, BASE, now); t = CB.agent_info(st, "fixer")
for w in ("живёшь 1 ч 0 мин", "прогноз: софт в", "средний темп 30 %/ч", "норма роли fixer 20 %/ч", "сколько процентов контекста", "в 2 раза"):
    assert w in t, (w, t)
# c_start извне: None → «н/д», тревоги по старту нет, даже если по rows «старт» раздут (ложная тревога senior-11, 09.12: лог ротирован, первая строка 48%)
r2 = rows(5, c0=35)
assert any("старт" in a for a in CB.status(r2, "fixer", 60, BASE, now)["alarms"])
st = CB.status(r2, "fixer", 60, BASE, now, c_start=None); assert not any("старт" in a for a in st["alarms"]) and st["c_start"] is None
assert "старт н/д" in CB.line_text("a", "fixer", st, [])
st = CB.status(r2, "fixer", 60, BASE, now, c_start=16.0); assert st["c_start"] == 16.0 and not st["alarms"]
# session_rows: хвост сессии в usage_log + начало в archive
import tempfile, json, pathlib, datetime as dt
d = pathlib.Path(tempfile.mkdtemp()); (d / ".claude").mkdir(); (d / "journals" / "_sentinel").mkdir(parents=True)
iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat().replace("+00:00", "Z")
mk = lambda t, c, sid="S": json.dumps({"ts": iso(t), "session_id": sid, "cost_usd": c, "ctx_pct": 20, "model": "m"}) + "\n"
t0 = time.time() - 7200
(d / ".claude" / "usage_log_archive.jsonl").write_text("".join(mk(t0 + i * 60, i) for i in range(30)))
(d / ".claude" / "usage_log.jsonl").write_text("".join(mk(t0 + 3600 + i * 60, 30 + i) for i in range(10)) + mk(t0 + 3700, 1, "OTHER"))
rr = CB.session_rows(d, "S"); assert len(rr) == 40 and abs(rr[0][0] - t0) < 1, len(rr)   # жизнь с первой записи архива
assert (d / "journals" / "_sentinel" / "ctx_burn_arch_S.json").exists()
(d / "journals" / "_sentinel" / "ctx_start_x").write_text("16\n"); assert CB.cached_c_start(d, "x") == 16.0 and CB.cached_c_start(d, "nope") is None
print("ok test_ctx_burn")
