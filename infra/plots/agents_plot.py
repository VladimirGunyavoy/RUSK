#!/usr/bin/env python3
"""Two-panel PNG of what the live agents are burning, from .claude/usage_log.jsonl.

Panel 1 — how full every agent's context is over time, in per cent. Both models
in use carry a ~1M-token window (measured from this very log: tokens/ctx_pct gives
998k for Opus 5 and 1002k for Sonnet 5), so a per cent reads directly and converts
back at ~10k tokens per point. One line per Claude session; the legend carries the
agent name, its model, its account and the mean fill rate per minute.

Panel 2 — how full each account's 5-hour limit is, in per cent, straight from the
log's own five_hour_pct (no conversion, no fitting: this is the number the limit
is actually enforced on). A window reset shows as the drop it is. The legend
carries the current value and the mean burn rate in points per hour, measured
from the last DROP of the percentage onwards — averaging across a reset would
divide this window's consumption by hours that belong to the previous one.

Every series is one plain line with a dot per measurement — a line STOPS at the agent's last *real* measurement. The statusLine hook fires on
a timer as well as on events, so an agent that is idle or waiting keeps emitting
records with an unchanged cost and unchanged token counts; drawing those gives a
flat tail that looks like work. Only records whose cost_usd actually moved are
kept (see active_records), which also stops panel 2 from counting the same
request several times. Nothing is ever carried forward to "now".

Usage: python3 ~/claude-work/system/infra/plots/agents_plot.py [--hours 6] [--agent-hours 3] [--out PATH]
Runs once and exits; ~/claude-work/system/infra/plots/agents_plot_watcher.py re-runs it every 20 s.
"""
import argparse
import glob
import json
import logging
import math
import os
import re
import sys
import time
import time
from datetime import datetime, timedelta, timezone

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np

# "Segoe UI" is absent on the hub and matplotlib re-logs a findfont WARNING for
# every text artist on every render otherwise (learned in token_usage_plot.py).
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)

SYSTEM_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # ~/claude-work/system
REPO_ROOT = os.path.abspath(os.environ.get("CHAIN_PROJECT") or os.getcwd())  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
LOG_PATH = os.path.join(REPO_ROOT, ".claude", "usage_log.jsonl")
OUT_PATH = os.path.join(REPO_ROOT, ".claude", "agents_plot.png")
COLAB_RES_LOG = os.path.join(REPO_ROOT, "results_cache", "colab_resources.jsonl")
NAMES_CACHE = os.path.join(REPO_ROOT, ".claude", "agent_names.json")
SID_IN_PATH = re.compile(r"/claude-\d+/[^/]+/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/|$)")
GAP_MIN = 15           # silence longer than this marks an agent as quiet in the legend
DROP_MIN = 60          # silence this long + a finished_<name> marker drops the agent off the chart
SENTINEL_DIR = os.path.join(REPO_ROOT, "journals", "_sentinel")


def _other_projects():
    """Другие проекты цепочек на этой машине (напр. myproject): папки с .claude/usage_log.jsonl и journals/_sentinel.
    Явно — env CHAIN_PROJECTS (через «:»); иначе авто по ~/claude-work/projects/* (кроме proj: его подпроекты — свой REPO_ROOT)."""
    env = os.environ.get("CHAIN_PROJECTS")
    cands = [os.path.expanduser(x) for x in env.split(":") if x] if env else sorted(glob.glob(os.path.expanduser("~/claude-work/projects/*")))
    return [os.path.abspath(c) for c in cands if os.path.abspath(c) != REPO_ROOT
            and os.path.exists(os.path.join(c, ".claude", "usage_log.jsonl")) and os.path.isdir(os.path.join(c, "journals", "_sentinel"))]


OTHER_PROJECTS = _other_projects()
SENTINEL_DIRS = [SENTINEL_DIR] + [os.path.join(p, "journals", "_sentinel") for p in OTHER_PROJECTS]   # sid_*/finished_* агентов всех проектов


def read_logs(since):
    """usage_log основного проекта + других проектов (агенты myproject на тех же панелях), по времени."""
    recs = read_log(LOG_PATH, since)
    for p in OTHER_PROJECTS:
        recs.extend(read_log(os.path.join(p, ".claude", "usage_log.jsonl"), since))
    recs.sort(key=lambda d: d["_ts"])
    return recs


def is_finished(label):
    return any(os.path.exists(os.path.join(d, f"finished_{label}")) for d in SENTINEL_DIRS)
RESET_DROP = 20        # points: a fall this deep is a real 5h reset, anything smaller is a stale reading
def _load_accounts():
    """config_dir -> label from ~/claude-work/system/accounts/accounts.json (same list as pick_account.py). Returns (all, enabled_only):
    labels for every configured account (old log records may still mention a disabled one), panel rows only for enabled."""
    try:
        chain_home = os.environ.get("CHAIN_HOME") or os.path.join(SYSTEM_ROOT, "accounts")
        with open(os.environ.get("PICK_ACCOUNT_CONFIG") or os.path.join(chain_home, "accounts.json"), encoding="utf-8") as fh:
            accs = json.load(fh)["accounts"]
    except Exception:
        accs = [{"config_dir": ".claude-acc1", "label": "acc1 acc1"}, {"config_dir": ".claude", "label": "acc2 acc2"},
                {"config_dir": ".claude-acc3", "label": "acc3 acc3"}]
    return ({a["config_dir"]: a.get("label", a["config_dir"]) for a in accs},
            {a["config_dir"]: a.get("label", a["config_dir"]) for a in accs if a.get("enabled", True)})


ACCOUNT_LABELS, ACCOUNTS = _load_accounts()


def _load_aliases():
    """accounts.json -> "machine_aliases": {"laptop": {".claude": ".claude-acc1"}} — каталог конфига другой машины -> аккаунт хаба."""
    try:
        chain_home = os.environ.get("CHAIN_HOME") or os.path.join(SYSTEM_ROOT, "accounts")
        with open(os.environ.get("PICK_ACCOUNT_CONFIG") or os.path.join(chain_home, "accounts.json"), encoding="utf-8") as fh:
            return json.load(fh).get("machine_aliases") or {}
    except Exception:
        return {}


ACCOUNT_ALIASES = _load_aliases()
COLORS = ["#2f7bd4", "#d2691e", "#2e9e6b", "#a4439b", "#c0392b", "#7d7d2a", "#1f9bb5", "#8e5cd9"]
BG = "#f7f7f5"


def read_log(path, since):
    """Records newer than `since`, oldest first. A truncated last line (the
    statusLine hook may be mid-write) is skipped, not fatal. Окно глубже 12 ч — читаем и `<имя>_archive.jsonl`
    (statusline.py складывает туда строки, отрезанные при ротации по 5 МБ)."""
    out = []
    paths = [path]
    if since < datetime.now(since.tzinfo) - timedelta(hours=12):
        arch = str(path).replace(".jsonl", "_archive.jsonl")
        if os.path.exists(arch):
            paths.insert(0, arch)
    for pth in paths:
      try:
        with open(pth, encoding="utf-8", errors="replace") as fh:
            if pth.endswith("_archive.jsonl"):
                _seek_since(fh, since - timedelta(days=1))
            for line in fh:
                try:
                    d = json.loads(line)
                    ts = datetime.fromisoformat(d["ts"].replace("Z", "+00:00"))
                except Exception:
                    continue
                if ts >= since:
                    # naive local: matplotlib.dates renders aware datetimes in
                    # rcParams["timezone"] (UTC), and the axis would disagree with the clock
                    d["_ts"] = ts.astimezone().replace(tzinfo=None)
                    out.append(d)
      except FileNotFoundError:
        continue
    out.sort(key=lambda d: d["_ts"])
    return out


