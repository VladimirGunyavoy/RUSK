#!/usr/bin/env python3
"""session_length — оптимальная длина смены (софт по ctx%) по замеру, на каждый проект цепочки (meta-1 + fixer-3, 2026-11-14).

Метод (myproject/reports/token_costs_2026-11-14/README.md): шаг = ход агента (всплеск роста cost_usd, паузы >= 3 мин); шаг 0 — старт (S),
последний шаг сданной сессии (есть finished_<имя>) — хендофф (H). Стоимость рабочего шага = a + b·контекст, контекст растёт на g токенов за шаг от
ctx0. Средняя цена шага при N шагах C(N)/N = (S + H + N(a + b·ctx0) + b·g·N(N+1)/2)/N, минимум N* = sqrt(2(S+H)/(b·g)). Оптимум в ctx% =
(ctx0 + g·N*) / окно модели (окно = медиана ctxtok/ctx_pct по логу). ДИ — бутстреп по сессиям. Рекомендованный софт = оптимум + 5 п.п. (слово
пользователя 2026-11-14), не выше софта класса в pulse.py; флаг «мало данных»: < 5 сданных сессий группы или ДИ шире ±10 п.п.

Окно — последние DAYS дней; группа = роль × модель (роль из имени через journals/_sentinel/sid_*.txt проекта). Лог читается потоком.
  python3 session_length.py [--days 14] [--projects myproject,otherproject] [--no-send] [--out-root DIR]
Выход: <проект>/.llm/chain/history/session_length/<дата>.md + .png; строка в ~/claude-work/system/llm/history/session_length_pending.md;
сообщение живой мете проекта (tmux hop-*-meta-*; нет — только pending). Cron хаба: пн 07:00 МСК (см. crontab)."""
import argparse, datetime as dt, glob, json, os, re, subprocess, sys, time, warnings
warnings.filterwarnings("ignore", message="All-NaN slice")
import numpy as np
from tqdm import tqdm

HOME = os.path.expanduser("~")
PROJ_ROOT = os.path.join(HOME, "claude-work", "projects")
PENDING = os.environ.get("SL_PENDING") or os.path.join(HOME, "claude-work", "system", "llm", "history", "session_length_pending.md")
GAP_MIN, NBOOT, PLUS_PP, ZONE = 3, 500, 5, 0.02
ROLE_RE = re.compile(r"-(worker|research|dispatcher|fixer|meta|searcher|explainer|mechanic|senior|tracer|watcher)-")
RNG = np.random.default_rng(1)
sys.path.insert(0, os.path.join(HOME, "claude-work", "system", "infra", "chain"))
import ctx_start as CS  # noqa: E402
START_FLAG_PP = 8     # старт сессии > медиана роли + 8 п.п. — раздутый хендофф


def class_softs():
    """role -> софт класса из pulse.py (explainer/senior и пр. без класса — 30)."""
    sys.path.insert(0, os.path.join(HOME, "claude-work", "system", "infra", "chain"))
    try:
        import pulse  # noqa
        out = {}
        for c in pulse.AgentPulse.__subclasses__():
            def walk(k):
                if getattr(k, "role", ""):
                    out[k.role] = k.soft_ctx
                for s in k.__subclasses__():
                    walk(s)
            walk(c)
        out.setdefault("senior", 45)       # fixer-17 07.12: потолок senior 45 (ARCH §Коридоры 45/55); у pulse.py класса senior нет
        return out
    except Exception as e:  # noqa
        print("class_softs:", e, file=sys.stderr)
        return {}


def find_projects(only=None):
    res = {}
    for f in glob.glob(PROJ_ROOT + "/**/.claude/usage_log*.jsonl", recursive=True):
        root = f.split("/.claude/")[0]
        rel = os.path.relpath(root, PROJ_ROOT)
        if not os.path.isdir(os.path.join(root, "journals", "_sentinel")):
            continue
        if only and not any(o == rel or o == os.path.basename(root) for o in only):
            continue
        res.setdefault(root, []).append(f)
    return res


