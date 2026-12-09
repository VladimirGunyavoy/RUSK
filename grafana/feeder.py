#!/usr/bin/env python3
"""Данные для Grafana из тех же расчётов, что рисует agents_plot.py: прогоняем его draw_agents/draw_accounts на настоящих
matplotlib-осях (Agg) и вынимаем то, что они нарисовали: линии, столбики производной, сглаженную производную, подписи легенды.
Так логика (фильтр по cost, сбросы 5ч, имена агентов, EMA) не дублируется.
GET /agents?kind=solid|bar|ema  и  /accounts?kind=solid|dash|dot|bar|ema  ->  [{t, series, v}]  (t — мс, series — подпись легенды).
Окна: агенты agent_hours=3, лимиты hours=6 (как в watcher)."""
import importlib, json, math, os, re, sys, threading, time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
PROJECT = (os.environ.get("CHAIN_PROJECT") or next((os.path.expanduser(p["path"]) for p in json.load(open(os.path.expanduser("~/claude-work/config.json"))).get("projects", [])), os.path.expanduser("~/claude-work/projects/myproject")))
os.environ["CHAIN_PROJECT"] = PROJECT
sys.path.insert(0, os.path.expanduser("~/claude-work/system/infra/plots"))
import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
sys.path.insert(0, os.path.expanduser("~/claude-work/system/infra/accounts"))
import agents_plot as ap
import pick_account as pa
LOCK = threading.Lock()
CACHE = {"t": 0, "data": None}

def ms(x):
    if isinstance(x, (int, float)):
        x = mdates.num2date(x).replace(tzinfo=None)     # matplotlib читает наивное локальное время как UTC — снимаем tz обратно
    return int(x.astimezone().timestamp() * 1000)       # наивное локальное -> реальная эпоха

def clean(s):
    return re.sub(r"\s+", " ", s).strip()

def collect(hours=6.0, agent_hours=3.0):
    got = ap.load_all(hours, agent_hours)   # те же данные, что у PNG: другие проекты + side-файлы ноутбука
    records, agent_records, names, live, now = got if got else ([], [], {}, [], datetime.now())
    agent_records = [d for d in agent_records if not d.get("synthetic")]
    out = {"agents": [], "accounts": [], "agents_table": [], "accounts_table": [], "colors": {}}
    for key, draw, recs in (("agents", lambda ax: ap.draw_agents(ax, agent_records, names, set(live)), None),
                            ("accounts", lambda ax: ap.draw_accounts(ax, records), None)):
        fig, ax = plt.subplots()
        try:
            draw(ax)
            label_of = {}                       # цвет -> подпись линии
            rows = []
            for a in fig.axes:
                for ln in a.get_lines():
                    xs, ys = ln.get_xdata(orig=True), ln.get_ydata(orig=True)
                    lab = ln.get_label()
                    if len(xs) < 2 or ln.get_linestyle() == "None":
                        continue
                    if a is ax and lab and not lab.startswith("_"):
                        col = matplotlib.colors.to_hex(ln.get_color())
                        label_of.setdefault(col, clean(lab).rstrip(" ·"))
                        ls, lw = ln.get_linestyle(), ln.get_linewidth()
                        kind = "dot" if ls == ":" else "dash" if ls == "--" else "solid"
                        rows.append((kind, col, list(zip(xs, ys)), clean(lab).rstrip(" ·")))
                    elif a is not ax and ln.get_linestyle() == "--" and ln.get_linewidth() < 2:
                        rows.append(("ema", matplotlib.colors.to_hex(ln.get_color()), list(zip(xs, ys)), None))
                for p in a.patches:
                    if a is not ax and hasattr(p, "get_height") and p.get_width() > 0:
                        rows.append(("barp", matplotlib.colors.to_hex(p.get_facecolor()[:3]), [(p.get_x() + p.get_width() / 2, p.get_height())], None))
            for kind, col, pts, own in rows:
                if own and kind in ("solid", "dash", "dot"):
                    parts = re.split(r"\s*·\s*", own)
                    out["colors"][parts[0]] = col
                    if key == "agents":
                        parts += [""] * (7 - len(parts))
                        out["agents_table"].append(dict(zip(("Агент", "Модель", "Акк", "Сейчас", "Темп", "Стоимость", "Тишина"), parts[:7])))
                    else:
                        parts += [""] * (6 - len(parts))
                        out["accounts_table"].append(dict(zip(("Аккаунт", "Окно", "Сейчас", "Темп", "Сброс", "Прогноз"), parts[:6])))
            bars = {}
            for kind, col, pts, _l in rows:
                if kind == "barp":
                    bars.setdefault(col, []).extend(pts)
            for kind, col, pts, own in rows:
                if kind == "barp":
                    continue
                lab = own or label_of.get(col, col)
                name = lab if kind in ("solid", "dash", "dot") else ("≈ " + re.split(r"\s*·\s*", lab)[0])
                if kind == "ema":
                    name = "≈ " + re.split(r"\s*·\s*", label_of.get(col, col))[0]
                for x, y in pts:
                    out[key].append({"kind": kind, "series": name, "t": ms(x), "v": float(y)})
            for col, pts in bars.items():
                name = "Δ " + re.split(r"\s*·\s*", label_of.get(col, col))[0]
                for x, y in sorted(pts):
                    out[key].append({"kind": "bar", "series": name, "t": ms(x), "v": float(y)})
        finally:
            plt.close(fig)
    add_idle_accounts(out, hours)
    out["week_rate"] = []
    for title, col, wpts in list(ap.WEEK_BARS):
        xs, ws, hs, em, _n = ap.week_bars_ema(wpts)
        for x, h in zip(xs, hs):
            out["week_rate"].append({"kind": "wbar", "series": "Δ " + title + " 7д", "t": ms(x), "v": float(h)})
        for x, e in zip(xs, em):
            out["week_rate"].append({"kind": "wema", "series": "≈ " + title + " 7д", "t": ms(x), "v": float(e)})
    now_ms = int(time.time() * 1000)            # линии лимитов 5ч/7д продлеваем до «сейчас» прямой (значение не менялось)
    last = {}
    for r in out["accounts"]:
        if r["kind"] in ("solid", "dash", "dot") and r["t"] >= last.get((r["kind"], r["series"]), r)["t"]:
            last[(r["kind"], r["series"])] = r
    for (kind, name), r in last.items():
        if now_ms - r["t"] > 30000:
            out["accounts"].append({"kind": kind, "series": name, "t": now_ms, "v": r["v"]})
    # недельные линии: пропуск в данных (цепочка стояла, нет записей) — разрыв, а не прямая через дни (Grafana рвёт линию на null дольше spanNulls=24ч)
    byk = {}
    for r in out["accounts"]:
        if r["kind"] in ("dash", "dot"):
            byk.setdefault((r["kind"], r["series"]), []).append(r)
    for (kind, name), rs in byk.items():
        rs.sort(key=lambda r: r["t"])
        for a_, b_ in zip(rs, rs[1:]):
            if b_["t"] - a_["t"] > 3 * 3600 * 1000:
                out["accounts"].append({"kind": kind, "series": name, "t": a_["t"] + 1, "v": None})
    out["accounts_table"] = merge_accounts(out["accounts_table"])
    return out