def _seek_since(fh, since):
    """Архив дописывается по времени и растёт без предела: двоичным поиском по байтам встаём перед первой строкой не старше since."""
    lo, hi = 0, os.fstat(fh.fileno()).st_size
    raw = fh.buffer
    while hi - lo > 1_000_000:
        mid = (lo + hi) // 2
        raw.seek(mid)
        raw.readline()
        try:
            ts = datetime.fromisoformat(json.loads(raw.readline())["ts"].replace("Z", "+00:00"))
        except Exception:
            hi = mid
            continue
        if ts < since:
            lo = mid
        else:
            hi = mid
    fh.seek(0)
    raw.seek(lo)
    if lo:
        raw.readline()
    fh.seek(raw.tell())


def active_records(rows):
    """Drop the statusLine refreshes that cost nothing.

    The hook writes a line on its own refresh timer and several times per turn,
    repeating the previous cost and token counts. Keeping them paints a plateau
    for an idle agent and, worse, makes a running token sum count the same
    request again and again. A record counts as real when the session's
    cost_usd moved past the last kept one.

    Tried also keeping a record when ctx_pct/five_hour_pct moved without a
    cost bump (to stop a genuine jump landing on a not-yet-billed record from
    being dropped) — reverted (user, 2026-09-17): ctx_pct ticks in +1 steps
    on almost every hook firing, sub-second apart, well before cost_usd
    catches up. Keeping those as separate points gave 1-5s gaps between kept
    records, and (Δpct)/(Δt in minutes) over a gap that small produced
    %/min spikes up to ~64 — the derivative bars this dedup feeds into went
    from occasionally-smeared to spiky nonsense. Cost-only stays the dedup key."""
    out, last_cost = [], None
    for d in rows:
        c = d.get("cost_usd")
        if c is None:
            continue
        if last_cost is None or c > last_cost + 1e-9:
            out.append(d)
            last_cost = c
    return out


def agent_names():
    """session_id -> agent name, and the set of session ids currently alive.

    The name lives in the parent process (`claude -n day-1`), while
    CLAUDE_CODE_SESSION_ID is exported only to its children (the tool shells) —
    so neither process alone carries both halves. Walk /proc once, build
    pid -> (ppid, name, sid), then hand every sid up the ancestor chain to the
    nearest named claude. Best effort: a finished agent has no process left, and
    the caller falls back to a short session id.

    A sid counts as "alive" only if the ancestor walk actually reaches a
    still-running NAMED `claude -n <X>` process — not merely any process that
    happens to carry the env var. A background daemon the agent itself
    launched (colab keep-alive, an ssh tunnel, …) inherits the same
    CLAUDE_CODE_SESSION_ID and can easily outlive the agent, reparented to
    init (ppid 1) once its parent is gone — trusting the env var alone kept
    a killed agent (`day-4`, 2026-09-16) "alive" on the chart forever via its
    orphaned `colab keep-alive` children. Requiring a live named ancestor is
    the liveness signal a killed tmux session actually loses, before its old
    records age out of the log window."""
    procs = {}
    direct = {}
    live = set()
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return {}, set()
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                stat = fh.read().decode("utf-8", "replace")
            ppid = int(stat[stat.rindex(")") + 2:].split()[1])
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = fh.read().decode("utf-8", "replace").split("\0")
            name = None
            if any(a == "claude" or a.endswith("/claude") for a in argv[:4]):
                for i, a in enumerate(argv):
                    if a == "-n" and i + 1 < len(argv):
                        name = argv[i + 1]
                        break
            sid = None
            try:
                with open(f"/proc/{pid}/environ", "rb") as fh:
                    env = fh.read().decode("utf-8", "replace").split("\0")
                sid = next((e.split("=", 1)[1] for e in env if e.startswith("CLAUDE_CODE_SESSION_ID=")), None)
            except OSError:
                pass
            procs[int(pid)] = (ppid, name, sid)
            if name:
                # The agent itself holds its session tasks dir open
                # (/tmp/claude-<uid>/<slug>/<session_id>/tasks) — this resolves an
                # agent that has no tool shell alive at the moment of the scan.
                try:
                    for fd in os.listdir(f"/proc/{pid}/fd"):
                        m = SID_IN_PATH.search(os.readlink(f"/proc/{pid}/fd/{fd}"))
                        if m:
                            direct[m.group(1)] = name
                            live.add(m.group(1))     # the agent's own sid: its process still exists
                            break
                except OSError:
                    pass
        except (OSError, ValueError, IndexError, UnicodeDecodeError):
            continue

    names = dict(direct)
    for pid, (_, _, sid) in procs.items():
        if not sid:
            continue
        cur, hops = pid, 0
        while cur in procs and hops < 12:          # bounded: never loop on a broken chain
            ppid, name, _ = procs[cur]
            if name:
                names.setdefault(sid, name)
                live.add(sid)   # ancestor chain reaches a still-running NAMED claude process — genuinely alive
                break
            cur, hops = ppid, hops + 1
    return names, live


def resolve_names():
    """Live mapping merged with an on-disk cache.

    The scan above only sees a session id while that agent happens to have a
    child process running (it is exported to tool shells, not to the agent
    itself), so an agent that is thinking rather than running a tool drops out
    of the mapping and its legend entry would flip back to a raw id between
    frames. Remembering every pair we ever resolved keeps the label stable for
    the life of the log — and a stale entry is harmless, session ids are unique."""
    cached = {}
    try:
        with open(NAMES_CACHE, encoding="utf-8") as fh:
            cached = json.load(fh)
    except (OSError, ValueError):
        pass
    live_names, live_sids = agent_names()
    merged = {**cached, **live_names}
    if merged != cached:
        try:
            os.makedirs(os.path.dirname(NAMES_CACHE), exist_ok=True)
            tmp = NAMES_CACHE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(merged, fh, indent=1, sort_keys=True)
            os.replace(tmp, NAMES_CACHE)
        except OSError:
            pass
    return merged, live_sids


def ctx_tokens(d):
    return int(d.get("input_tokens") or 0) + int(d.get("cache_read_tokens") or 0) + int(d.get("cache_creation_tokens") or 0)


def event_tokens(d):
    return ctx_tokens(d) + int(d.get("output_tokens") or 0)


def fmt_tokens(v, _pos=None):
    v = float(v)
    for lim, suf, div in ((1e9, "B", 1e9), (1e6, "M", 1e6), (1e3, "k", 1e3)):
        if abs(v) >= lim:
            return f"{v / div:.1f}{suf}".replace(".0", "")
    return f"{v:.0f}"


def marker_size(n):
    """Dot size that stays readable whether a series has 20 points or 400."""
    return 5.0 if n <= 60 else (3.6 if n <= 200 else 2.6)


BURST_GAP_SEC = 30  # samples closer together than this are one hook burst, see collapse_bursts