def read_logs(files, since_ts):
    """sid -> (ts[], cost[], ctx[], ctxtok[], model). Поток; старые строки отсекаются по префиксу даты без json.loads."""
    cutoff = dt.datetime.fromtimestamp(since_ts, dt.timezone.utc).strftime("%Y-%m-%d")
    d = {}
    for f in files:
        size = os.path.getsize(f)
        with open(f, "rb") as fh, tqdm(total=size, unit="B", unit_scale=True, desc=os.path.basename(f)[:28], mininterval=10, leave=False) as bar:
            for line in fh:
                bar.update(len(line))
                if line[8:18].decode("ascii", "ignore") < cutoff:
                    continue
                try:
                    r = json.loads(line)
                    ts = dt.datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).timestamp()
                except Exception:
                    continue
                if ts < since_ts or not r.get("session_id") or r.get("cost_usd") is None:
                    continue
                rec = d.setdefault(r["session_id"], [])
                tok = sum((r.get(x) or 0) for x in ("input_tokens", "cache_read_tokens", "cache_creation_tokens"))
                ctx = r.get("ctx_pct")
                rec.append((ts, float(r["cost_usd"]), float(ctx) if ctx is not None else np.nan, float(tok), r.get("model") or "?"))
    return d


def sid_names(root):
    m = {}
    for f in glob.glob(os.path.join(root, "journals", "_sentinel", "sid_*.txt")):
        mm = re.match(r"sid_[a-z]+-(.+)\.txt", os.path.basename(f))
        try:
            s = open(f).read().strip()
        except OSError:
            continue
        if mm and s:
            m[s] = mm.group(1)
    return m


def build_sessions(root, logs, since_ts):
    names = sid_names(root)
    sess = []
    for sid, rows in logs.items():
        name = names.get(sid)
        if not name:
            continue
        rows = sorted(set(rows))                       # дубли строк из разных файлов
        ts = np.array([r[0] for r in rows]); cost = np.array([r[1] for r in rows]); tok = np.array([r[3] for r in rows])
        if ts[0] < since_ts:
            continue
        dc = np.clip(np.diff(cost, prepend=cost[0]), 0, None)
        keep = dc > 0
        if keep.sum() < 10:
            continue
        ts, dc, tok = ts[keep], dc[keep], tok[keep]
        model = max(set(r[4] for r in rows), key=[r[4] for r in rows].count)
        parts = np.split(np.arange(len(ts)), np.where(np.diff(ts) > GAP_MIN * 60)[0] + 1)
        fin = os.path.join(root, "journals", "_sentinel", f"finished_{name}")
        done = os.path.exists(fin)
        if done:
            tf = os.path.getmtime(fin)
            parts = [p for p in parts if ts[p[0]] <= tf + 120]
        if len(parts) < 4:
            continue
        cs = np.array([dc[p].sum() for p in parts]); tk = np.array([np.nanmax(tok[p]) for p in parts])
        drop = np.where(tk[1:] < 0.7 * np.maximum.accumulate(tk)[:-1])[0]
        if len(drop):
            cs, tk, done = cs[:drop[0] + 1], tk[:drop[0] + 1], False
        S = cs[0]; H = cs[-1] if done else np.nan
        wc, wt = (cs[1:-1], tk[1:-1]) if done else (cs[1:], tk[1:])
        if len(wc) < 3:
            continue
        n = np.arange(1, len(wc) + 1)
        g = np.polyfit(n, wt, 1)[0]
        m = ROLE_RE.search(name)
        t_c = rows[0][0] + CS.START_DELAY_S
        c_start = next((r[2] for r in rows if r[0] >= t_c and r[2] == r[2]), np.nan)     # ctx% через 10 мин после первой записи
        sess.append(dict(sid=sid, name=name, c_start=c_start, role=m.group(1) if m else "?", model=model, S=S, H=H, N=len(wc), ctx0=tk[0], g=g,
                         wc=wc, wt=wt, done=done, ts0=ts[0]))
    return sess


def windows(logs):
    """окно контекста модели в токенах: медиана ctxtok/(ctx_pct/100) по строкам с ctx >= 5%."""
    acc = {}
    for rows in logs.values():
        for ts, c, ctx, tok, model in rows:
            if ctx and ctx >= 5 and tok > 0:
                acc.setdefault(model, []).append(tok / (ctx / 100))
    return {m: float(np.median(v)) for m, v in acc.items() if len(v) >= 20}


def suff(group):
    """достаточные статистики на сессию для МНК cost ~ a + b·tok(k): n, Σx, Σy, Σxy, Σxx."""
    out = []
    for s in group:
        x = s["wt"] / 1e3; y = s["wc"]
        out.append((len(x), x.sum(), y.sum(), (x * y).sum(), (x * x).sum()))
    return np.array(out)


