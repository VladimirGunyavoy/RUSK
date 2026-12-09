#!/usr/bin/env python3
"""Реестр ролей цепочки: кто жив, нужен ли новый, можно ли воскресить, кому писать.

Состояние — журнал событий <проект>/journals/_sentinel/roster.jsonl (проект — по cwd, env CHAIN_PROJECT, либо вверх до папки с
journals/_sentinel). Роли отмечаются через `mark`; reap_idle/watchdog/resurrect ставят свои отметки сами.

  roster.py mark <имя> <состояние> [--next <имя>] [--note "…"] [--by <кто>]
      состояния: started | working | waiting_bg | dialog | idle | handed_off | closed | reopened
      (авто: reaped, dead, resurrected — ставят скрипты)
      Совместимость с прежними метками (mark сам их ставит/снимает, reap_idle/watchdog работают как раньше):
        started/working/idle -> снимает finished_<имя>; working/idle -> ещё и waiting_bg_<имя>
        dialog     -> touch keep_<имя>          (повторный mark другого состояния keep_ НЕ снимает: `mark <имя> idle --drop-keep`)
        waiting_bg -> waiting_bg_<имя> (в файле note)
        handed_off -> touch finished_<имя> (--next преемник; «нет»/«—» = преемника не будет)
        closed     -> touch finished_<имя> (роль/линия закрыта решением; --note кто и почему)
        reopened   -> снимает finished_<имя>
  roster.py show [--role R] [--all] [--json]    таблица роль×линия (--all: все проекты хаба, где есть roster.jsonl)
  roster.py who <роль>[/<линия>]               печатает tmux-сессию адресата; код 3, если нет живого
  roster.py backfill [--days 7]                первичное заполнение из JOURNAL.md, sid_/finished_/keep_/waiting_bg_ и tmux (идемпотентно)

Имя: <маш>-<проект>-<роль>-[<линия>]<N>; линия worker'а: b61 -> B, c56 -> C, s6 -> s, 132 -> A.
"""
import argparse, glob, json, os, re, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "machines"))
import machine  # NAME_RE, current()

LIVE_STATES = {"started", "working", "waiting_bg", "dialog", "idle", "resurrected", "reopened"}
ENDED = {"handed_off", "closed", "reaped", "dead"}
MARKS = LIVE_STATES | {"handed_off", "closed"}          # то, что можно ставить руками
AUTO = {"reaped", "dead", "resurrected"}
NO_NEXT = {"нет", "—", "-", "none", ""}
SUCCESSOR_WAIT_MIN = 15      # преемник из handed_off --next не поднялся за столько — нужен новый
ACTIVE_SLOT_H = 24           # worker/dispatcher: линия без движения дольше — неактивна, «нужен новый» не горит
ACTIVE_MIN = 10              # запись usage_log не старше — «активен»
RESURRECT_H = 24
NEED_ALWAYS = {"research"}
NEED_IF_ACTIVE = {"worker", "dispatcher"}


# ---------- имена, проект ----------
def parse_name(name: str):
    """-> dict(machine, project, role, line, n, slot) или None."""
    name = name.removeprefix("hop-")
    m = machine.NAME_RE.match(name)
    if not m:
        return None
    role, ln = m["role"], (m["line"] or "")
    if role == "worker":
        ln = "s" if ln == "s" else (ln.upper() if ln else "A")
    else:
        ln = ln.upper() if ln else ""
    return dict(machine=m["machine"], project=m["project"], role=role, line=ln, n=int(m["n"]), slot=(role, ln))


def slot_label(slot) -> str:
    return f"{slot[0]}/{slot[1]}" if slot[1] else slot[0]


def sdir(proj) -> Path:
    return Path(proj) / "journals" / "_sentinel"


def log_path(proj) -> Path:
    return sdir(proj) / "roster.jsonl"


def now_ts() -> float:
    return time.time()


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))