def collapse_bursts(pts):
    """One statusLine-triggering event fires the hook several times a few
    seconds apart (each write nudging cost_usd by a rounding epsilon, so
    active_records keeps all of them) — then goes quiet for minutes until the
    next one. Feeding that straight into derivative_bars means neighbors that
    are seconds apart sit right next to neighbors that are 30 minutes apart:
    a real 1-point step landing inside a burst divides by a near-zero dt and
    explodes into a spike. Collapse each burst (consecutive points under
    BURST_GAP_SEC apart) down to its last sample — the value a burst settles
    on — so what's left is one point per real event.

    Each merged group is also capped to BURST_GAP_SEC of TOTAL span, not just
    a bounded gap to its immediate predecessor — otherwise a genuinely busy
    agent that never goes quiet for BURST_GAP_SEC (a brand-new worker-14,
    2026-09-17: every record landed within 30s of the last one for its whole
    ~7-minute life so far) chains every single point into ONE group, and the
    real 4%->10% climb collapses to a single flat value — the exact opposite
    of what collapsing was for: real progress disappearing, not noise."""
    if not pts:
        return pts
    out = [pts[0]]
    group_start = pts[0][0]
    for t, v in pts[1:]:
        if (t - out[-1][0]).total_seconds() < BURST_GAP_SEC and (t - group_start).total_seconds() < BURST_GAP_SEC:
            out[-1] = (t, v)
        else:
            out.append((t, v))
            group_start = t
    return out


def derivative_bars(pts):
    """Central-difference derivative at every point: (f(h+1) - f(h-1)) / 2h,
    generalized to unevenly-spaced samples as (v[i+1]-v[i-1]) / (t[i+1]-t[i-1]
    in minutes) — smoother than the raw slope between two consecutive points
    (one noisy sample no longer swings the bar on its own, since it's averaged
    against its neighbor on both sides). The two endpoints have only one
    neighbor each, so they fall back to the one-sided forward/backward
    difference. The bar's WIDTH is drawn narrower than the full 2h span the
    rate is computed over — the real transition it represents is only the
    nearer of the two adjacent gaps (t[i]-t[i-1] or t[i+1]-t[i]), the wider
    central window is just the smoothing baseline for the height, not
    something that actually happened over its whole span. Returns (xs,
    widths_days, heights) for ax.bar, one bar centered on each sample's own
    timestamp."""
    n = len(pts)
    if n < 2:
        return [], [], []
    xs, ws, hs = [], [], []
    for i in range(n):
        if 0 < i < n - 1:
            t0, v0 = pts[i - 1]
            t1, v1 = pts[i + 1]
            w = min(pts[i][0] - t0, t1 - pts[i][0])
        elif i == 0:
            t0, v0 = pts[i]
            t1, v1 = pts[i + 1]
            w = t1 - t0
        else:
            t0, v0 = pts[i - 1]
            t1, v1 = pts[i]
            w = t1 - t0
        dt_h = (t1 - t0).total_seconds() / 3600
        if dt_h <= 0:
            continue
        xs.append(pts[i][0])
        ws.append(w.total_seconds() / 86400 / 2)  # bar width in matplotlib date units (days), halved
        hs.append((v1 - v0) / dt_h)
    return xs, ws, hs


def symlog_even_ticks(ax, n=6):
    """symlog visually compresses whatever falls past linthresh — ticks chosen
    evenly in VALUE (MaxNLocator) bunch up together wherever the log part kicks
    in and leave a big gap near the origin (seen live: 320/240/160/80 crammed at
    the top, 0 stranded far below). Space ticks evenly in the axis's own
    TRANSFORMED coordinate instead — that's the coordinate the scale actually
    draws in, so ticks spaced evenly there land roughly evenly across the
    visible height, linear part and log part alike.
    Rounding used to always snap to the nearest integer, which silently
    dropped small rates (7д moves ~0.1%/ч — round() collapsed every such tick
    to 0, negative or positive alike, hiding a real slow drift). Round to 2
    decimals below 1 in magnitude, 1 decimal below 10, integer above that —
    keeps the big ticks clean while still showing a signed ~0.1 near the
    origin."""
    ax.autoscale_view()
    lo, hi = ax.get_ylim()
    transform = ax.yaxis.get_transform()
    lo_t, hi_t = transform.transform(np.array([lo, hi]))
    ticks = transform.inverted().transform(np.linspace(lo_t, hi_t, n))
    def snap(t):
        a = abs(t)
        return round(t, 2) if a < 1 else round(t, 1) if a < 10 else round(t)
    ax.yaxis.set_major_locator(mticker.FixedLocator(sorted(set(snap(t) for t in ticks))))


def rate_tick_fmt(v, _p):
    """Companion to symlog_even_ticks' snap(): same precision-by-magnitude so
    a tick at 0.1 doesn't get printed as '0'."""
    a = abs(v)
    if a < 1:
        return f"{v:.2f}"
    if a < 10:
        return f"{v:.1f}"
    return f"{v:.0f}"


def declutter_bar_widths(series):
    """Several agents' derivative bars share one axis — a wide bar from one agent
    can visually swallow a neighboring agent's bar drawn right next to it in time,
    even though each bar's own width was already sized to ITS OWN nearest sample.
    Cap every bar's width to 80% of the distance to its nearest neighboring bar
    CENTER across every series on the axis (not just its own), so no two bars
    ever overlap or touch — the 20% held back is a visible gap between
    neighbors. `series` is a list of
    (xs, ws) pairs (matching derivative_bars' output shapes); returns a new list
    of width-lists in the same shape, xs and hs untouched."""
    merged = sorted((t, si, i) for si, (xs, _) in enumerate(series) for i, t in enumerate(xs))
    cap = {}
    for k, (t, si, i) in enumerate(merged):
        gaps = []
        if k > 0:
            gaps.append((t - merged[k - 1][0]).total_seconds())
        if k < len(merged) - 1:
            gaps.append((merged[k + 1][0] - t).total_seconds())
        if gaps:
            cap[(si, i)] = min(gaps) * 0.8 / 86400  # 20% gap held back so neighbors don't touch
    return [[min(w, cap[(si, i)]) if (si, i) in cap else w for i, w in enumerate(ws)]
            for si, (_, ws) in enumerate(series)]


RATE_EMA_HALFLIFE_MIN = 5.0  # tune-as-we-go, per user request 2026-09-18 (was 10.0, more responsive)


def rate_ema(xs, hs, half_life_min=RATE_EMA_HALFLIFE_MIN):
    """Zero-phase smoothing of the derivative bars: a time-weighted EMA (weight
    decays by real Δt via a half-life, not by sample count — samples arrive in
    bursts with minutes of silence between them, so a fixed per-step alpha would
    barely move during a burst and then lurch on the first point after a gap),
    run once forward and once backward and averaged — a plain forward-only EMA
    lags a moving signal by roughly one half-life, which visibly offsets the
    dashed line from the bars it's supposed to summarize; averaging the two
    passes cancels that lag out (a cheap stand-in for filtfilt)."""
    n = len(hs)
    if n == 0:
        return []
    def alpha(dt_min):
        return 1 - 0.5 ** (dt_min / half_life_min) if half_life_min > 0 else 1.0
    fwd = [hs[0]]
    for i in range(1, n):
        a = alpha((xs[i] - xs[i - 1]).total_seconds() / 60)
        fwd.append(fwd[-1] + a * (hs[i] - fwd[-1]))
    bwd = [None] * n
    bwd[-1] = hs[-1]
    for i in range(n - 2, -1, -1):
        a = alpha((xs[i + 1] - xs[i]).total_seconds() / 60)
        bwd[i] = bwd[i + 1] + a * (hs[i] - bwd[i + 1])
    return [(f + b) / 2 for f, b in zip(fwd, bwd)]