def merge_accounts(rows):
    """По две строки на аккаунт (окно 5ч и 7д), колонки одни и те же: Аккаунт | Окно | Сейчас | Сброс через | Темп | Прогноз 100%."""
    res = []
    for win in ("5ч", "7д"):
        for cfg, label in ap.ACCOUNTS.items():
            r = {"Аккаунт": label, "Окно": win, "Сейчас": "нет данных", "Сброс через": "", "Темп": "", "Прогноз 100%": ""}
            for x in rows:
                if x["Аккаунт"] == label and x["Окно"] == win and x["Сейчас"] != "нет данных":
                    r.update({"Сейчас": x["Сейчас"].replace("сейчас ", ""), "Сброс через": x["Сброс"].replace("сброс ", ""),
                              "Темп": x["Темп"].replace("~", ""), "Прогноз 100%": x["Прогноз"].replace("100%~", "")})
            res.append(r)
    return res

import glob
def _all_logs():
    """usage_log.jsonl ВСЕХ проектов хаба (не только главного) + старые логи — лимиты аккаунтов общие (fixer-12, 2026-11-25)."""
    ps = [p for p in glob.glob(os.path.expanduser("~/claude-work/projects/**/.claude/usage_log.jsonl"), recursive=True)]
    return ps + [os.path.expanduser(x) for x in ("~/colab/.claude/usage_log.jsonl", "~/proj/.claude/usage_log.jsonl", "~/.claude/usage_log.jsonl")]

def last_known(cfg):
    """Последние известные (pct, resets_at) по окнам из логов ВСЕХ цепочек (не только этого проекта): аккаунт, которым здесь не пользовались,
    мог работать в другой цепочке (colab/day)."""
    best = {"five": (0, None, None), "week": (0, None, None)}
    for p in _all_logs():
        try:
            fh = open(os.path.expanduser(p), encoding="utf-8")
        except OSError:
            continue
        with fh:
            for line in fh:
                if cfg not in line:
                    continue
                try:
                    d = json.loads(line)
                    ts = datetime.fromisoformat(d["ts"].replace("Z", "+00:00")).timestamp()
                except (ValueError, KeyError):
                    continue
                if d.get("account") != cfg:
                    continue
                for k, pc, rc in (("five", "five_hour_pct", "five_hour_resets_at"), ("week", "seven_day_pct", "seven_day_resets_at")):
                    if d.get(pc) is not None and d.get(rc) and ts >= best[k][0]:
                        best[k] = (ts, d[pc], d[rc])
    return best["five"][1:], best["week"][1:]