# ---------- журнал событий ----------
def record(proj, name, state, next=None, note=None, by=None, t=None, files=False):
    """Дописать событие. files=True — ещё и существующие метки (так делает `mark`)."""
    name = name.removeprefix("hop-")
    p = parse_name(name) or {"role": "?", "line": ""}
    t = t or now_ts()
    ev = {"ts": iso(t), "t": round(t, 1), "name": name, "role": p["role"], "line": p["line"], "state": state,
          "next": (next or None), "note": note or None, "by": by or "self"}
    sdir(proj).mkdir(parents=True, exist_ok=True)
    with open(log_path(proj), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
    if files:
        apply_files(proj, name, state, note, drop_keep=False)
    return ev


def apply_files(proj, name, state, note=None, drop_keep=False):
    d = sdir(proj)
    rm = lambda *pre: [(d / f"{x}_{name}").unlink(missing_ok=True) for x in pre]
    touch = lambda pre, txt="": (d / f"{pre}_{name}").write_text(txt, encoding="utf-8")
    if state in ("started", "reopened"):
        rm("finished")
    elif state in ("working", "idle"):
        rm("finished", "waiting_bg")
        if drop_keep:
            rm("keep")
    elif state == "dialog":
        touch("keep")
    elif state == "waiting_bg":
        touch("waiting_bg", (note or "ждёт фоновую задачу") + "\n")
    elif state in ("handed_off", "closed"):
        touch("finished")


def read_events(proj):
    out = []
    try:
        for l in open(log_path(proj), encoding="utf-8"):
            try:
                out.append(json.loads(l))
            except ValueError:
                pass
    except OSError:
        pass
    return sorted(out, key=lambda e: e["t"])


def fold(events):
    """-> (agents{name: dict}, closed_slots{slot: bool}). Закрыта линия, если последнее событие её слота — closed
    (любое started/reopened/working/... агента этой линии после него — снова открыта)."""
    ag, closed = {}, {}
    for e in events:
        p = parse_name(e["name"])
        if not p:
            continue
        a = ag.setdefault(e["name"], dict(name=e["name"], **p, state=None, t=0, next=None, note=None, by=None))
        prev = a["state"]
        a.update(state=e["state"], t=e["t"], note=e.get("note"), by=e.get("by"))
        if e.get("next"):
            a["next"] = e["next"]
        elif e["state"] in ("started", "reopened"):
            a["next"] = None
        if e["state"] == "closed":
            closed[p["slot"]] = True
        elif e["state"] in ("started", "reopened", "working", "resurrected"):
            closed[p["slot"]] = False
    return ag, closed


# ---------- окружение: tmux, usage_log, транскрипты, JOURNAL ----------
def tmux_sessions() -> dict:
    """{имя без hop-: cwd панели}"""
    r = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{session_name}\t#{pane_current_path}"], capture_output=True, text=True)
    out = {}
    for l in r.stdout.splitlines():
        s, _, c = l.partition("\t")
        if s.startswith("hop-"):
            out.setdefault(s[4:], c)
    return out


def read_sid(proj, name):
    p = parse_name(name)
    for fn in ((f"sid_{p['role']}-{name}.txt" if p else None), f"sid_{name}.txt"):
        if fn:
            try:
                s = (sdir(proj) / fn).read_text().strip()
                if s:
                    return s
            except OSError:
                pass
    return None


def usage_by_sid(proj, tail_mb=6):
    """{sid: (последняя запись ts, ts последнего изменения cost, ctx%)} по хвосту usage_log проекта."""
    import datetime
    out = {}
    path = Path(proj) / ".claude" / "usage_log.jsonl"
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail_mb * 1048576))
            data = f.read().decode("utf-8", "ignore").splitlines()[1:]
    except OSError:
        return out
    last = {}
    for l in data:
        try:
            r = json.loads(l)
            t = datetime.datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).timestamp()
            sid, c = r["session_id"], r.get("cost_usd")
        except Exception:
            continue
        o = out.get(sid)
        if o is None or c != last[sid]:
            chg = t
        else:
            chg = o[1]
        last[sid] = c
        out[sid] = (t, chg, r.get("ctx_pct"))
    return out


def transcript_age_h(sid):
    hits = glob.glob(f"{os.path.expanduser('~')}/.claude*/projects/*/{sid}.jsonl")
    return (now_ts() - max(os.path.getmtime(h) for h in hits)) / 3600 if hits else None