def split_resets(pts, resets=()):
    """Split pts into segments at every real window reset (a drop of at least
    RESET_DROP — the same threshold the caller already used to confirm it's a
    real reset, not a stale idle-session reading, before keeping the point at
    all). Bars/EMA must never be computed ACROSS that boundary: the line
    legitimately shows the drop (e.g. 73% -> 0%) because that's what actually
    happened, but a derivative computed over it divides a -70pp change by a
    few minutes and produces a meaningless, huge negative spike that has
    nothing to do with real usage — the reset itself isn't a rate."""
    if not pts:
        return []
    segs = [[pts[0]]]
    for prev, cur in zip(pts, pts[1:]):
        if cur[1] < prev[1] - RESET_DROP or (cur[0] in resets and cur[1] < prev[1]):
            segs.append([])
        segs[-1].append(cur)
    return segs


def bars_and_ema(pts, resets=()):
    """collapse_bursts + derivative_bars + rate_ema, run separately per
    reset-bounded segment (see split_resets) and concatenated — so neither the
    derivative bars nor the EMA line ever straddle a window reset."""
    all_xs, all_ws, all_hs, all_ema = [], [], [], []
    for seg in split_resets(pts, resets):
        if len(seg) < 2:
            continue
        xs, ws, hs = derivative_bars(collapse_bursts(seg))
        all_xs += xs
        all_ws += ws
        all_hs += hs
        all_ema += rate_ema(xs, hs)
    return all_xs, all_ws, all_hs, all_ema


def draw_agents(ax, records, names, live_sids):
    by_sess = {}
    for d in records:
        by_sess.setdefault(d.get("session_id"), []).append(d)
    # a killed agent's process is gone from /proc; drop it instead of leaving a
    # dead line on the chart until its records age out of the time window
    by_sess = {sid: rows for sid, rows in by_sess.items() if sid in live_sids}
    by_sess = {sid: active_records(rows) for sid, rows in by_sess.items()}
    # smoothed (EMA) rate right now, highest first — the same number the bars'
    # own dashed line ends on, not an average over the whole visible window,
    # so the legend order matches "who's fastest at this instant", which can
    # differ a lot from who's fastest ON AVERAGE (a burst early on inflates
    # the average long after the agent has slowed back down)
    bars_by_sid = {}
    for sid, rows in by_sess.items():
        pts = [(d["_ts"], float(d["ctx_pct"])) for d in rows if d.get("ctx_pct") is not None]
        xs, ws, hs = derivative_bars(collapse_bursts(pts))
        hs = [max(0.0, h) for h in hs]   # падение контекста (compact/сброс) — не «отрицательный рост»
        ema = rate_ema(xs, hs)
        bars_by_sid[sid] = (pts, xs, ws, hs, ema)
    order = sorted(by_sess.items(), key=lambda kv: (bars_by_sid[kv[0]][4] or [0])[-1], reverse=True)
    # two passes: first collect each entry's label fields, so every column can be
    # padded to its own longest value (table-like legend, monospace font below) —
    # the width isn't known until every row has been seen
    entries = []
    for i, (sid, rows) in enumerate(order):
        pts, bar_xs, bar_ws, bar_hs, ema = bars_by_sid[sid]
        if len(pts) < 2:
            continue
        quiet_min = (datetime.now() - pts[-1][0]).total_seconds() / 60
        # a still-alive process legitimately silent for an hour+ (fixer between
        # tasks, an agent mid-WAIT) must stay on the chart — only drop once its
        # own routine marked it done (journals/_sentinel/finished_<name>),
        # same marker ~/claude-work/system/infra/chain/reap_idle.py acts on; a bare time cutoff would hide
        # agents that are working, just quietly (see reap_idle.py's docstring)
        label = names.get(sid) or (sid or "?")[:8]
        if quiet_min >= DROP_MIN and is_finished(label):
            continue
        acct = ACCOUNT_LABELS.get(rows[-1].get("account"), rows[-1].get("account") or "?")
        entries.append({
            "color": COLORS[i % len(COLORS)],
            "pts": pts,
            "bar_xs": bar_xs, "bar_ws": bar_ws, "bar_hs": bar_hs, "ema": ema,
            "label": label,
            "model": rows[-1].get("model") or "?",
            "acct": acct.split()[0],
            "pct_l": "сейчас", "pct_n": f"{pts[-1][1]:.0f}", "pct_u": "%",
            "rate_n": f"~{(ema[-1] if ema else 0):.1f}",
            "rate_u": "%/ч",
            "cost": f"${rows[-1].get('cost_usd') or 0:.2f}",
            "alive": quiet_min < GAP_MIN,
            "quiet": "" if quiet_min < GAP_MIN else f"тихо {quiet_min:.0f} мин",
        })
    widths = {k: max((len(e[k]) for e in entries), default=0)
              for k in ("label", "model", "acct", "pct_l", "pct_n", "pct_u", "rate_n", "rate_u", "cost", "quiet")}
    # two right-side axes: a mirrored % scale (same as the left one — reading a
    # value near the right edge otherwise means dragging the eye all the way
    # back across a wide panel) PLUS the per-interval derivative (%/мин) as a
    # translucent bar between each pair of consecutive measurements, same
    # color as that agent's line. Both are twinx()'d, so the derivative axis's
    # spine is pushed outward to not overlap the mirrored-% one. A twinx sits
    # ON TOP by default and would hide the lines underneath it, so draw the
    # bars first and then push ax above both twins (see below).
    ax_pct = ax.twinx()
    ax_rate = ax.twinx()
    ax_rate.spines["right"].set_position(("outward", 40))
    declut_ws = declutter_bar_widths([(e["bar_xs"], e["bar_ws"]) for e in entries])
    for e, ws in zip(entries, declut_ws):
        if e["bar_xs"]:
            ax_rate.bar(e["bar_xs"], e["bar_hs"], width=ws, color=e["color"], alpha=0.5, linewidth=0, zorder=1)
            ax_rate.plot(e["bar_xs"], e["ema"], color=e["color"], lw=1.2, ls="--", alpha=0.5, zorder=2)
    ax_rate.axhline(0, color="#00000022", lw=0.8, zorder=0)
    ax_rate.set_ylabel("%/ч между замерами")
    # symlog, not log: intervals can be flat (0) or a stale/backfilled point can
    # even read as negative — a plain log axis can't place either, symlog keeps
    # a small linear zone around 0 and goes logarithmic past linthresh in both
    # directions, which is what "log scale" means here for a signed rate
    ax_rate.set_yscale("symlog", linthresh=60.0)
    symlog_even_ticks(ax_rate)
    ax_rate.yaxis.set_major_formatter(mticker.FuncFormatter(rate_tick_fmt))
    ax.set_zorder(max(ax_pct.get_zorder(), ax_rate.get_zorder()) + 1)
    ax.patch.set_visible(False)
    for e in entries:
        # одна сплошная линия на агента, без особых стилей на паузах: пауза и так
        # видна по наклону, а хвост никуда не тянется — линия кончается на
        # последнем реальном замере
        # точки — это места реальных замеров: плоский участок с частыми точками
        # значит «агент работал, но контекст не рос», а без точек — просто пауза
        pts = e["pts"]
        # the number right-aligns and the unit left-aligns right after it, so "%"/"%/ч"
        # line up in their own column instead of drifting with the digit count
        e["pct"] = f"{e['pct_l']} {e['pct_n']:>{widths['pct_n']}}{e['pct_u']:<{widths['pct_u']}}"
        e["rate"] = f"{e['rate_n']:>{widths['rate_n']}}{e['rate_u']:<{widths['rate_u']}}"
        cols = ("label", "model", "acct", "pct", "rate", "cost", "quiet")
        w = {**widths, "pct": widths["pct_l"] + 1 + widths["pct_n"] + widths["pct_u"],
             "rate": widths["rate_n"] + widths["rate_u"]}
        label = " · ".join(f"{e[c]:<{w[c]}}" for c in cols if w[c]).rstrip()
        ax.plot([p[0] for p in pts], [p[1] for p in pts], color=e["color"], lw=1.6, alpha=0.9,
                marker="o", ms=marker_size(len(pts)), mew=0, label=label)
        # a dot marks where the data ends; hollow if the agent went quiet
        ax.plot([pts[-1][0]], [pts[-1][1]], "o", ms=5, color=e["color"], alpha=0.9,
                mfc=e["color"] if e["alive"] else BG, zorder=5)
    ax.set_title("Заполнение контекста агентов", fontsize=12, loc="left")
    ax.set_ylabel("% контекста (окно ≈ 1M токенов)")
    ax.set_ylim(bottom=0)
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _p: f"{v:.0f}%"))
    # ax_pct mirrors the left % scale exactly — no data of its own, just ticks
    ax_pct.set_ylim(ax.get_ylim())
    ax_pct.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _p: f"{v:.0f}%"))
    ax_pct.set_ylabel("")
    if ax.get_legend_handles_labels()[0]:
        # above the axes (this is the top panel — below has no room, ax2 sits there);
        # ncol=1 + mode="expand" stretches the legend to exactly the axes' width
        # without splitting rows into columns (which overlaps long entry text)
        n = len(ax.get_legend_handles_labels()[0])
        # monospace: the labels are hand-padded to fixed column widths above,
        # which only lines up visually in a font where every char is the same width
        ax.legend(fontsize=9, loc="lower left", bbox_to_anchor=(0.0, 1.12, 1.0, 0.045 * n),
                   ncol=1, mode="expand", borderaxespad=0, framealpha=0.9,
                   prop={"family": "monospace"})