def add_idle_accounts(out, hours):
    """Аккаунты без записей в окне лога (не использовались) тоже показываем: текущие 5ч/7д из last_status.json / всего лога."""
    have = {r["Аккаунт"] for r in out["accounts_table"]}
    now = time.time()
    for i, (cfg, label) in enumerate(ap.ACCOUNTS.items()):
        if label in have:
            continue
        p5, r5, p7, r7 = pa.read_last_status(cfg)
        if p5 is None and p7 is None:
            (p5, r5), (p7, r7) = last_known(cfg)
        col = ap.COLORS[i % len(ap.COLORS)]
        out["colors"][label] = col
        if p5 is None and p7 is None:
            out["accounts_table"].append({"Аккаунт": label, "Окно": "7д", "Сейчас": "нет данных", "Темп": "не использовался", "Сброс": "", "Прогноз": ""})
            continue
        t0, t1 = int((now - hours * 3600) * 1000), int(now * 1000)
        for win, pct, ra, kind, fmt in (("5ч", p5, r5, "solid", lambda s: f"сброс {s // 3600}ч{s % 3600 // 60:02d}м"),
                                        ("7д", p7, r7, "dash", lambda s: f"сброс {s // 86400}д{s % 86400 // 3600}ч")):
            if pct is None:
                continue
            secs = int(ra) - int(now) if ra else 0
            stale = bool(ra) and secs <= 0
            v = 0.0 if stale else float(pct)
            name = f"{label} · {win} · сейчас {v:.0f}%"
            for t in (t0, t1):
                out["accounts"].append({"kind": kind, "series": name, "t": t, "v": v})
            out["accounts_table"].append({"Аккаунт": label, "Окно": win, "Сейчас": f"сейчас {v:.0f}%", "Темп": "не использовался",
                                          "Сброс": "окно сброшено" if stale else (fmt(secs) if ra else ""), "Прогноз": ""})

REFRESHING = set()
COST = {}           # ключ окна -> длительность последнего пересчёта, с
STALE_MAX = 60      # с: кэш старше — пересчитать до ответа

def _refresh(key):
    try:
        with LOCK:      # matplotlib не потокобезопасен — расчёты по одному
            importlib.reload(ap)
            t0 = time.time()
            d = collect() if key is None else collect(key, key)
            COST[key] = time.time() - t0
        if len(CACHE.setdefault("by", {})) > 12:
            CACHE["by"].clear()
        CACHE["by"][key] = (time.time(), d)
    finally:
        REFRESHING.discard(key)

def data(hours=None):
    """hours=None — окна по умолчанию (агенты 3 ч, лимиты 6 ч); иначе одно окно на всё (из диапазона времени Grafana).
    Холодный расчёт ~35 с (логи по 13–16 МБ, load 6+), а Grafana/mkdash ждут 30 с и сервер был однопоточный -> нижние панели пустели,
    цвета терялись (fixer-2, 2026-11-02). Теперь stale-while-revalidate: устаревший кэш отдаём сразу, пересчёт — в фоне; блокируемся только на самом первом."""
    key = hours
    c = CACHE.setdefault("by", {}).get(key)
    if c is None:
        if key not in REFRESHING:
            REFRESHING.add(key)
        _refresh(key)
        return CACHE["by"][key][1]
    age = time.time() - c[0]
    if age > STALE_MAX and key not in REFRESHING and COST.get(key, 99) < 15:     # дашборд давно не открывали: старьё не отдаём, если пересчёт быстрый (fixer-13)
        REFRESHING.add(key)
        _refresh(key)
        return CACHE["by"][key][1]
    if age > 15 and key not in REFRESHING:
        REFRESHING.add(key)
        threading.Thread(target=_refresh, args=(key,), daemon=True).start()
    return c[1]

def window_hours(q):
    """?hours=N | ?from=<мс> (Grafana ${__from}) -> часы окна, округлено вверх до 0.5 ч, 1..720; нет/мусор -> None."""
    try:
        if "days" in q:
            h = float(q["days"][0]) * 24
        elif "hours" in q:
            h = float(q["hours"][0])
        elif "from" in q:
            h = (time.time() * 1000 - float(q["from"][0])) / 3.6e6
        else:
            return None
    except ValueError:
        return None
    return min(720.0, max(1.0, math.ceil(h * 2) / 2))

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path); q = parse_qs(u.query); kind = q.get("kind", [None])[0]
        try:
            rows = data(window_hours(q)).get(u.path.strip("/"), [])
            ks = kind.split(",") if kind else None
            body = json.dumps(rows if isinstance(rows, dict) else [r for r in rows if ks is None or "kind" not in r or r["kind"] in ks]).encode()
            code = 200
        except Exception as e:
            body, code = json.dumps({"error": repr(e)}).encode(), 500
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass

if __name__ == "__main__":
    if "--test" in sys.argv:
        d = data()
        for k, v in d.items():
            print(k, len(v), sorted({(r["kind"], r["series"]) for r in v})[:12])
    else:
        ThreadingHTTPServer(("127.0.0.1", 8770), H).serve_forever()