def fit_stats(group, idx, st):
    sel = st[idx].sum(0); n, sx, sy, sxy, sxx = sel
    den = n * sxx - sx * sx
    b = (n * sxy - sx * sy) / den if den > 0 else np.nan
    a = (sy - b * sx) / n if n else np.nan
    gs = [group[i] for i in idx]
    return dict(S=np.nanmedian([s["S"] for s in gs]), H=np.nanmedian([s["H"] for s in gs]), a=a, b=b,
                g=np.nanmedian([s["g"] for s in gs]) / 1e3, ctx0=np.nanmedian([s["ctx0"] for s in gs]) / 1e3)


def nstar(p):
    if not (p["b"] > 0 and p["g"] > 0):
        return np.nan
    h = 0.0 if np.isnan(p["H"]) else p["H"]
    return float(np.sqrt(2 * (p["S"] + h) / (p["b"] * p["g"])))


def avg_cost(p, N):
    N = np.asarray(N, float); h = 0.0 if np.isnan(p["H"]) else p["H"]
    return (p["S"] + h + N * (p["a"] + p["b"] * p["ctx0"]) + p["b"] * p["g"] * N * (N + 1) / 2) / N


def analyse_group(group, window_tok):
    st = suff(group); idx = np.arange(len(group)); p = fit_stats(group, idx, st); Ns = nstar(p)
    res = dict(n=len(group), n_handoff=sum(1 for s in group if s["done"]), p=p, N_star=Ns, N_med=float(np.median([s["N"] for s in group])))
    if np.isnan(Ns):
        res.update(opt=np.nan, ci=(np.nan, np.nan), zone=(np.nan, np.nan), flag="нет минимума (b или g ≤ 0)")
        return res
    pct = lambda q: 100 * (q["ctx0"] + q["g"] * nstar(q)) * 1e3 / window_tok
    res["opt"] = pct(p)
    bs = []
    for _ in range(NBOOT):
        q = fit_stats(group, RNG.integers(0, len(group), len(group)), st)
        v = pct(q)
        if np.isfinite(v):
            bs.append(v)
    res["ci"] = tuple(np.percentile(bs, [2.5, 97.5])) if len(bs) > 20 else (np.nan, np.nan)
    N = np.arange(1, int(Ns * 4) + 2); c = avg_cost(p, N); ok = N[c <= c.min() * (1 + ZONE)]
    z = lambda n: 100 * (p["ctx0"] + p["g"] * n) * 1e3 / window_tok
    res["zone"] = (z(ok.min()), z(ok.max()))
    width = (res["ci"][1] - res["ci"][0]) / 2
    low = []
    if res["n_handoff"] < 5:
        low.append(f"мало сданных сессий ({res['n_handoff']}<5)")
    if not np.isfinite(width) or width > 10:
        low.append(f"ДИ шире ±10 п.п. (±{width:.0f})" if np.isfinite(width) else "ДИ не оценён")
    res["flag"] = "; ".join(low)
    res["avg_at_Nmed"] = float(avg_cost(p, res["N_med"])); res["avg_at_Nstar"] = float(avg_cost(p, Ns))
    res["curve"] = (N, c)
    return res


def current_soft(root, role, cls):
    try:
        v = json.load(open(os.path.join(root, ".llm", "chain", "corridors.json")))[role]["soft"]
        return int(v), "проект"
    except Exception:
        return cls.get(role, 30), "класс"