def eta_100(now_pct, rate_per_h, last_ts, resets_at):
    """Linear forecast of when the limit hits 100%: ' · 100% ~HH:MM' (with weekday if not today),
    or a note that the window resets first / usage is not growing."""
    if rate_per_h <= 0.05:
        return " · не растёт"
    hit = last_ts + timedelta(hours=(100.0 - now_pct) / rate_per_h)
    if resets_at:
        reset_local = datetime.fromtimestamp(int(resets_at))
        if hit >= reset_local:
            return " · не дойдёт"
    days = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
    when = hit.strftime("%H:%M") if hit.date() == datetime.now().date() else f"{days[hit.weekday()]} {hit.strftime('%H:%M')}"
    return f" · 100%~{when}"


WEEK_HALFLIFE_MIN = 90.0    # недельный лимит ползёт шагами в 1%: сглаживаем на 1.5 ч (5ч — на 5 мин)
WEEK_BARS = []              # (подпись аккаунта, цвет, точки 7д) — для feeder (панель «расход недельного лимита»)


def week_bars_ema(pts):
    """Столбики производной + сглаженная скорость для недельной линии (как bars_and_ema, но с полураспадом WEEK_HALFLIFE_MIN),
    по сегментам между сбросами. Возвращает (xs, ws, hs, ema_zero_phase, rate_now), rate_now — ТОЛЬКО прямой проход EMA
    в последней точке (обратный проход на краю = шумный последний столбик): это «гладкая оценка» для прогноза."""
    xs_, ws_, hs_, em_, now = [], [], [], [], None
    if pts and (datetime.now() - pts[-1][0]).total_seconds() > 600:
        pts = list(pts) + [(datetime.now(), pts[-1][1])]   # аккаунт простаивает: значение не менялось до «сейчас» -> скорость затухает к 0, как на 5ч
    for seg in split_resets(pts):
        if len(seg) < 2:
            continue
        xs, ws, hs = derivative_bars(collapse_bursts(seg))
        if not xs:
            continue
        xs_ += xs; ws_ += ws; hs_ += hs
        em_ += rate_ema(xs, hs, WEEK_HALFLIFE_MIN)
        f = hs[0]
        for i in range(1, len(hs)):
            a = 1 - 0.5 ** ((xs[i] - xs[i - 1]).total_seconds() / 60 / WEEK_HALFLIFE_MIN)
            f += a * (hs[i] - f)
        now = f
    return xs_, ws_, hs_, em_, now


