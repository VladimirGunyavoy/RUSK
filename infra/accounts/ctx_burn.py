#!/usr/bin/env python3
"""ctx_burn — время жизни агента и скорость сгорания ctx (fixer-26, 2026-12-09; слово пользователя через research-65/meta-4).
Спека: myproject/knowledge/ctx_burn_spec.md + поправки меты. Встроено, не дублирует: старт сессии — infra/chain/ctx_start.py (c_start через 10 мин),
база роли — те же данные usage_log, что у session_length.py; вызывается из account_watchdog.py (cron */5), показ — feeder :8772 /burn (Grafana «Тренировки»).

Метрики сессии (по строкам usage_log, где cost_usd вырос = ход; соседние ходы с паузой ≤ 5 мин — «активное время», простой не считается):
  r30 — Δctx% / активные часы за последние 30 мин (после стартовых 20 мин); жизнь — от первой записи; c_start; прогноз «софт в HH:MM» = ctx + r30·t.
База роли×модель за 14 дн. (медиана и p90 скорости %/ч, медиана жизни, медиана/p90 c_start) — кэш ctx_burn_baseline.json, пересчёт раз в час (фоном).
Тревога «быстро выгорает» (любое из): r30 > 2× медианы роли и Δ ≥ 5 п.п. за окно; прогноз жизни < 0.5× медианы роли; c_start > p90 роли.
  python3 ctx_burn.py --refresh              # пересчитать базу
  python3 ctx_burn.py --replay <sid> <проект> [--role worker --name x]   # прогон тревоги по истории сессии"""
import datetime as dt, glob, json, os, re, statistics, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parents[0] / "chain"))
import ctx_start as CS  # noqa: E402

BASE_PATH = HERE / "ctx_burn_baseline.json"
TABLE_PATH = HERE / "ctx_burn_table.json"
ALARM_LOG = HERE / "ctx_burn_alarms.jsonl"
BASE_DAYS, BASE_TTL_S = 14, 3600
WARMUP_S, WINDOW_S, GAP_S = 20 * 60, 30 * 60, 300
R_FACTOR, MIN_DELTA_PP, LIFE_FACTOR, MIN_ACTIVE_S, MIN_N = 2.0, 5.0, 0.5, 600, 3
REPEAT_S = 30 * 60
ECONOMY = "экономь: узкие диапазоны, уменьшенные картинки, точечные правки"
ROLE_RE = re.compile(r"-(worker|research|dispatcher|fixer|meta|searcher|explainer|mechanic|senior|tracer|watcher)-")


def _ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def growth(rows):
    """rows [(ts, cost, ctx, model)] по ts -> [(ts, ctx)] только строк, где cost вырос (ход) и ctx известен; обрыв на падении ctx > 10 п.п. (компакт/новая сессия)."""
    out, prev = [], None
    for ts, cost, ctx, _m in rows:
        if prev is not None and cost > prev + 1e-9 and ctx is not None:
            if out and ctx < out[-1][1] - 10:
                break
            out.append((ts, float(ctx)))
        prev = cost if prev is None else max(prev, cost)
    return out


def active_rate(g, t_from, t_to):
    """-> (r %/ч, Δ п.п., активные с) по ходам в [t_from, t_to]; пауза между ходами > GAP_S не считается. None — мало активного времени."""
    pts = [p for p in g if t_from <= p[0] <= t_to]
    act = d = 0.0
    for (a, ca), (b, cb) in zip(pts, pts[1:]):
        if b - a <= GAP_S:
            act += b - a; d += max(cb - ca, 0.0)
    if act < MIN_ACTIVE_S:
        return None
    return d / (act / 3600), d, act


def _pctl(v, q):
    v = sorted(v); k = (len(v) - 1) * q; i = int(k)
    return v[i] if i + 1 >= len(v) else v[i] + (v[i + 1] - v[i]) * (k - i)


# ---------- база роли ----------
def _group_stats(items):
    rs = [x["r"] for x in items if x["r"] is not None]; ls = [x["life_h"] for x in items]; cs = [x["c_start"] for x in items if x["c_start"] is not None]
    if len(items) < MIN_N:
        return None
    return {"n": len(items), "r_med": statistics.median(rs) if len(rs) >= MIN_N else None, "r_p90": _pctl(rs, .9) if len(rs) >= MIN_N else None,
            "life_med_h": statistics.median(ls), "c_start_med": statistics.median(cs) if len(cs) >= MIN_N else None,
            "c_start_p90": _pctl(cs, .9) if len(cs) >= 5 else None}