def journal_last(proj):
    """{имя: последняя строка JOURNAL.md агента, обрезанная}"""
    out = {}
    try:
        for l in open(Path(proj) / ".llm" / "chain" / "JOURNAL.md", encoding="utf-8", errors="replace"):
            f = [x.strip() for x in l.rstrip("\n").split(" | ")]
            if len(f) < 3:
                continue
            i = 1 if re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d", f[0]) else 0
            if parse_name(f[i]) and len(f) > i + 1:
                out[f[i]] = " | ".join(f[i + 1:i + 3])
    except OSError:
        pass
    return out


def chain_stopped(proj) -> bool:
    """CHAIN_STOPPED / USER_STOP или SOLVED (как research_stopped в account_watchdog)."""
    chain = Path(proj) / ".llm" / "chain"
    if any((d / f).exists() for d in (sdir(proj), chain) for f in ("CHAIN_STOPPED", "USER_STOP")):
        return True
    for f in ("STATUS.md", "JOURNAL.md"):
        try:
            if re.search(r"(?m)(^[#*\- ]*|\| *)SOLVED\b", (chain / f).read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            pass
    return False


# ---------- снимок ----------
def snapshot(proj, tmux=None, usage=None, t_age=None, now=None, stopped=None, jlast=None, local_only=True):
    """-> список строк по слотам (роль×линия) проекта."""
    proj = Path(proj)
    now = now or now_ts()
    tmux = tmux_sessions() if tmux is None else tmux
    ag, closed = fold(read_events(proj))
    # живые tmux-агенты проекта, которых в журнале нет: по sid-файлу проекта или cwd панели
    for nm, cwd in tmux.items():
        if nm in ag:
            continue
        p = parse_name(nm)
        if p and (read_sid(proj, nm) or str(cwd).startswith(str(proj))):
            ag[nm] = dict(name=nm, **p, state=None, t=0, next=None, note=None, by=None)
    usage = usage_by_sid(proj) if usage is None else usage
    t_age = t_age or transcript_age_h
    stopped = chain_stopped(proj) if stopped is None else stopped
    jlast = journal_last(proj) if jlast is None else jlast
    slots = {}
    for a in ag.values():
        slots.setdefault(a["slot"], []).append(a)
    rows = []
    for slot, lst in sorted(slots.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        lst.sort(key=lambda a: a["n"])
        alive = lambda a: a["name"] in tmux
        writable = [a for a in lst if alive(a) and a["state"] not in ENDED]
        cur = writable[-1] if writable else lst[-1]
        sid = read_sid(proj, cur["name"])
        u = usage.get(sid) if sid else None
        last_t = max([cur["t"]] + [x["t"] for x in lst]) if lst else 0
        # жив
        if not alive(cur):
            live = "нет"
        elif u and now - u[0] <= ACTIVE_MIN * 60:
            live = "активен" if now - u[1] <= ACTIVE_MIN * 60 else "тихо (запись есть, cost не растёт)"
        else:
            live = "tmux есть, записей нет" if not u else f"tmux есть, молчит {(now - u[0]) / 60:.0f} мин"
        # нужен новый
        need, why = False, ""
        if stopped:
            why = "цепочка остановлена"
        elif closed.get(slot):
            why = "линия закрыта"
        elif writable:
            why = ""
        else:
            hd = [a for a in lst if a["state"] == "handed_off"]
            top = lst[-1]
            nxt = top["next"] if top["state"] in ("handed_off", "reaped") else None
            if nxt and nxt.lower() not in NO_NEXT:
                nn = nxt.removeprefix("hop-")
                if nn in tmux or nn in ag:
                    why = f"ждём преемника {nn}"
                elif now - top["t"] < SUCCESSOR_WAIT_MIN * 60:
                    why = f"преемник {nn} ещё не поднят (<{SUCCESSOR_WAIT_MIN} мин)"
                else:
                    need, why = True, f"преемник {nn} не поднялся"
            elif slot[0] in NEED_ALWAYS:
                need, why = True, "research нужен всегда"
            elif nxt is not None and nxt.lower() in NO_NEXT and top["state"] in ("handed_off", "reaped"):
                why = "сдал без преемника (next=нет)"
            elif slot[0] in NEED_IF_ACTIVE:
                if now - last_t <= ACTIVE_SLOT_H * 3600:
                    need, why = True, "нет живого агента"
                else:
                    why = f"линия неактивна > {ACTIVE_SLOT_H} ч"
            else:
                why = "по требованию"
        # воскресить
        res = "нет"
        top = lst[-1]
        if alive(top):
            res = "жив"
        elif top["state"] in ("handed_off", "closed", "reaped"):
            res = f"нет ({top['state']})"
        else:
            s2 = read_sid(proj, top["name"])
            age = t_age(s2) if s2 else None
            res = ("нет (нет sid)" if not s2 else "нет (транскрипт не найден)" if age is None else
                   f"нет (транскрипт {age:.0f} ч)" if age > RESURRECT_H else f"да ({top['name']})")
        to = f"hop-{writable[-1]['name']}" if writable else "нет — поднять/воскресить"
        rows.append(dict(slot=slot_label(slot), role=slot[0], line=slot[1], agent=cur["name"], state=cur["state"] or "не отмечался",
                         since=iso(cur["t"]) if cur["t"] else "", alive=live, ctx=(u[2] if u else None), need=need, need_why=why,
                         resurrect=res, write_to=to, last=jlast.get(cur["name"], ""), project=proj.name,
                         tmux_alive=alive(cur), closed=bool(closed.get(slot))))
    return rows


def fmt_table(rows) -> str:
    cols = [("slot", "Роль/линия"), ("agent", "Агент"), ("state", "Состояние"), ("since", "С"), ("alive", "Жив"), ("ctx", "ctx%"),
            ("need", "Нужен новый"), ("resurrect", "Воскресить"), ("write_to", "Кому писать"), ("last", "Последнее в JOURNAL")]
    def cell(r, k):
        v = r[k]
        if k == "need":
            return ("ДА — " if v else "нет") + (r["need_why"] if v else (f" ({r['need_why']})" if r["need_why"] else ""))
        if k == "since":
            return v[5:16].replace("T", " ")
        if k == "last":
            return v[:70]
        return "" if v is None else str(v)
    tab = [[h for _, h in cols]] + [[cell(r, k) for k, _ in cols] for r in rows]
    w = [max(len(x[i]) for x in tab) for i in range(len(cols))]
    return "\n".join("  ".join(x[i].ljust(w[i]) for i in range(len(cols))).rstrip() for x in tab)


def all_projects():
    return sorted(p.parent.parent.parent for p in Path.home().glob("claude-work/projects/**/journals/_sentinel/roster.jsonl"))


# ---------- автоотметки (watchdog) ----------
IDLE_QUIET_MIN = 45


def tick(tmux=None, projects=None, now=None, dry=False, local_machine=None):
    """Для watchdog (раз в 5 мин): dead — tmux-сессии нет, а последняя отметка не handed_off/closed/reaped/dead;
    idle — жив, но cost не растёт ≥ IDLE_QUIET_MIN; снова working — cost снова растёт. -> список (проект, имя, что)."""
    now = now or now_ts()
    tmux = tmux_sessions() if tmux is None else tmux
    local_machine = local_machine or machine.current()
    out = []
    for proj in (projects if projects is not None else all_projects()):
        ag, _ = fold(read_events(proj))
        usage = None
        for a in ag.values():
            if a["machine"] != local_machine:
                continue                      # агенты других машин — не наша tmux
            st = a["state"]
            if a["name"] not in tmux:
                if st in LIVE_STATES and now - a["t"] > 120:     # 2 мин — гонка с поднятием сессии
                    out.append((str(proj), a["name"], "dead"))
                    if not dry:
                        record(proj, a["name"], "dead", by="watchdog", t=now)
                continue
            if st in ("started", "working", "resurrected", "idle", "reopened"):
                usage = usage if usage is not None else usage_by_sid(proj)
                sid = read_sid(proj, a["name"])
                u = usage.get(sid) if sid else None
                if not u:
                    continue
                quiet = (now - u[1]) / 60
                if st != "idle" and quiet >= IDLE_QUIET_MIN and now - a["t"] >= IDLE_QUIET_MIN * 60:
                    out.append((str(proj), a["name"], "idle"))
                    if not dry:
                        record(proj, a["name"], "idle", note=f"cost не растёт {quiet:.0f} мин", by="watchdog", t=now)
                elif st == "idle" and a["by"] == "watchdog" and quiet < ACTIVE_MIN:
                    out.append((str(proj), a["name"], "working"))
                    if not dry:
                        record(proj, a["name"], "working", note="cost снова растёт", by="watchdog", t=now)
    return out


def need_events(proj, rows, state, now=None, min_min=10, repeat_min=30):
    """«Нужен новый» ≥ min_min мин подряд -> [(слот-строка, мин)] (не чаще раза в repeat_min). state — словарь watchdog'а."""
    now = now or now_ts()
    st = state.setdefault("roster_need", {})
    seen, out = set(), []
    for r in rows:
        k = f"{proj}:{r['slot']}"
        if not r["need"]:
            continue
        seen.add(k)
        x = st.setdefault(k, {"since": now, "last": 0})
        mins = (now - x["since"]) / 60
        if mins >= min_min and now - x["last"] >= repeat_min * 60:
            x["last"] = now
            out.append((r, mins))
    for k in [k for k in st if k.startswith(f"{proj}:") and k not in seen]:
        del st[k]
    return out


# ---------- backfill ----------
TIME_RE = re.compile(r"^\d\d:\d\d(:\d\d)?$")
DATE_RE = re.compile(r"^(\d{4}-\d\d-\d\d) (\d\d:\d\d(?::\d\d)?)$")


def journal_events(proj, since):
    """События из JOURNAL.md: (t, name, state, next, note). Даты есть не у всех строк — берём последнюю виденную, при откате времени
    назад > 6 ч считаем, что наступили следующие сутки."""
    import datetime
    out, cur_date, prev_sec = [], None, None
    try:
        lines = open(Path(proj) / ".llm" / "chain" / "JOURNAL.md", encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        return out
    for l in lines:
        f = [x.strip() for x in l.split(" | ")]
        if len(f) < 2:
            continue
        m = DATE_RE.match(f[0])
        i = 1 if m else 0
        hhmm = None
        if m:
            cur_date = datetime.date.fromisoformat(m.group(1)); hhmm = m.group(2)
        elif f and TIME_RE.match(f[-1]):
            hhmm = f[-1]
        if len(f) <= i + 1 or not parse_name(f[i]) or cur_date is None:
            continue
        sec = None
        if hhmm:
            hh = [int(x) for x in hhmm.split(":")] + [0]
            sec = hh[0] * 3600 + hh[1] * 60 + hh[2]
            if not m and prev_sec is not None and sec < prev_sec - 6 * 3600:
                cur_date += datetime.timedelta(days=1)
            prev_sec = sec
        else:
            sec = prev_sec or 0
        t = datetime.datetime.combine(cur_date, datetime.time()).timestamp() + sec
        name, kind, rest = f[i], f[i + 1], " | ".join(f[i + 2:])
        if t < since:
            continue
        if kind == "started":
            out.append((t, name, "started", None, None))
        elif kind == "done":
            nx = re.search(r"next=([^\s|]+)", rest)
            out.append((t, name, "handed_off", nx.group(1) if nx else None, None))
            if re.search(r"линия \S+ закрыта", rest):
                out.append((t + 0.1, name, "closed", None, "из JOURNAL: " + rest[:80]))
        elif kind in ("line-close", "closed"):
            out.append((t, name, "closed", None, "из JOURNAL: " + rest[:80]))
    return out


def backfill(proj, days=7, tmux=None, dry=False):
    proj = Path(proj)
    tmux = tmux_sessions() if tmux is None else tmux
    since = now_ts() - days * 86400
    have = {(e["name"], e["state"]) for e in read_events(proj) if e.get("by") == "backfill"}
    ev = [(t, n, s, nx, nt) for t, n, s, nx, nt in journal_events(proj, since)]
    names = {e[1] for e in ev}
    d = sdir(proj)
    for f in d.glob("sid_*.txt"):
        nm = f.name[4:-4]
        p = parse_name(nm) or parse_name(nm.split("-", 1)[-1])
        nm = nm if parse_name(nm) else nm.split("-", 1)[-1]
        if p and f.stat().st_mtime >= since and nm not in names:
            ev.append((f.stat().st_mtime, nm, "started", None, "sid-файл"))
            names.add(nm)
    for nm in tmux:
        if parse_name(nm) and nm not in names and (read_sid(proj, nm) or str(tmux[nm]).startswith(str(proj))):
            ev.append((now_ts() - 1, nm, "working", None, "жив в tmux"))
            names.add(nm)
    # метки-файлы
    for pre, st in (("finished", "handed_off"), ("keep", "dialog"), ("waiting_bg", "waiting_bg")):
        for f in d.glob(f"{pre}_*"):
            nm = f.name[len(pre) + 1:]
            if parse_name(nm) and f.stat().st_mtime >= since and (nm in names or nm in tmux):
                note = None
                if st == "waiting_bg":
                    try: note = f.read_text().strip()[:100]
                    except OSError: pass
                ev.append((f.stat().st_mtime, nm, st, None, note))
    # итог по каждому агенту: у сдавших без журнала `done` — handed_off по finished_; нет tmux и нет конца — dead
    last = {}
    for e in sorted(ev):
        last[e[1]] = e
    added = 0
    for t, nm, st, nx, nt in sorted(ev):
        if (nm, st) in have:
            continue
        if not dry:
            record(proj, nm, st, next=nx, note=nt, by="backfill", t=t)
        added += 1
    ag, _ = fold(read_events(proj) if not dry else [])
    for nm, a in ag.items():
        if parse_name(nm)["machine"] == machine.current() and a["state"] in LIVE_STATES and nm not in tmux and (nm, "dead") not in have:
            if not dry:
                record(proj, nm, "dead", note="нет tmux при backfill", by="backfill", t=a["t"] + 1)
            added += 1
    return added


# ---------- CLI ----------
def project_of_cwd():
    return machine.project_root()


def cmd_who(proj, arg):
    role, _, line = arg.partition("/")
    rows = [r for r in snapshot(proj) if r["role"] == role and (not line or r["line"].lower() == line.lower())]
    for r in rows:
        if r["write_to"].startswith("hop-"):
            print(r["write_to"])
            return 0
    return 3


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mark"); m.add_argument("name"); m.add_argument("state", choices=sorted(MARKS))
    m.add_argument("--next"); m.add_argument("--note"); m.add_argument("--by"); m.add_argument("--drop-keep", action="store_true")
    s = sub.add_parser("show"); s.add_argument("--role"); s.add_argument("--all", action="store_true"); s.add_argument("--json", action="store_true")
    w = sub.add_parser("who"); w.add_argument("target")
    b = sub.add_parser("backfill"); b.add_argument("--days", type=float, default=7); b.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    proj = project_of_cwd()
    if a.cmd == "mark":
        name = a.name.removeprefix("hop-")
        if not parse_name(name):
            print(f"roster: имя «{name}» не по схеме <маш>-<проект>-<роль>-[<линия>]<N>", file=sys.stderr)
            return 2
        if a.state == "handed_off" and not a.next:
            print("roster: подсказка: --next <преемник> (или --next нет, если преемника не будет)", file=sys.stderr)
        ev = record(proj, name, a.state, next=a.next, note=a.note, by=a.by or name, files=True)
        if a.drop_keep:
            (sdir(proj) / f"keep_{name}").unlink(missing_ok=True)
        print(f"{ev['ts']} {name} [{ev['role']}/{ev['line'] or '-'}] -> {a.state}" + (f" next={a.next}" if a.next else ""))
        return 0
    if a.cmd == "who":
        return cmd_who(proj, a.target)
    if a.cmd == "backfill":
        print(f"добавлено событий: {backfill(proj, a.days, dry=a.dry_run)}")
        return 0
    rows = []
    for p in (all_projects() if a.all else [proj]):
        rows += snapshot(p)
    if a.role:
        rows = [r for r in rows if r["role"] == a.role]
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    else:
        print(fmt_table(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