def draw_accounts(ax, records):
    WEEK_BARS.clear()
    # collected as (line, fields) and formatted into a table-like legend once
    # every row is known — same trick as draw_agents, see its comment
    legend_rows = []
    bar_series = []  # (color, 5h pts) — only the 5h window gets a derivative bar, not 7d
    max_pct = 0.0  # tracks the highest 5h/7d value plotted, for the adaptive y-scale below
    for i, (acct, title) in enumerate(ACCOUNTS.items()):
        per_sess = {}
        for d in records:
            if d.get("account") == acct:
                per_sess.setdefault(d.get("session_id"), []).append(d)
        rows = sorted((d for rs in per_sess.values() for d in active_records(rs)),
                      key=lambda d: d["_ts"])
        rows = [d for d in rows if d.get("five_hour_pct") is not None]
        if len(rows) < 2:
            continue
        # A sleeping session keeps reporting the percentage it last saw: dwatch-1
        # dozed off at 34% and still wrote 34% while this session already showed
        # 50% on the same account. Interleaved, that reads as a sawtooth of fake
        # resets. Usage inside a window only grows, so a value below the running
        # maximum is stale — unless it is a real reset, which arrives as a large
        # drop that the following records confirm.
        pts, peak, cur_ra, resets = [], None, None, set()
        for idx, d in enumerate(rows):
            v = float(d["five_hour_pct"])
            # Window identity by resets_at (fixer-15, 2026-09-25, acc2 "завис" на 19%: после реального сброса
            # в 04:00 новые 0..9% отбрасывались как «устаревшие», т.к. следующие 3 записи были от спящих
            # сессий с прежним 19% и проверка «сброс подтверждён» не проходила — линия стояла, пока новое окно
            # не переросло старый пик). resets_at на ≥1ч позже текущего = НОВОЕ окно, принимаем сразу;
            # на ≥1ч раньше = запись спящей сессии из старого окна, пропускаем.
            ra = d.get("five_hour_resets_at")
            ra = float(ra) if ra else None
            if ra is not None and cur_ra is not None:
                if ra >= cur_ra + 3600:
                    peak, cur_ra = v, ra
                    if pts:  # сброс — вертикальный обрыв в момент нового окна, а не наклон между записями
                        pts.append((d["_ts"], pts[-1][1]))
                        resets.add(d["_ts"])
                    pts.append((d["_ts"], v))
                    continue
                if ra <= cur_ra - 3600:
                    continue
            if ra is not None and (cur_ra is None or ra > cur_ra):
                cur_ra = ra
            if peak is not None and v < peak:
                nxt = [float(x["five_hour_pct"]) for x in rows[idx + 1:idx + 4]]
                real_reset = (peak - v) >= RESET_DROP and all(x <= v + RESET_DROP for x in nxt)
                if not real_reset:
                    continue                      # stale reading from an idle session
                peak = v
                if pts:
                    pts.append((d["_ts"], pts[-1][1]))
                    resets.add(d["_ts"])
            else:
                peak = v
            pts.append((d["_ts"], v))
        if len(pts) < 2:
            continue
        # start of the current window = the last DROP of the percentage. Using
        # five_hour_resets_at instead would be wrong: on a rolling window that
        # field moves as old usage ages out, without the limit being forgiven —
        # it shifted at 17:39 on acc1 while the percentage kept climbing.
        reset_i = 0
        for zi, (prev, cur_p) in enumerate(zip(pts, pts[1:]), start=1):
            if cur_p[1] < prev[1] - RESET_DROP or (cur_p[0] in resets and cur_p[1] < prev[1]):
                reset_i = zi
        cur = pts[reset_i:]  # по индексу, не по времени: «удерживающая» точка обрыва имеет то же время, что и первая точка нового окна
        hours = (cur[-1][0] - cur[0][0]).total_seconds() / 3600 if len(cur) > 1 else 0
        rate = (cur[-1][1] - cur[0][1]) / hours if hours > 0 else 0
        # when this window is forgiven, straight from the log's own resets_at
        left = ""
        ra = rows[-1].get("five_hour_resets_at")
        if ra:
            secs = int(ra) - int(time.time())
            left = (f"сброс {secs // 3600}ч{secs % 3600 // 60:02d}м"
                    if secs > 0 else "сброс наступил")
        color = COLORS[i]
        line, = ax.plot([p[0] for p in pts], [p[1] for p in pts], color=color, lw=1.6, alpha=0.9,
                         marker="o", ms=marker_size(len(pts)), mew=0)
        legend_rows.append((line, {
            "title": title, "period": "5ч", "pct_l": "сейчас", "pct_n": f"{pts[-1][1]:.0f}", "pct_u": "%",
            "rate_n": f"~{rate:.0f}", "rate_u": "%/ч", "left": left,
            "eta": eta_100(cur[-1][1], rate, cur[-1][0], ra).strip(" ·"),
        }))
        ax.plot([pts[-1][0]], [pts[-1][1]], "o", ms=5, color=color, alpha=0.9, zorder=5)
        bar_series.append((color, pts, resets))
        max_pct = max(max_pct, max(v for _, v in pts))

        # weekly limit of the same account: dashed, same colour. Same stale-reading
        # filter as above — a value under the running maximum is an idle session's
        # old snapshot unless it is a deep drop the following records confirm.
        wrows = [d for d in rows if d.get("seven_day_pct") is not None and d.get("seven_day_resets_at")]  # 0 без resets_at = rate_limits null, не реальный ноль
        wpts, wpeak = [], None
        for idx, d in enumerate(wrows):
            v = float(d["seven_day_pct"])
            if wpeak is not None and v < wpeak:
                nxt = [float(x["seven_day_pct"]) for x in wrows[idx + 1:idx + 4]]
                if not ((wpeak - v) >= RESET_DROP and all(x <= v + RESET_DROP for x in nxt)):
                    continue
            wpeak = v
            wpts.append((d["_ts"], v))
        if len(wpts) >= 2:
            whours = (wpts[-1][0] - wpts[0][0]).total_seconds() / 3600
            wrate = (wpts[-1][1] - wpts[0][1]) / whours if whours > 0 else 0
            WEEK_BARS.append((title, color, list(wpts)))
            _wsm = week_bars_ema(wpts)[4]
            if _wsm is not None:
                wrate = max(0.0, _wsm)   # прогноз — по сглаженной скорости, а не по среднему за всё окно
            wleft = ""
            wra = wrows[-1].get("seven_day_resets_at")
            if wra:
                secs = int(wra) - int(time.time())
                wleft = f"сброс {secs // 86400}д{secs % 86400 // 3600}ч" if secs > 0 else ""
            wline, = ax.plot([p[0] for p in wpts], [p[1] for p in wpts], color=color, lw=2.6, ls="--", alpha=0.9)
            legend_rows.append((wline, {
                "title": title, "period": "7д", "pct_l": "сейчас", "pct_n": f"{wpts[-1][1]:.0f}", "pct_u": "%",
                "rate_n": f"~{wrate:.1f}", "rate_u": "%/ч", "left": wleft,
                "eta": eta_100(wpts[-1][1], wrate, wpts[-1][0], wra).strip(" ·"),
            }))
            ax.plot([wpts[-1][0]], [wpts[-1][1]], "s", ms=4, color=color, alpha=0.9, zorder=5)
            max_pct = max(max_pct, max(v for _, v in wpts))
    # Colab compute-unit balance (~/claude-work/system/legacy-colab/infra/colab/colab_resources_poll.py -> results_cache/colab_resources.jsonl):
    # the purchased pack is 100 units; drawn INVERTED, as consumed % (100 - balance), like a limit; dotted grey
    t_min = min((d["_ts"] for d in records), default=None)
    upts, urate = [], 0.0
    try:
        with open(COLAB_RES_LOG, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    if "currentBalance" not in r:
                        continue
                    ts = datetime.fromisoformat(r["ts"]).astimezone().replace(tzinfo=None)
                except (ValueError, KeyError):
                    continue
                if t_min is None or ts >= t_min:
                    upts.append((ts, 100.0 - float(r["currentBalance"])))  # consumed, like the account limits
                    urate = float(r.get("consumptionRateHourly") or 0)
    except OSError:
        pass
    if upts:
        uline, = ax.plot([p[0] for p in upts], [p[1] for p in upts], color="#555555", lw=2.0, ls=":", alpha=0.95)
        ax.plot([upts[-1][0]], [upts[-1][1]], "D", ms=4, color="#555555", zorder=5)
        legend_rows.append((uline, {
            "title": "Colab units", "period": "потр.", "pct_l": "сейчас", "pct_n": f"{upts[-1][1]:.0f}", "pct_u": "%",
            "rate_n": f"~{urate:.1f}", "rate_u": "%/ч", "left": "", "eta": "",
        }))
        max_pct = max(max_pct, max(v for _, v in upts))
    # y-axis rule (user 2026-09-24): a limit at >=85% -> axis to 100% plus the 90% line; at >=80% -> axis to 90%
    top = 103.0 if max_pct >= 85 else 92.0 if max_pct >= 80 else min(92.0, max(10.0, math.ceil(max_pct * 1.2 / 5) * 5))
    if max_pct >= 85:
        ax.axhline(90, color="#c0392b", lw=1, ls="--", alpha=0.6)   # порог, на котором цепочка уходит в ожидание
        ax.text(0.998, 91, "90% — звено уходит в WAIT", transform=ax.get_yaxis_transform(),
                ha="right", va="bottom", fontsize=8, color="#c0392b", alpha=0.8)
    ax.set_title("Лимиты по аккаунтам: 5 ч — сплошная, 7 дней — пунктир, Colab (потрачено из 100 ед) — точки", fontsize=12, loc="left")
    ax.set_ylabel("% лимита")
    ax.set_xlabel("время")
    # адаптивная шкала (пользователь 2026-09-23): пока все лимиты далеко от 100%, фикс 0-105 сжимает
    # все линии в нижнюю пятую графика — растягиваем ось под текущий максимум с запасом; порог 90%
    # (см. axhline выше) сам уйдёт за пределы видимой области, пока реально далёк, это ожидаемо
    ax.set_ylim(0, top)
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _p: f"{v:.0f}%"))
    # same two-right-axes trick as draw_agents: a mirrored % scale plus the
    # per-interval derivative (%/мин) of the 5h window only — 7d moves too
    # slowly for a per-sample derivative to mean anything
    ax_pct = ax.twinx()
    ax_rate = ax.twinx()
    ax_rate.spines["right"].set_position(("outward", 40))
    bars = [bars_and_ema(pts, rs) for _, pts, rs in bar_series]
    declut_ws = declutter_bar_widths([(xs, ws) for xs, ws, _, _ in bars])
    for (color, _, _), (xs, _, hs, ema), ws in zip(bar_series, bars, declut_ws):
        if xs:
            ax_rate.bar(xs, hs, width=ws, color=color, alpha=0.5, linewidth=0, zorder=1)
            ax_rate.plot(xs, ema, color=color, lw=1.2, ls="--", alpha=0.5, zorder=2)
    ax_rate.axhline(0, color="#00000022", lw=0.8, zorder=0)
    ax_rate.set_ylabel("%/ч между замерами (5ч)")
    ax_rate.set_yscale("symlog", linthresh=60.0)
    symlog_even_ticks(ax_rate)
    ax_rate.yaxis.set_major_formatter(mticker.FuncFormatter(rate_tick_fmt))
    ax_pct.set_ylim(ax.get_ylim())
    ax_pct.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _p: f"{v:.0f}%"))
    ax_pct.set_ylabel("")
    ax.set_zorder(max(ax_pct.get_zorder(), ax_rate.get_zorder()) + 1)
    ax.patch.set_visible(False)
    if legend_rows:
        # every column padded to its own longest value — table-like, see draw_agents
        raw_cols = ("title", "period", "pct_l", "pct_n", "pct_u", "rate_n", "rate_u", "left", "eta")
        widths = {c: max((len(f[c]) for _, f in legend_rows), default=0) for c in raw_cols}
        for line, f in legend_rows:
            # number right-aligns, unit left-aligns right after — "%"/"%/ч" line up
            # in their own column instead of drifting with the digit count
            f["pct"] = f"{f['pct_l']} {f['pct_n']:>{widths['pct_n']}}{f['pct_u']:<{widths['pct_u']}}"
            f["rate"] = f"{f['rate_n']:>{widths['rate_n']}}{f['rate_u']:<{widths['rate_u']}}"
        cols = ("title", "period", "pct", "rate", "left", "eta")
        w = {**widths, "pct": widths["pct_l"] + 1 + widths["pct_n"] + widths["pct_u"],
             "rate": widths["rate_n"] + widths["rate_u"]}
        for line, f in legend_rows:
            line.set_label(" ·".join(f"{f[c]:<{w[c]}}" for c in cols if w[c]).rstrip())
        # above the axes, same as panel 1 — ncol=1 + mode="expand" stretches the
        # legend to exactly the axes' width without splitting rows into columns
        n = len(legend_rows)
        ax.legend(fontsize=7, loc="lower left", bbox_to_anchor=(0.0, 1.12, 1.0, 0.045 * n),
                   ncol=1, mode="expand", borderaxespad=0, framealpha=0.9,
                   prop={"family": "monospace"})