def compute_baseline(days=BASE_DAYS, now=None):
    import session_length as SL
    now = now or time.time(); since = now - days * 86400
    groups = {}
    for root, files in SL.find_projects().items():
        logs = SL.read_logs(files, since); names = SL.sid_names(root)
        for sid, rows in logs.items():
            name = names.get(sid)
            if not (name and ROLE_RE.search("-" + name)):
                continue
            role = ROLE_RE.search("-" + name)[1]
            rr = sorted({(r[0], r[1], r[2] if r[2] == r[2] else None, r[4]) for r in rows})
            if len(rr) < 10 or rr[0][0] < since or now - rr[-1][0] < 1800:
                continue                                    # не целая сессия / ещё жива
            g = growth(rr); key = CS.corridor_key(role, name)
            ra = active_rate(g, rr[0][0] + WARMUP_S, rr[-1][0])
            cs = CS.c_start_from_pts([(r[0], r[2]) for r in rr], now=now + 1e9)
            model = max({r[3] for r in rr}, key=[r[3] for r in rr].count)
            it = {"r": ra[0] if ra else None, "life_h": (rr[-1][0] - rr[0][0]) / 3600, "c_start": cs}
            for k in (f"{key}|{model}", f"{key}|*"):
                groups.setdefault(k, []).append(it)
    out = {k: s for k, v in groups.items() if (s := _group_stats(v))}
    return {"t": now, "days": days, "groups": out}


def refresh_baseline(now=None):
    b = compute_baseline(now=now)
    tmp = BASE_PATH.with_suffix(".tmp"); tmp.write_text(json.dumps(b, ensure_ascii=False, indent=1)); tmp.replace(BASE_PATH)
    return b


def get_baseline(now=None, spawn=True):
    """Кэш; старше часа — фоновый пересчёт (cron-вотчдог не ждёт), пока отдаём старый."""
    now = now or time.time()
    try:
        b = json.loads(BASE_PATH.read_text())
    except Exception:
        b = {"t": 0, "groups": {}}
    lock = BASE_PATH.with_suffix(".lock")
    if spawn and now - b.get("t", 0) > BASE_TTL_S and not (lock.exists() and now - lock.stat().st_mtime < 900):
        lock.touch()
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--refresh"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return b


def base_for(b, key, model):
    g = b.get("groups", {})
    return g.get(f"{key}|{model}") or g.get(f"{key}|*")


# ---------- метрики сессии ----------
def status(rows, key, soft, base, now, model=None, c_start="auto"):
    """rows [(ts, cost, ctx, model)] сессии; -> dict метрик + alarms (список причин).
    c_start: "auto" — оценить по rows (replay/тесты на полной истории); число/None — взять извне (в бою — только кэш ctx_start.py; None = «н/д», тревоги по старту нет)."""
    rows = sorted(r for r in rows if r[0] <= now)
    if not rows:
        return None
    t0 = rows[0][0]; age = now - t0; g = growth(rows); last = next((r[2] for r in reversed(rows) if r[2] is not None), None)
    st = {"ctx": last, "age_h": age / 3600, "c_start": (CS.c_start_from_pts([(r[0], r[2]) for r in rows], now=now) if c_start == "auto" else c_start), "soft": soft, "r30": None, "d30": None,
          "base": base, "eta_soft": None, "life_pred_h": None, "alarms": [], "r_life": None}
    ra = active_rate(g, t0 + WARMUP_S, now)
    rl = active_rate(g, max(t0 + WARMUP_S, now - WINDOW_S), now)
    if ra: st["r_life"] = ra[0]
    if rl: st["r30"], st["d30"] = rl[0], rl[1]
    if last is None:
        return st
    r = st["r30"]
    if r and r > 0 and last < soft:
        st["eta_soft"] = now + (soft - last) / r * 3600
        st["life_pred_h"] = age / 3600 + (soft - last) / r
    if not base or age < WARMUP_S:
        return st
    if r and base.get("r_med") and r > R_FACTOR * base["r_med"] and (st["d30"] or 0) >= MIN_DELTA_PP:
        st["alarms"].append(f"r30 {r:.0f}%/ч > {R_FACTOR:g}× медианы роли {base['r_med']:.0f}%/ч (+{st['d30']:.0f} п.п.)")
    if st["life_pred_h"] is not None and st["life_pred_h"] < LIFE_FACTOR * base["life_med_h"]:
        st["alarms"].append(f"прогноз жизни {st['life_pred_h']:.1f} ч < {LIFE_FACTOR:g}× медианы роли {base['life_med_h']:.1f} ч")
    if st["c_start"] is not None and base.get("c_start_p90") is not None and st["c_start"] > base["c_start_p90"]:
        st["alarms"].append(f"старт {st['c_start']:.0f}% > p90 роли {base['c_start_p90']:.0f}%")
    return st