def plot(root, results, windows_, path, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, axs = plt.subplots(1, 2, figsize=(13, 4.8), constrained_layout=True)
    cmap = plt.get_cmap("tab10")
    for i, ((role, model), r) in enumerate(sorted(results.items())):
        if "curve" not in r:
            continue
        col = cmap(i % 10); w = windows_[model]; p = r["p"]; lab = f"{role} · {model} (n={r['n']})"
        N, c = r["curve"]; x = 100 * (p["ctx0"] + p["g"] * N) * 1e3 / w
        axs[0].plot(x, c, color=col, label=lab); axs[0].axvline(r["opt"], color=col, ls="--", lw=1)
        axs[0].axvspan(*r["zone"], color=col, alpha=.08)
        xs = np.linspace(0, 100, 50); axs[1].plot(xs, p["a"] + p["b"] * (xs / 100 * w / 1e3), color=col, label=f"{lab}: b={p['b']*100:.3f} cents/1k tok")
    axs[0].set(title="Average step cost vs context at session end (dashed: optimum, band: within +2%)", xlabel="context at session end, % of window",
               ylabel="$ per step incl. start and handoff", xlim=(0, 100))
    axs[1].set(title="Marginal step cost vs context", xlabel="context, % of window", ylabel="$ per step", xlim=(0, 100), ylim=(0, None))
    for ax in axs:
        ax.grid(alpha=.3); ax.legend(fontsize=7)
    fig.suptitle(title, fontsize=10); fig.savefig(path, dpi=110); plt.close(fig)


def send_meta(root, rel, text):
    toks = [rel.lower().replace("-", "").replace("/", ""), os.path.basename(root).lower().replace("-", ""), os.path.basename(root).lower().split("-")[0]]
    out = subprocess.run(["tmux", "ls", "-F", "#S"], capture_output=True, text=True).stdout.split()
    for s in out:
        if s.startswith("hop-") and "-meta-" in s and any(t and t in s.replace("-", "") for t in toks):
            subprocess.run(["tmux", "send-keys", "-t", s, "-l", text]); time.sleep(1); subprocess.run(["tmux", "send-keys", "-t", s, "C-m"])
            return s
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14); ap.add_argument("--projects", default="")
    ap.add_argument("--no-send", action="store_true"); ap.add_argument("--out-root", default="")
    a = ap.parse_args()
    since = time.time() - a.days * 86400; today = dt.date.today().isoformat()
    cls = class_softs(); only = [x for x in a.projects.split(",") if x]
    summary = []
    for root, files in sorted(find_projects(only).items()):
        rel = os.path.relpath(root, PROJ_ROOT)
        print(f"== {rel}: {len(files)} лог(ов)", flush=True)
        logs = read_logs(files, since); wins = windows(logs); sess = build_sessions(root, logs, since)
        groups = {}
        for s in sess:
            groups.setdefault((s["role"], s["model"]), []).append(s)
        results = {}
        for key, g in groups.items():
            if key[0] == "?" or key[1] not in wins:
                continue
            if len(g) >= 3:
                results[key] = analyse_group(g, wins[key[1]])
            else:
                results[key] = dict(n=len(g), n_handoff=sum(1 for s in g if s["done"]), p=None, N_star=np.nan, opt=np.nan, ci=(np.nan, np.nan),
                                    zone=(np.nan, np.nan), flag="мало данных (< 3 сессий)", N_med=float(np.median([s["N"] for s in g])))
        if not results:
            print(f"{rel}: нет сессий с ролью в окне — пропуск")
            continue
        outdir = os.path.join(a.out_root or os.path.join(root, ".llm", "chain", "history"), "session_length") if not a.out_root else a.out_root
        os.makedirs(outdir, exist_ok=True)
        md = [f"# Длина смены по замеру — {rel}, {today} (окно {a.days} дн., сессий с ролью: {len(sess)})",
              "Метод: `infra/accounts/session_length.py` (README: myproject/reports/token_costs_2026-11-14). Оптимум — в % окна своей модели;",
              "рекомендованный софт = оптимум + 5 п.п., не выше софта класса (pulse.py). Расчёт учитывает только деньги (не качество на длинном контексте).", "",
              "| роль · модель | n (сдано) | S $ | H $ | N* | оптимум ctx% [95% ДИ] | зона ≤ +2% | реком. софт | текущий (источник) | флаг |", "|---|---|---|---|---|---|---|---|---|---|"]
        lines = []
        for (role, model), r in sorted(results.items()):
            cur, src = current_soft(root, role, cls)
            if np.isfinite(r["opt"]):
                rec = min(int(round(r["opt"])) + PLUS_PP, cls.get(role, 30))
                p = r["p"]
                md.append(f"| {role} · {model} | {r['n']} ({r['n_handoff']}) | {p['S']:.2f} | {p['H']:.2f} | {r['N_star']:.0f} (сейчас ~{r['N_med']:.0f}) | "
                          f"{r['opt']:.0f} [{r['ci'][0]:.0f}–{r['ci'][1]:.0f}] | {r['zone'][0]:.0f}–{r['zone'][1]:.0f} | {rec} | {cur} ({src}) | {r['flag'] or '—'} |")
                lines.append(f"{role}: оптимум {r['opt']:.0f}% / реком. софт {rec}% / текущий {cur}% ({src}) / n={r['n']}({r['n_handoff']}){' ⚠ ' + r['flag'] if r['flag'] else ''}")
            else:
                md.append(f"| {role} · {model} | {r['n']} ({r['n_handoff']}) | — | — | — | — | — | — | {cur} ({src}) | {r['flag']} |")
                lines.append(f"{role}: {r['flag']} / текущий {cur}% / n={r['n']}")
        # --- порог от старта: c_start и рабочий запас W (fixer-17, 07.12) ---
        by_key = {}
        for x in sess:
            if x["role"] != "?" and x["c_start"] == x["c_start"]:
                by_key.setdefault(CS.corridor_key(x["role"], x["name"]), []).append(x)
        md += ["", "## Порог от старта (софт сессии = c_start + W)", "",
               "| роль | n | медиана c_start % | W сейчас | реком. W = оптимум − медиана c_start + 5 | флаг |", "|---|---|---|---|---|---|"]
        cpath = os.path.join(root, ".llm", "chain", "corridors.json")
        try:
            corr = json.load(open(cpath))
        except Exception:
            corr = {}
        changed = False
        for key, xs in sorted(by_key.items()):
            med = float(np.median([x["c_start"] for x in xs])); role = key.removesuffix("-s")
            cur, _ = current_soft(root, role, cls)
            W = (corr.get(key) or {}).get("work")
            if W is None and len(xs) >= 3:                     # первый запуск: W = текущий софт − медиана (поведение в среднем прежнее)
                W = max(5.0, round(cur - med)); corr.setdefault(key, {})["work"] = W; changed = True
                Wtxt = f"{W:g} (записан сейчас)"
            else:
                Wtxt = "—" if W is None else f"{W:g}"
            opts = [(r["n"], r["opt"]) for (rl, _m), r in results.items() if rl == role and np.isfinite(r["opt"])]
            recW = f"{max(opts)[1] - med + PLUS_PP:.0f}" if opts else "—"
            big = [f"{x['name']} ({x['c_start']:.0f}%)" for x in xs if x["c_start"] > med + START_FLAG_PP]
            md.append(f"| {key} | {len(xs)} | {med:.0f} | {Wtxt} | {recW} | {'⚠ старт > медиана+%d: ' % START_FLAG_PP + ', '.join(big) if big else '—'} |")
            lines.append(f"{key}: c_start мед. {med:.0f}%, W {Wtxt}, реком. W {recW}" + (f" ⚠ раздутый старт: {', '.join(big)}" if big else ""))
        # --- ctx-burn: жизнь/скорость/старт/тревоги по ролям (fixer-27, 09.12; база — ctx_burn.refresh_baseline, тревоги — ctx_burn_alarms.jsonl) ---
        try:
            import ctx_burn as CB
            bl = CB.refresh_baseline(); ac = CB.alarm_counts(a.days)
            md += ["", "## Сгорание контекста по ролям (ctx-burn)", "", "| роль | сессий | жизнь, медиана ч | скорость, медиана %/ч (p90) | старт, медиана % (p90) | тревог за период |", "|---|---|---|---|---|---|"]
            for k, g in sorted(bl["groups"].items()):
                if not k.endswith("|*"): continue
                role = k[:-2]; f1 = lambda v: "—" if v is None else f"{v:.0f}"
                md.append(f"| {role} | {g['n']} | {g['life_med_h']:.1f} | {f1(g['r_med'])} ({f1(g['r_p90'])}) | {f1(g['c_start_med'])} ({f1(g['c_start_p90'])}) | {ac.get(role.removesuffix('-s'), 0)} |")
        except Exception as e:
            print("ctx-burn раздел:", repr(e))
        if changed:
            json.dump(corr, open(cpath, "w"), ensure_ascii=False)
        png = os.path.join(outdir, f"{today}.png")
        if any("curve" in r for r in results.values()):
            plot(root, results, wins, png, f"{rel} — {today}, window {a.days} days")
            md += ["", f"![]({today}.png)"]
        with open(os.path.join(outdir, f"{today}.md"), "w") as fh:
            fh.write("\n".join(md) + "\n")
        summary.append((rel, lines))
        row = f"| {rel} | {today} | " + "; ".join(lines) + " |"
        os.makedirs(os.path.dirname(PENDING), exist_ok=True)
        if not os.path.exists(PENDING):
            open(PENDING, "w").write("# session_length_pending — недельные отчёты длины смены (мета читает на §Старт и после обработки удаляет строку)\n"
                                     "| проект | дата | роли: оптимум / реком. софт / текущий / n |\n|---|---|---|\n")
        open(PENDING, "a").write(row + "\n")
        print("\n".join(lines))
        if not a.no_send and lines:
            to = send_meta(root, rel, f"fixer/session_length → meta ({rel}): недельный отчёт длины смены {today} — {os.path.join(outdir, today + '.md')}. "
                                      + " | ".join(lines)[:1500])
            print("отправлено мете:", to or "живой меты нет (только pending)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