def load_all(hours, agent_hours):
    """Все данные панелей: (records, agent_records, names, live_sids, now) или None, если записей нет. Общая для PNG (main) и Grafana
    (feeder.py): записи основного лога + других проектов + side-файлов машин без общей ФС (usage_log_<метка>.jsonl, напр. ноутбук laptop)."""
    since = datetime.now(timezone.utc) - timedelta(hours=max(hours, agent_hours))
    records = read_logs(since)
    # Roles on a separate machine (e.g. laptop, ARCHITECTURE_CURRENT.md/LAPTOP_ROUTINE.md — no shared FS with
    # the hub) push their own usage_log.jsonl lines here over SSH; merge any such side-files in so they show
    # up on the same picture instead of needing a second plot.
    side_sids = {}  # session_id -> role label, for sessions that came from a side-file
    for side_path in sorted(glob.glob(os.path.join(REPO_ROOT, ".claude", "usage_log_*.jsonl"))):
        if side_path.endswith("_archive.jsonl"):
            continue   # архивы ротации — не машины: их читает read_log сам при глубоком окне (fixer-13: 504 МБ на каждый пересчёт)
        side_label = os.path.basename(side_path)[len("usage_log_"):-len(".jsonl")]
        side_recs = read_log(side_path, since)
        alias = ACCOUNT_ALIASES.get(side_label) or {}   # на ноуте каталог «.claude» может быть ДРУГИМ аккаунтом, чем «.claude» хаба
        for d in side_recs:
            if d.get("account") in alias:
                d["account"] = alias[d["account"]]
        for d in side_recs:
            side_sids[d.get("session_id")] = side_label
        records.extend(side_recs)
    records.sort(key=lambda d: d["_ts"])
    if not records:
        print(f"agents_plot: нет записей за последние {max(hours, agent_hours)} ч в {LOG_PATH}")
        return None
    now = datetime.now()
    agent_records = [d for d in records if d["_ts"] >= now - timedelta(hours=agent_hours)]
    names, live_sids = resolve_names()
    # A side-file role runs on another machine: its process is never in this host's /proc, so
    # the scan above cannot vouch for it. Judge it by its own records instead — alive while its
    # last record is fresher than DROP_MIN and its routine has not written finished_<label>
    # (same marker draw_agents/reap_idle.py use). Named after the side-file so that marker matches.
    # Display name/number: the role's own sid file (journals/_sentinel/sid_<role>-<name>.txt,
    # e.g. sid_worker-laptop-worker-1.txt -> "laptop-worker-1"; the leading role prefix is dropped) when its content is
    # this session id, else just the side-file label. Marker: finished_<stem> (the stem as written
    # in the sentinel dir, e.g. finished_worker-laptop-worker-1) or finished_<name>.
    sid_stems = {}
    # Several files may hold the same sid (a role's routine rewrites its generic sid_laptop-laptop.txt
    # with whichever session ran last, while sid_laptop-laptop-1.txt is the numbered one): the longest,
    # i.e. most specific, name wins.
    for sp in sorted((f for d in SENTINEL_DIRS for f in glob.glob(os.path.join(d, "sid_*.txt"))), key=len):
        try:
            with open(sp, encoding="utf-8") as fh:
                sid_stems[fh.read().strip()] = os.path.basename(sp)[len("sid_"):-len(".txt")]
        except OSError:
            pass
    last_ts, rec_names = {}, {}
    for d in agent_records:
        if d.get("session_id") in side_sids:
            last_ts[d["session_id"]] = d["_ts"]
            if d.get("name"):
                rec_names[d["session_id"]] = d["name"]
    live_sids = set(live_sids)
    for sid, ts in last_ts.items():
        role = side_sids[sid]
        stem = sid_stems.get(sid)
        name = (stem.split("-", 1)[1] if stem and stem.split("-", 1)[0] in ("worker", "watcher", "dispatcher", "fixer", "meta", "agent") else stem) or rec_names.get(sid) or f"{role}-{sid[:4]}"  # нет sid-файла (ноутбук их не синкает): метка + 4 симв. sid, иначе все сессии «laptop»
        names[sid] = name
        # no sid file for this session = the un-numbered original: its marker is finished_<role>-<role>
        markers = {name, stem} if stem else {name, f"{role}-{role}"}
        finished = any(is_finished(m) for m in markers)
        if (now - ts).total_seconds() / 60 < DROP_MIN and not finished:
            live_sids.add(sid)
    return records, agent_records, names, live_sids, now