# ---------- «что съело» ----------
def find_transcript(sid):
    fs = glob.glob(os.path.expanduser(f"~/.claude*/projects/*/{sid}.jsonl"))
    return max(fs, key=os.path.getmtime) if fs else None


def _rsize(c):
    if isinstance(c, str): return len(c)
    if isinstance(c, list): return sum(len(x.get("text", "")) if isinstance(x, dict) and x.get("type") == "text" else (3000 if isinstance(x, dict) and x.get("type") == "image" else 0) for x in c)
    return len(str(c))


def top_eaters(sid, t_from, t_to, n=3, path=None):
    """Топ-n tool_result по размеру за окно: [(КБ, инструмент, подпись)]."""
    path = path or find_transcript(sid)
    if not path:
        return []
    uses, res = {}, []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"tool_use"' not in line and '"tool_result"' not in line:
                continue
            try:
                r = json.loads(line); ts = _ts(r["timestamp"]); c = r["message"]["content"]
            except Exception:
                continue
            if not isinstance(c, list):
                continue
            for x in c:
                if not isinstance(x, dict): continue
                if x.get("type") == "tool_use":
                    i = x.get("input") or {}
                    lab = i.get("command") or i.get("file_path") or i.get("pattern") or i.get("path") or i.get("url") or i.get("prompt") or ""
                    uses[x.get("id")] = (x.get("name"), " ".join(str(lab).split())[:70])
                elif x.get("type") == "tool_result" and t_from <= ts <= t_to:
                    res.append((_rsize(x.get("content")) / 1024, x.get("tool_use_id"), ts))
    top = sorted(res, reverse=True)[:n]
    return [(kb, *uses.get(tid, ("?", ""))) for kb, tid, _ in top]


def eaters_text(es):
    return "; ".join(f"{name} {lab} {kb:.0f} КБ" for kb, name, lab in es) or "нет данных транскрипта"


def line_text(agent, role, st, es):
    b = st["base"] or {}
    soft_at = "в " + time.strftime("%H:%M", time.localtime(st["eta_soft"])) if st["eta_soft"] else ("уже достигнут" if st["ctx"] is not None and st["ctx"] >= st["soft"] else "—")
    r = f"{st['r30']:.0f}" if st["r30"] is not None else "—"
    return (f"ctx-burn | {agent} | r30 {r}%/ч (роль {role}: {b.get('r_med') or 0:.0f}%/ч) | старт {('%.0f%%' % st['c_start']) if st['c_start'] is not None else 'н/д'} | софт {soft_at}"
            f" | что съело: {eaters_text(es)} | причина: {'; '.join(st['alarms'])}")