def render(hours, out_path, agent_hours=None):
    # two different windows: the accounts/limits panel moves slowly (5h/7d
    # limits), a wide window (default 6h) is legible there — but the agents
    # panel's context fill is per-session and most agents live under 2h
    # (median session ~75 min in a day's log, see this session's discussion),
    # so the same wide window mostly shows empty space before an agent existed.
    # sharex is OFF (was on) so each panel can zoom to its own window.
    if agent_hours is None:
        agent_hours = hours
    since = datetime.now(timezone.utc) - timedelta(hours=max(hours, agent_hours))
    got = load_all(hours, agent_hours)
    if got is None:
        return 1
    records, agent_records, names, live_sids, now = got
    plt.rcParams.update({"font.size": 10})
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(8.58, 11), sharex=False, facecolor=BG)
    for ax in (ax1, ax2):
        ax.set_facecolor(BG)
        ax.grid(alpha=0.25, lw=0.6)
        ax.yaxis.set_major_formatter(mticker.FuncFormatter(fmt_tokens))
        ax.spines["top"].set_visible(False)
    # both panels' own draw_* functions build their own mirrored-%-plus-%/мин
    # right axes now (see draw_agents/draw_accounts) — no render()-level
    # labelright mirroring needed here anymore.
    draw_agents(ax1, agent_records, names, live_sids)
    draw_accounts(ax2, records)
    # adaptive window (user, 2026-09-22): the configured hours are a MAXIMUM — if the log holds less
    # data than that, zoom to what exists instead of leaving the left part of the panel empty
    def _left(recs, h):
        full = now - timedelta(hours=h)
        if not recs:
            return full
        first = min(d["_ts"] for d in recs)
        pad = max((now - first) * 0.02, timedelta(minutes=1))
        return min(max(full, first - pad), now - timedelta(minutes=10))
    ax1.set_xlim(_left(agent_records, agent_hours), now)
    ax2.set_xlim(_left(records, hours), now)
    for ax in (ax1, ax2):
        # больше не sharex — каждая панель подписывает свою ось сама
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
        ax.tick_params(axis="x", labelbottom=True)
    fig.suptitle(f"Агенты и лимиты · обновлено {datetime.now().strftime('%H:%M:%S')} · "
                 f"окно: агенты ≤{agent_hours:g}ч, лимиты ≤{hours:g}ч (по данным)",
                 fontsize=13, x=0.01, ha="left")
    # legends now sit outside the axes (bbox_to_anchor, see draw_agents/draw_accounts):
    # ax1's legend lives in the top margin, ax2's in the hspace gap above ax2, so they
    # don't collide with each other's plot. tight_layout doesn't know to leave
    # room for them and squeezes the axes trying to fit everything in the original
    # canvas — fixed margins reserve the space, bbox_inches="tight" trims the rest.
    # Adaptive height (fixer-14, 2026-09-24): a fixed top/bottom margin only had room
    # for ~5-6 legend rows — with 7-8 agents (or accounts) live at once, the legend's
    # top edge pushed past fig.suptitle above. Axes created via plt.subplots() share a
    # GridSpec, so twinx() axes (ax_pct/ax_rate in draw_agents/draw_accounts) track the
    # parent's subplotspec and reposition correctly even though they were created
    # before this resize — safe to grow the figure and margins here, after both panels
    # (and their legends) already exist.
    # bbox_to_anchor's own height term (0.045*n, see draw_agents/draw_accounts) does NOT
    # actually control the legend's rendered size — mode="expand" only stretches WIDTH,
    # never height, so the legend's true height is whatever matplotlib's own font-based
    # row layout produces. That's font-absolute (inches), not axes-relative, so it has to
    # be measured after a draw rather than predicted from n and an assumed row height.
    fig.canvas.draw()

    def _legend_height_in(ax):
        leg = ax.get_legend()
        if not leg:
            return 0.0
        bb = leg.get_window_extent().transformed(fig.dpi_scale_trans.inverted())
        return bb.height

    leg1_h_in = _legend_height_in(ax1)
    leg2_h_in = _legend_height_in(ax2)
    AXES_H_IN = 2.8          # fixed plot-area height per panel, inches — unaffected by row count
    GAP_FRAC = 0.12          # bbox_to_anchor anchor sits 0.12 axis-heights above the axes top (see draw_*) — clears ax.set_title(loc="left") which sits just above the axes spine
    TITLE_MARGIN_IN = 0.4    # room for fig.suptitle above ax1's legend
    LABEL_GAP_IN = 0.35      # room for ax1's own x-tick labels, below its axis, before ax2's legend starts
    BOTTOM_MARGIN_IN = 0.88  # room for ax2's x-tick labels + x-label (unchanged from the old fixed bottom=0.08*11)
    top_margin_in = TITLE_MARGIN_IN + GAP_FRAC * AXES_H_IN + leg1_h_in
    gap_margin_in = LABEL_GAP_IN + GAP_FRAC * AXES_H_IN + leg2_h_in + 0.15
    fig_h = top_margin_in + AXES_H_IN + gap_margin_in + AXES_H_IN + BOTTOM_MARGIN_IN
    fig.set_size_inches(8.58, fig_h)
    fig.subplots_adjust(left=0.1, right=0.97, top=(fig_h - top_margin_in) / fig_h,
                         bottom=BOTTOM_MARGIN_IN / fig_h, hspace=gap_margin_in / AXES_H_IN)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp = out_path + ".tmp.png"          # atomic: a viewer never sees a half-written file
    # legends now live outside the axes (bbox_to_anchor) — bbox_inches="tight"
    # re-crops the canvas to include them instead of clipping at the old axes edge
    fig.savefig(tmp, dpi=130, facecolor=BG, bbox_inches="tight")
    plt.close(fig)
    os.replace(tmp, out_path)
    print(f"agents_plot: {len(records)} записей, {len({r.get('session_id') for r in records})} сессий -> {out_path}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=6.0, help="окно панели лимитов (по умолчанию 6 ч)")
    ap.add_argument("--agent-hours", type=float, default=3.0, help="окно панели агентов (по умолчанию 3 ч)")
    ap.add_argument("--out", default=OUT_PATH)
    a = ap.parse_args()
    return render(a.hours, a.out, agent_hours=a.agent_hours)


if __name__ == "__main__":
    sys.exit(main())