def log_alarm(agent, role, st, es, now):
    try:
        with open(ALARM_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": now, "agent": agent, "role": role, "alarms": st["alarms"], "r30": st["r30"], "ctx": st["ctx"], "c_start": st["c_start"]}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def alarm_counts(days=7, now=None):
    now = now or time.time(); c = {}
    try:
        for l in open(ALARM_LOG, encoding="utf-8"):
            r = json.loads(l)
            if now - r["t"] <= days * 86400: c[r["role"]] = c.get(r["role"], 0) + 1
    except Exception:
        pass
    return c


# ---------- история ----------
def replay(rows, key, soft, base, step_min=5):
    """Тревога по истории сессии: [(время, причины)] на каждом шаге."""
    rows = sorted(rows); out = []
    t = rows[0][0] + WARMUP_S
    while t <= rows[-1][0]:
        st = status(rows, key, soft, base, t)
        if st and st["alarms"]: out.append((t, st["alarms"], st))
        t += step_min * 60
    return out


def load_rows(proj, sid):
    rows = []
    for f in glob.glob(str(Path(proj) / ".claude" / "usage_log*.jsonl")):
        if f.endswith("archive.jsonl") and False: continue
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                if sid not in line: continue
                try:
                    r = json.loads(line)
                    if r.get("session_id") != sid or r.get("cost_usd") is None: continue
                    rows.append((_ts(r["ts"]), float(r["cost_usd"]), r.get("ctx_pct"), r.get("model") or "?"))
                except Exception: continue
    return sorted(set(rows))


def cached_c_start(proj, name):
    """c_start — ТОЛЬКО из кэша ctx_start.py (_sentinel/ctx_start_<имя>); нет кэша → None («н/д», тревоги по старту нет)."""
    try:
        return float((Path(proj) / "journals" / "_sentinel" / f"ctx_start_{name}").read_text().strip())
    except (OSError, ValueError):
        return None


def _read_sid(path, sid, cut=0.0):
    rows = []
    try:
        fh = open(path, encoding="utf-8")
    except OSError:
        return rows
    with fh:
        for line in fh:
            if sid not in line: continue
            try:
                r = json.loads(line)
                if r.get("session_id") != sid or r.get("cost_usd") is None: continue
                t = _ts(r["ts"])
            except Exception: continue
            if t >= cut: rows.append((t, float(r["cost_usd"]), r.get("ctx_pct"), r.get("model") or "?"))
    return rows


def session_rows(proj, sid):
    """rows [(ts, cost, ctx, model)] живой сессии: usage_log.jsonl проекта + (если лог ротирован и сессия началась раньше) usage_log_archive.jsonl.
    Архив (сотни МБ) читается один раз на сессию и кэшируется в _sentinel/ctx_burn_arch_<sid>.json. Жизнь/средний темп — с первой записи сессии."""
    log = Path(proj) / ".claude" / "usage_log.jsonl"
    rows = _read_sid(log, sid)
    if not rows:
        return rows
    try:
        with open(log, encoding="utf-8") as fh: log_t0 = _ts(json.loads(fh.readline())["ts"])
    except Exception:
        log_t0 = rows[0][0]
    if rows[0][0] - log_t0 < 1800:       # сессия видна с начала лога → мог быть ротирован её хвост; ищем начало в архиве
        cache = Path(proj) / "journals" / "_sentinel" / f"ctx_burn_arch_{sid}.json"
        try:
            old = [tuple(x) for x in json.loads(cache.read_text())]
        except Exception:
            old = _read_sid(Path(proj) / ".claude" / "usage_log_archive.jsonl", sid)
            try: cache.write_text(json.dumps(old))
            except OSError: pass
        rows = old + rows
    return sorted(set(rows))


def agent_info(st, role):
    """Текст для самого агента: жизнь, прогноз софта, средний темп и норма роли (слово пользователя 09.12 через meta-4)."""
    b = st.get("base") or {}
    m = int(st["age_h"] * 60 + .5); life = f"живёшь {m // 60} ч {m % 60} мин"
    if st["eta_soft"]:
        k = max(0, round((st["eta_soft"] - time.time()) / 60))
        pr = f"прогноз: софт в {time.strftime('%H:%M', time.localtime(st['eta_soft']))} (через {k} мин)"
    else:
        pr = "прогноз: софта " + ("уже достиг" if st["ctx"] is not None and st["ctx"] >= st["soft"] else "по темпу не видно")
    r = st.get("r_life"); r_txt = f"{r:.0f} %/ч" if r is not None else "ещё не измерен (< 10 мин активной работы после старта)"
    norm = f"норма роли {role} {b['r_med']:.0f} %/ч (медиана за {BASE_DAYS} дн.)" if b.get("r_med") else f"нормы роли {role} пока нет"
    return (f"{life}; {pr}; твой средний темп {r_txt} (ctx за всё время работы / время работы, простой не считаем), {norm}. "
            f"Средний темп = сколько процентов контекста ты тратишь в час работы; выше нормы в {R_FACTOR:g} раза — тратишь слишком быстро.")


def meta_report(proj, text):
    """Строка в <проект>/.llm/chain/META_INBOX.md — мета читает на старте."""
    f = Path(proj) / ".llm" / "chain" / "META_INBOX.md"
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(f"- {time.strftime('%F %H:%M')} | ctx-burn | {text}\n")
        return True
    except OSError:
        return False


def journal_line(proj, text):
    f = Path(proj) / ".llm" / "chain" / "JOURNAL.md"
    try:
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%F %H:%M')} | {text}\n")
        return True
    except OSError:
        return False


def main(argv):
    if "--refresh" in argv:
        b = refresh_baseline(); print(f"база: {len(b['groups'])} групп"); return 0
    if "--replay" in argv:
        i = argv.index("--replay"); sid, proj = argv[i + 1], argv[i + 2]
        key = argv[argv.index("--key") + 1] if "--key" in argv else "worker"; soft = float(argv[argv.index("--soft") + 1]) if "--soft" in argv else 30
        rows = load_rows(proj, sid); b = get_baseline(spawn=False); model = rows[0][3]
        base = base_for(b, key, model); print("база:", base)
        hits = replay(rows, key, soft, base)
        print(f"{len(rows)} строк, жизнь {(rows[-1][0] - rows[0][0]) / 3600:.2f} ч, тревог по шагам: {len(hits)}")
        for t, al, st in hits[:5]: print(time.strftime("%H:%M", time.localtime(t)), al)
        return 0
    print(__doc__); return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
