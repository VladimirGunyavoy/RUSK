#!/usr/bin/env python3
"""Rerenders a PNG of the 5-hour rate-limit usage (and token composition per
statusLine event) from .claude/usage_log.jsonl once a minute. Run it, leave it
running, open the PNG in a viewer that auto-refreshes (VS Code, IrfanView, etc).

Usage: py -3 ~/claude-work/system/infra/plots/token_usage_plot.py
       py -3 ~/claude-work/system/infra/plots/token_usage_plot.py --once
       py -3 ~/claude-work/system/infra/plots/token_usage_plot.py --once --session <id|8-hex-prefix>

Which session gets rendered is resolved in this order (see resolve_session):
  1. --session <id> CLI arg (explicit override)
  2. TOKEN_PLOT_SESSION env var (explicit override)
  3. the session_id of the last ACTIVE record in the log window (one whose
     cost/tokens moved vs that session's previous line - idle statusLine
     refreshes of another open agent don't count), else the last record
The per-agent series (context %, $ cost, per-category tokens) are filtered to
that one session. The account-wide rate limits (five_hour_pct / seven_day_pct)
are filtered by ACCOUNT, not by session — every session of the same account
draws them down, so they come from that account's records inside the selected
session's time span.
"""
import json
import logging
import os
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np

# font.family below leads with "Segoe UI" (Windows) for machines that have it,
# falling back to "DejaVu Sans" elsewhere - matplotlib itself resolves that
# fallback correctly, but re-logs a "findfont: Font family 'Segoe UI' not
# found" WARNING on every text artist of every render on any machine without
# it (confirmed live on the hub, night-chain 2026-09-11: dozens of lines per
# render, every INTERVAL_SEC tick, forever, in the watch loop). Cosmetic
# only - the fallback renders fine - but pure noise on Linux.
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)

SYSTEM_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # ~/claude-work/system
REPO_ROOT = os.path.abspath(os.environ.get("CHAIN_PROJECT") or os.getcwd())  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
LOG_PATH = os.path.join(REPO_ROOT, ".claude", "usage_log.jsonl")
LOGS_ROOT = os.path.join(REPO_ROOT, ".claude", "logs")
OUT_PATH = os.path.join(REPO_ROOT, ".claude", "usage_plot.png")
OUT_PATH2 = os.path.join(REPO_ROOT, ".claude", "usage_plot_categories.png")
INTERVAL_SEC = 60
# Safety lookback bound only — the actual window start is adaptive (see
# _trim_to_current_context_epoch): it snaps to the current agent's own
# session boundary so the whole displayed window belongs to one session.
# This just bounds how far back load_records scans to find it. Needs to
# stay generous: a single uncompacted conversation can easily run longer
# than a few hours, and if it has, that whole span IS the current epoch —
# a short bound here would truncate it and misreport how long the agent's
# been at it.
HISTORY_HOURS = 24
# Step-axis fits use x in hundreds of calls, not single calls — the fitted
# coefficients then come out already scaled to a normal, readable "per 100
# calls" range on their own, instead of needing every rate/accel display to
# separately multiply by 100 after the fact.
STEP_SCALE = 100.0
MSK = timezone(timedelta(hours=3))

COLOR_BG = "#f8fafc"
COLOR_PANEL = "#ffffff"
COLOR_GRID = "#e2e8f0"
COLOR_TEXT = "#1e293b"
COLOR_MUTED = "#64748b"
# Rate limits (5h primary / 7d secondary) use a related blue-gray pair. 5h is bright
# blue (primary concern); 7d is muted slate (background/secondary). This relationship
# is clear enough that they read as a limit pair, yet distinct enough to trace separately.
COLOR_5H = "#2563eb"              # bright blue, primary 5-hour limit
COLOR_7D = "#94a3b8"              # muted gray, secondary 7-day limit
# The three saturated DATA colors on the cumulative panel, fixed by the user:
#   5h = blue, CTX (agent context) = "малиновый"/crimson, COST ($) = orange.
# Everything else on that panel (7d, the 80/95% threshold lines, overage,
# reset marker) must stay visually subordinate so none of it competes with
# or merges into those three. (Sonnet pass: tune WARN/DANGER/OVERAGE so they
# recede — currently amber collides with COST orange and red with CTX crimson.)
COLOR_WARN = "#f59e0b"            # amber (80% threshold line)
COLOR_DANGER = "#ef4444"          # red (95% threshold line)
COLOR_RESET = "#10b981"           # green (window reset marker)
COLOR_COST = "#d97706"           # orange ($ series, right axis)
COLOR_CTX = "#db2777"            # crimson/"малиновый" (agent context %, left axis)
COLOR_OVERAGE = "#ef4444"         # red (cumulative spend past 5h limit; same as danger)

# Categorical slots (dataviz skill palette, light mode, fixed order — never
# remapped per-render even if a category's magnitude ranking changes). Slot 4
# is violet, not the palette's default yellow: the skill's own docs flag
# yellow-beside-orange as the one pair that fails the all-pairs separation
# floor (normal-vision dE 13.7), which is exactly cache-write + output here.
# blue/orange/aqua/violet validated clean (worst pair dE 9.2 CVD / 16.3
# normal-vision) per the dataviz skill's all-pairs separation check.
COLOR_CACHE_READ = "#2a78d6"      # slot 1 blue
COLOR_CACHE_CREATE = "#eb6834"    # slot 2 orange
COLOR_INPUT = "#1baf7a"           # slot 3 aqua
COLOR_OUTPUT = "#4a3aa7"          # slot 7 violet (swapped in for yellow)
TOKEN_STACK = (
    ("cache_read_tokens", COLOR_CACHE_READ, "кэш (чтение)"),
    ("cache_creation_tokens", COLOR_CACHE_CREATE, "кэш (запись)"),
    ("input_tokens", COLOR_INPUT, "input"),
    ("output_tokens", COLOR_OUTPUT, "output"),
)

# List price per million tokens (Anthropic API rates; see docs/en/costs and
# shared/prompt-caching.md's Economics section for the cache multipliers).
PRICE_PER_MTOK = {
    "Sonnet 5": {
        "input_tokens": 2.00,
        "output_tokens": 10.00,
        "cache_read_tokens": 0.20,       # 0.1x input
        "cache_write_5m": 2.50,          # 1.25x input
        "cache_write_1h": 4.00,          # 2x input
    },
}
DEFAULT_MODEL = "Sonnet 5"


def token_cost_usd(record):
    prices = PRICE_PER_MTOK.get(record.get("model"), PRICE_PER_MTOK[DEFAULT_MODEL])
    cache_write_price = prices["cache_write_1h" if record.get("cache_ttl") != "5m" else "cache_write_5m"]
    return {
        "cache_read_tokens": (record.get("cache_read_tokens") or 0) * prices["cache_read_tokens"] / 1e6,
        "cache_creation_tokens": (record.get("cache_creation_tokens") or 0) * cache_write_price / 1e6,
        "input_tokens": (record.get("input_tokens") or 0) * prices["input_tokens"] / 1e6,
        "output_tokens": (record.get("output_tokens") or 0) * prices["output_tokens"] / 1e6,
    }

plt.rcParams.update({
    "font.family": "Segoe UI, DejaVu Sans, sans-serif",
    "font.size": 11,
    "figure.facecolor": COLOR_BG,
    "axes.facecolor": COLOR_PANEL,
    "axes.edgecolor": COLOR_GRID,
    "axes.labelcolor": COLOR_TEXT,
    "text.color": COLOR_TEXT,
    "xtick.color": COLOR_MUTED,
    "ytick.color": COLOR_MUTED,
    "axes.grid": True,
    "grid.color": COLOR_GRID,
    "grid.linewidth": 0.8,
})


_FULL_ID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{20,40}")
SESSION_ENV_VAR = "TOKEN_PLOT_SESSION"


def _load_all_records():
    """Parse every usable line of the shared log within the HISTORY_HOURS
    scan bound — ALL sessions, not yet trimmed. Sorted by time."""
    if not os.path.exists(LOG_PATH):
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=HISTORY_HOURS)
    records = []
    with open(LOG_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("five_hour_pct") is None:
                continue
            try:
                ts = datetime.fromisoformat(rec["ts"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if ts < cutoff:
                continue
            rec["_dt"] = ts
            records.append(rec)
    records.sort(key=lambda r: r["_dt"])
    _mark_active(records)
    return records


# Fields that only move when the session actually made an API call. An idle
# statusLine refresh repeats the previous values verbatim.
_PROGRESS_FIELDS = ("cost_usd", "output_tokens", "input_tokens",
                    "cache_read_tokens", "cache_creation_tokens")


def _mark_active(records):
    """Set rec["_active"] = True when a record differs from the previous record
    of the SAME session in any progress field (the first record of a session
    counts as active only if it already has a non-zero cost)."""
    last = {}
    for r in records:
        sid = r.get("session_id")
        sig = tuple(r.get(k) for k in _PROGRESS_FIELDS)
        prev = last.get(sid)
        r["_active"] = (sig != prev) if prev is not None else bool(r.get("cost_usd"))
        last[sid] = sig


def _match_session(candidate, known_ids):
    """Resolve a full id or >=8-hex prefix to a full session_id.
    Returns the full id, or None if there is no unambiguous match."""
    if not candidate:
        return None
    cand = str(candidate).strip().lower()
    if len(cand) < 8:
        return None
    known = [s for s in known_ids if s]
    if cand in {s.lower() for s in known}:
        return next(s for s in known if s.lower() == cand)
    hits = sorted({s for s in known if s.lower().startswith(cand)})
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        return None
    # not present in the scanned window — honour it verbatim only if it is a
    # full-length id, so an explicit --session for an out-of-window session
    # still selects it (and simply renders "no data")
    if _FULL_ID_RE.fullmatch(cand):
        return cand
    return None


def resolve_session(records, cli_session=None):
    """Pick the session_id to render. Priority:
        1. cli_session  (the --session CLI arg) — explicit override
        2. $TOKEN_PLOT_SESSION — explicit override
        3. the session_id of the LAST record in the window (whichever agent
           wrote most recently is the one you want to see)
    Accepts a full id or an >=8-hex prefix for 1 and 2.
    Returns (session_id or None, source_label)."""
    known = {r.get("session_id") for r in records if r.get("session_id")}

    if cli_session:
        hit = _match_session(cli_session, known)
        if hit:
            return hit, "--session"
        print(f"[token_usage_plot] --session '{cli_session}' not found in the "
              f"{HISTORY_HOURS}h window; falling back to auto-detection",
              file=sys.stderr)

    env_sess = os.environ.get(SESSION_ENV_VAR)
    if env_sess:
        hit = _match_session(env_sess, known)
        if hit:
            return hit, SESSION_ENV_VAR
        print(f"[token_usage_plot] ${SESSION_ENV_VAR} '{env_sess}' not found in "
              f"the {HISTORY_HOURS}h window; falling back to auto-detection",
              file=sys.stderr)

    # "Last record" alone flips between agents: every open `claude` process
    # re-renders its statusLine (and so appends a log line) even while idle,
    # so a freshly opened, untouched second agent grabs the dashboard every
    # few seconds (hub, 2026-09-14: acc1 idle ticks vs acc2 working). Prefer
    # the last record that shows real progress for its own session.
    for r in reversed(records):
        if r.get("_active"):
            return r.get("session_id"), "last active record"
    if records:
        return records[-1].get("session_id"), "last record"
    return None, "last record"


def load_session_window(session=None):
    """Returns (session_id, source_label, agent_records, window_records).

    agent_records  : only the selected session's lines (subagent lines share
                     the parent session_id, so they are included).
    window_records : every record of the same account (any session) whose
                     timestamp falls between the selected session's own first
                     and last tick — used for the account-wide rate-limit
                     series, which all of that account's agents draw down."""
    raw = _load_all_records()
    if not raw:
        return None, "empty log", [], []
    sid, src = resolve_session(raw, cli_session=session)
    agent = [r for r in raw if r.get("session_id") == sid]
    if agent:
        t0, t1 = agent[0]["_dt"], agent[-1]["_dt"]
        # five_hour_pct / seven_day_pct are per Anthropic ACCOUNT, not global:
        # with two accounts alternating on one machine (Decision #114) their
        # lines share this log, and mixing them draws a 0%<->43% sawtooth.
        # Keep only the selected session's account (records older than
        # session 52 have no `account` field - then nothing is filtered).
        acct = agent[-1].get("account")
        window = [r for r in raw if t0 <= r["_dt"] <= t1
                  and (acct is None or r.get("account") in (acct, None))]
    else:
        window = []
    return sid, src, agent, window


def load_records(session=None):
    """The selected agent-session's records (list of dicts, each with a parsed
    `_dt`). Kept zero-arg callable for external callers; pass `session` (full
    id or >=8-hex prefix) to override auto-resolution.

    Note: this returns ONLY the per-agent stream. The account-global rate
    limits should be read via load_session_window()[3] so they still cover
    ticks from a concurrent overlapping agent."""
    _sid, _src, agent, _window = load_session_window(session)
    return agent


def _trim_to_current_context_epoch(records, session_id=None):
    """Backwards-compatible shim. Historically this GUESSED the current agent's
    window from ctx_pct movement, later from the dominant-tail session_id.
    It now just filters `records` to one session_id — explicit selection lives
    in resolve_session() / load_session_window(). Kept as a named function
    because `.llm` notes and older callers reference it.

    An overlapping concurrent session's interleaved lines are simply dropped
    here (not "stepped over" as before) — the window is the selected
    session's own first-to-last run."""
    if not records:
        return records
    sid = session_id or resolve_session(records)[0]
    return [r for r in records if r.get("session_id") == sid]


def _first_finite(arr, default=0.0):
    for v in arr:
        if np.isfinite(v):
            return v
    return default


def _atomic_save(fig, out_path):
    tmp_path = out_path + ".tmp"
    fig.savefig(tmp_path, format="png", dpi=150, facecolor=COLOR_BG)
    plt.close(fig)
    # Windows can transiently lock the target (AV scan, thumbnail, an open
    # viewer) — retry the atomic replace a few times before giving up.
    for attempt in range(5):
        try:
            os.replace(tmp_path, out_path)
            break
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.3)


def _save_session_copy(src_path, session_id, filename):
    """Mirror the just-rendered PNG into this session's own log folder
    (.claude/logs/<session_id>/, same layout split_usage_log.py uses) so a
    session's dashboard survives past its own end for later browsing — the
    shared usage_plot.png at OUT_PATH gets overwritten by whatever session
    renders next, this per-session copy doesn't. Best-effort: a missing
    session_id or a transient copy failure just skips it, never breaks the
    main render."""
    if not session_id:
        return
    try:
        dest_dir = os.path.join(LOGS_ROOT, session_id)
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copyfile(src_path, os.path.join(dest_dir, filename))
    except OSError:
        pass


def detect_resets(pct):
    resets = np.zeros(len(pct), dtype=bool)
    for i in range(1, len(pct)):
        if pct[i] < pct[i - 1] - 3:
            resets[i] = True
    return resets


def compute_overage(pct5h, cost_usd, resets):
    """$ spent since five_hour_pct first crossed 100% in the current window.
    0 before any crossing; a reset (new 5h window) clears the baseline so
    overage restarts at 0 until/unless the new window crosses 100% too."""
    overage = np.zeros(len(pct5h))
    baseline = None
    for i in range(len(pct5h)):
        if resets[i]:
            baseline = None
        if baseline is None and pct5h[i] >= 100:
            baseline = cost_usd[i]
        if baseline is not None:
            overage[i] = max(cost_usd[i] - baseline, 0.0)
    return overage


def render(records, window_records=None, session_id=None, session_src=None):
    """`records` is ONE agent session's stream — it drives the per-agent series
    (context %, $ cost, per-category tokens) and the time window.

    `window_records` (defaults to `records`) is every record of ANY session
    whose timestamp falls inside this session's first-to-last span. The
    account-wide rate limits five_hour_pct / seven_day_pct are read from it,
    not from `records`: during a night-agent handoff two live sessions write
    the shared log interleaved, and both draw those limits down — filtering
    them to one session would drop half their samples."""
    g_records = window_records if window_records is not None else records

    # Records are logged in UTC; display in Moscow time (fixed UTC+3, no DST).
    dts = [r["_dt"].astimezone(MSK).replace(tzinfo=None) for r in records]
    pct5h = np.array([r["five_hour_pct"] for r in records], dtype=float)
    pct7d = np.array([r.get("seven_day_pct") for r in records], dtype=float)
    pct_ctx = np.array([r.get("ctx_pct") for r in records], dtype=float)

    # Account-global rate-limit series: every tick in the window span,
    # regardless of which session emitted it.
    g_dts = [r["_dt"].astimezone(MSK).replace(tzinfo=None) for r in g_records]
    g_pct5h = np.array([r["five_hour_pct"] for r in g_records], dtype=float)
    g_pct7d = np.array([r.get("seven_day_pct") for r in g_records], dtype=float)
    g_elapsed_min = np.array([(d - dts[0]).total_seconds() / 60.0 for d in g_dts])
    g_resets = detect_resets(g_pct5h)
    g_resets7d = detect_resets(g_pct7d)

    resets = detect_resets(pct5h)
    # 7-day resets are rare within one agent-context window (weekly, not
    # every 5h) but still possible if a session straddles the boundary —
    # scope the weekly trend/forecast fit to its own last in-window reset,
    # same reasoning as the 5h series just above.
    resets7d = detect_resets(pct7d)
    cost_usd = np.array([r.get("cost_usd") or 0 for r in records], dtype=float)
    overage_usd = compute_overage(pct5h, cost_usd, resets)

    # Minutes since the window's first point — a small, well-scaled x for
    # np.polyfit. Fitting directly against matplotlib's raw date-numbers
    # (~740000+) is numerically unstable for a degree-2 fit.
    elapsed_min = np.array([(d - dts[0]).total_seconds() / 60.0 for d in dts])

    def fmt_sci(v):
        # 3 significant figures, compact exponent (e-3, not e-03/e+01) — a
        # plain .3g mixes magnitudes wildly across a/b/c and was overflowing
        # the legend.
        if v == 0:
            return "0"
        mantissa, exp = f"{v:.2e}".split("e")
        return f"{mantissa}e{int(exp)}"

    def fmt_term(v, suffix, leading=False):
        s = fmt_sci(abs(v))
        if v < 0:
            return f"-{s}{suffix}"
        return f"{'' if leading else '+'}{s}{suffix}"

    def linear_fit_xy(x, y):
        mask = np.isfinite(x) & np.isfinite(y)
        if mask.sum() < 2:
            return None, None
        xv, yv = x[mask], y[mask]
        if np.allclose(yv, yv[0]):
            # Constant series (e.g. input cost pinned at one tiny value) —
            # report flat y=c instead of a numpy noise-level slope like
            # "-9.37e-24" that reads as a real (if absurdly small) trend.
            coeffs = np.array([0.0, yv[0]])
            return coeffs, np.full_like(x, yv[0], dtype=float)
        coeffs = np.polyfit(xv, yv, 1)
        return coeffs, np.polyval(coeffs, x)

    def quad_fit_xy(x, y):
        # Used only for cost-vs-call-count: the architecture argument this
        # session (cache-read cost per call grows ~linearly with call index,
        # so cumulative cost grows ~quadratically) is specifically a
        # by-step claim, not a by-time one.
        mask = np.isfinite(x) & np.isfinite(y)
        if mask.sum() < 3:
            return None, None
        xv, yv = x[mask], y[mask]
        if np.allclose(yv, yv[0]):
            coeffs = np.array([0.0, 0.0, yv[0]])
            return coeffs, np.full_like(x, yv[0], dtype=float)
        coeffs = np.polyfit(xv, yv, 2)
        return coeffs, np.polyval(coeffs, x)

    def with_quad_trend(label_base, coeffs, avg_rate=None, rate_scale=1, rate_unit=""):
        # Plain decimal, not scientific — now that cost-vs-step fits against
        # x in hundreds of calls (STEP_SCALE), the coefficients land in a
        # normal readable range instead of needing exponents.
        # avg_rate (optional): a parabola's own a/b/c reads as noise to a
        # human — always ALSO show the plain linear "темп≈" a viewer actually
        # wants (the session's real average pace), tagged "ускоряется" so
        # it's clear this is the average, not the (higher) instantaneous
        # rate the forecast itself extrapolates from. See this session's
        # discussion — don't drop this number just because the curve isn't
        # a straight line.
        if coeffs is None:
            return label_base
        a, b, c = coeffs
        eq = f"y={fmt_term_plain(a, 'x²', leading=True)}{fmt_term_plain(b, 'x')}{fmt_term_plain(c, '')}"
        # Short: "ускоряется" is already visible from the x² term right
        # before this — spelling it out again as a whole word overflowed
        # the legend column into the neighboring one (checked visually).
        rate_txt = (f"    ср.темп≈{fmt_plain(avg_rate * rate_scale)}{rate_unit}"
                    if avg_rate is not None else "")
        return f"{label_base} · {eq}{rate_txt}"

    def adaptive_fit_xy(x, y):
        # Quadratic only when it curves the way these series actually can
        # (a > 0, accelerating) — a concave fit (a <= 0) gives itself a
        # peak/ceiling and forecasts the series turning around and falling,
        # which none of pct5h/ctx/cost/overage ever do in practice. Fall
        # back to linear there instead of showing a nonsense downward
        # prediction. Applies to every trend on the cumulative charts.
        qc, qt = quad_fit_xy(x, y)
        if qc is not None and qc[0] > 0:
            return qc, qt, True
        lc, lt = linear_fit_xy(x, y)
        return lc, lt, False

    def solve_for_target(coeffs, target, x_min, anchor=None):
        # anchor=(x0, y0): the last OBSERVED point. A least-squares fit almost
        # never passes exactly through its own last point, so solving
        # polyval(coeffs, x) == target measures "time to target" from the
        # fitted value at x0, not from where the series actually is right now
        # (e.g. fit says 63% while the last real reading is 71%). Shift the
        # whole curve by the residual y0 - polyval(coeffs, x0) first, then
        # solve — same anchoring the drawn dotted forecast line already uses.
        if coeffs is None:
            return None
        if anchor is not None:
            ax0, ay0 = anchor
            target = target - (ay0 - np.polyval(coeffs, ax0))
        if len(coeffs) == 2:
            a, b = coeffs
            if a <= 1e-9:
                return None
            x = (target - b) / a
            return x if x > x_min else None
        a, b, c = coeffs
        if abs(a) < 1e-12:
            return solve_for_target((b, c), target, x_min)
        disc = b * b - 4 * a * (c - target)
        if disc < 0:
            return None
        sq = disc ** 0.5
        for r in sorted([(-b - sq) / (2 * a), (-b + sq) / (2 * a)]):
            if r > x_min:
                return r
        return None

    def with_rate_trend(label_base, coeffs, rate_scale, rate_unit):
        # For a raw cumulative series (%, $) a linear fit's slope is a RATE,
        # not an acceleration — labeled "темп". Plain decimal, not
        # scientific: now that x is in minutes/steps (not the old quadratic
        # fit's mismatched-magnitude a/b/c), both coefficients sit in a
        # normal readable range. The equation stays in raw per-minute/
        # per-step units; only the "темп" summary is scaled to per-hour /
        # per-100-steps, same convention as the ускорение line below.
        if coeffs is None:
            return label_base
        a, b = coeffs
        eq = f"y={fmt_term_plain(a, 'x', leading=True)}{fmt_term_plain(b, '')}"
        return f"{label_base} · {eq}    темп≈{fmt_plain(a * rate_scale)}{rate_unit}"

    def fmt_plain(v):
        # Plain decimal (not scientific), always 2 places — legend numbers
        # stay a fixed, quick-to-scan width instead of a variable-length
        # trailing-zero-stripped string.
        return f"{v:.2f}"

    def fmt_term_plain(v, suffix, leading=False):
        s = fmt_plain(abs(v))
        if v < 0:
            return f"-{s}{suffix}"
        return f"{'' if leading else '+'}{s}{suffix}"

    def with_linear_trend(label_base, coeffs, accel_scale, accel_unit):
        # The fitted equation stays in real $/x units (x = minutes or single
        # calls) — only the human-readable "ускорение" summary gets scaled
        # to cents per hour / per 100 calls, since raw $/min or $/call comes
        # out as an awkward tiny decimal.
        if coeffs is None:
            return label_base
        a, b = coeffs
        eq = f"y={fmt_term_plain(a, 'x', leading=True)}{fmt_term_plain(b, '')}"
        return f"{label_base} · {eq}    ускорение≈{a * accel_scale:.1f}{accel_unit}"

    # $ per statusLine event, by token category — a discrete amount already
    # reported per call, not something to differentiate. Fixed category order
    # (see TOKEN_STACK). $ instead of raw token counts because the four
    # categories are priced up to 50x apart (cache-read vs output) — a token
    # count would misrepresent which category actually costs the most.
    per_record_costs = [token_cost_usd(r) for r in records]
    cost_series = {
        key: np.array([c[key] for c in per_record_costs], dtype=float)
        for key, _color, _label in TOKEN_STACK
    }

    def fmt_dollar(x):
        return f"{x:.2f}"

    def fmt_forecast_minutes(delta_min):
        # Defense in depth: callers should never pass NaN/inf (see the
        # `not (... > ...)` guards in _agent_pace_forecast), but this file
        # has a history of NaN reaching formatting code through comparisons
        # that silently pass it through — crash loudly-but-safely with a
        # placeholder instead of taking down the long-lived watcher process.
        if not np.isfinite(delta_min):
            return "+?"
        # Past 75 minutes, "+128м" stops being a readable at-a-glance
        # number — switch to hours (+ leftover minutes) once it would cross
        # into a 2nd digit-heavy "hour and a bit" range.
        if delta_min <= 75:
            return f"+{delta_min:.0f}м"
        h, m = divmod(int(round(delta_min)), 60)
        return f"+{h}ч {m}м" if m else f"+{h}ч"

    decimal_fmt = mticker.FuncFormatter(
        lambda x, _pos: f"{x:.10f}".rstrip("0").rstrip(".") if x > 0 else "0"
    )

    # --- token-category prep (shared by both bottom panels) ---
    # The statusLine hook samples the SAME API call several times:
    #   * while the response is still streaming — cache_read/cache_creation are
    #     fixed (they're the prompt), but output_tokens and cost_usd keep
    #     growing (out=2 … out=927 for one call);
    #   * again every ~60s when nothing new happened (refreshInterval heartbeat)
    #     — everything re-reported unchanged.
    # Both must collapse to ONE event, otherwise every token sum and $-per-call
    # is inflated ~1.5-1.7x (measured, session 50: 17.7M cache_read reported vs
    # 10.7M real). A call is pinned by its REQUEST-side counts (cache_read +
    # cache_creation + input, all fixed at request time); a following row is a
    # later sample of that same call when the request matches AND its response
    # only grew or repeated (output/cost non-decreasing). Keep the LAST such
    # sample — that's the one with the finished output_tokens and final cost.
    # (Residual: two consecutive genuinely-distinct calls with byte-identical
    # request counts merge into one — needs the 2nd call to add nothing new to
    # the cache, rare; costs one small call vs the systematic over-count above.)
    token_keys = [key for key, _c, _l in TOKEN_STACK]
    _request_keys = ("cache_read_tokens", "cache_creation_tokens", "input_tokens")

    def _request_sig(r):
        return tuple((r.get(k) or 0) for k in _request_keys)

    def _is_continuation(prev, cur):
        return (_request_sig(prev) == _request_sig(cur)
                and (cur.get("output_tokens") or 0) >= (prev.get("output_tokens") or 0)
                and (cur.get("cost_usd") or 0) >= (prev.get("cost_usd") or 0))

    changed = np.ones(len(records), dtype=bool)
    for i in range(len(records) - 1):
        if _is_continuation(records[i], records[i + 1]):
            changed[i] = False  # row i is an earlier sample of the call finished at i+1

    bot_dts = [d for d, keep in zip(dts, changed) if keep]
    bot_cost_series = {key: cost_series[key][changed] for key in token_keys}
    bot_token_counts = {
        key: np.array([r.get(key) or 0 for r in records], dtype=float)[changed]
        for key in token_keys
    }
    bot_resets = resets[changed]
    bot_resets7d = resets7d[changed]
    bot_elapsed_min = elapsed_min[changed]
    bot_step_idx = np.arange(len(bot_dts), dtype=float)
    bot_total_cents = sum(bot_cost_series[key] for key in token_keys) * 100
    call_gaps_min = np.diff(bot_elapsed_min)

    # 2x3 grid: cumulative usage and $-per-call (as before, left 2 columns,
    # by time / by call index) plus two histograms in a 3rd column — gaps
    # between calls, and the spread of $-per-call itself.
    fig = plt.figure(figsize=(24, 11))
    gs = fig.add_gridspec(2, 3, height_ratios=[1, 1], width_ratios=[1, 1, 0.7],
                           wspace=0.28, hspace=0.4)
    # top=0.82, not 0.76: the reserved header band only needs to fit the
    # suptitle + date line (fixed at fig y=0.985/0.955) plus each panel's
    # own legend (anchored in axes-fraction, so its actual figure position
    # depends on this margin) — 0.76 left a big dead gap between the
    # legend's top and the date line above it.
    fig.subplots_adjust(top=0.82, bottom=0.07, left=0.035, right=0.98)
    ax_cum_time = fig.add_subplot(gs[0, 0])
    ax_cum_step = fig.add_subplot(gs[0, 1])
    # Not sharex with ax_cum_time: the cumulative panel's forecast can push
    # its own xlim out past the real data (to show the target crossing) —
    # sharing the axis would drag that stretch onto this panel too, which
    # has no forecast and no reason to show empty space past its last bar.
    ax_tok_time = fig.add_subplot(gs[1, 0])
    # Not sharex with ax_cum_step: that panel indexes ALL records (0..N-1),
    # this one indexes only the deduped "actual call" subset (0..M-1, M<N) —
    # different index spaces, so sharing limits would misalign/squish it.
    ax_tok_step = fig.add_subplot(gs[1, 1])
    ax_gap_hist = fig.add_subplot(gs[0, 2])
    ax_tok_count = fig.add_subplot(gs[1, 2])

    def x_at(x_plot0, m, is_time):
        # Map a fit-space x (elapsed minutes, or hundreds-of-calls — both
        # start at 0 by construction) back to plot-space (a datetime, or a
        # raw single-call index) so a forecast point beyond the real data
        # can be placed.
        return x_plot0 + timedelta(minutes=m) if is_time else m * STEP_SCALE

    def render_cumulative(ax, x_fit, x_plot, pct5h_y, pct7d_y, pct_ctx_y, cost_y, overage_y,
                           resets_y, resets7d_y, is_time, time_pace_forecasts=None,
                           g_x5h=None, g_x5h_fit=None, g_pct5h=None, g_pct7d=None,
                           g_resets5h=None, g_resets7d=None):
        # g_* args: when given (time panel), the 5h + 7d limit series are the
        # ACCOUNT-GLOBAL ones — every tick in the window span, any session, so
        # a concurrent overlapping agent's samples are not dropped. They are a
        # different (and longer) sample set than the per-agent x_plot/x_fit
        # that drive the ctx and cost series. When None (step panel) the 5h/7d
        # series fall back to this agent's own arrays, exactly as before.
        acct_global = g_pct5h is not None
        x5h = g_x5h if acct_global else x_plot
        x5h_fit = g_x5h_fit if acct_global else x_fit
        p5h = g_pct5h if acct_global else pct5h_y
        p7d = g_pct7d if acct_global else pct7d_y
        r5h = g_resets5h if acct_global else resets_y
        r7d = g_resets7d if acct_global else resets7d_y
        acct_tag = " · весь аккаунт" if acct_global else ""
        # 5h window, context: scattered points + a fitted LINEAR trend —
        # everything except the 7-day window, which is flat at this window
        # scale and stays a plain line. Linear (not quadratic): a concave
        # quadratic fit here gives itself a ceiling below the forecast
        # targets (90%/75%) and "never reaches" them under that model, which
        # reads as a downward prediction even though the raw series only
        # ever climbs — see this session's discussion. Linear also lets the
        # displayed trend and the forecast line below share one model
        # instead of disagreeing on shape.
        # Step mode needs no extra scale here: x_fit already arrives in
        # hundreds of calls (STEP_SCALE), so the fitted slope is already
        # "per 100 calls" — only the time axis (minutes) still needs a
        # manual per-minute -> per-hour conversion.
        rate_scale, rate_unit = (60, "%/ч") if is_time else (1, "%/100 шаг.")
        # \$ (escaped): matplotlib treats a bare "$" as a mathtext delimiter
        # — with two unescaped "$" in one label (this unit plus the
        # "($X.XX)" current-value text), everything between them silently
        # renders as math and BOTH dollar signs disappear.
        money_rate_scale, money_rate_unit = (60, r"\$/ч") if is_time else (1, r"\$/100 шаг.")

        def make_pace_label(is_quad, x_data, y_data):
            # Quadratic curve chosen -> ALSO fit a plain line on the same
            # points so the legend keeps showing a plain-language average
            # темп (see with_quad_trend) instead of only a/b/c that read as
            # noise. Linear curve -> темп IS the fit, nothing extra to do.
            if not is_quad:
                return lambda lbl, c: with_rate_trend(lbl, c, rate_scale, rate_unit)
            lin_c, _ = linear_fit_xy(x_data, y_data)
            avg_rate = lin_c[0] if lin_c is not None else None
            return lambda lbl, c: with_quad_trend(lbl, c, avg_rate, rate_scale, rate_unit)

        ax.fill_between(x5h, p5h, 0, color=COLOR_5H, alpha=0.12, zorder=1)
        # five_hour_pct rolls over on its OWN schedule, independent of the
        # agent's context epoch that bounds this whole window — a rollover
        # mid-window is a real discontinuity (e.g. 89%->0%), not noise. Fit
        # the trend only from that series' own last in-window reset onward
        # (still scattering every point above: older data keeps its
        # historical/visual value, it just doesn't feed the "instant" fit).
        reset_idx_5h = np.where(r5h)[0]
        fit_start_5h = reset_idx_5h[-1] if len(reset_idx_5h) else 0
        c5h, trend5h, c5h_quad = adaptive_fit_xy(x5h_fit[fit_start_5h:], p5h[fit_start_5h:])
        c5h_label = make_pace_label(c5h_quad, x5h_fit[fit_start_5h:], p5h[fit_start_5h:])
        ax.scatter(x5h, p5h, color=COLOR_5H, s=6, alpha=0.5, zorder=3,
                   label=c5h_label(f"5-часовое окно{acct_tag} ({p5h[-1]:.0f}%)", c5h))
        if trend5h is not None:
            ax.plot(x5h[fit_start_5h:], trend5h, color=COLOR_5H, linewidth=1.3, linestyle="--", zorder=3)

        # Weekly window: same trend+forecast treatment as pct5h above (not
        # just a flat reference line) — a session running overnight needs to
        # see "when does 7d hit 90%" exactly like it sees the 5h one, since
        # whichever of the two blocks first is the one that actually matters
        # (a hit 7d limit blocks usage outright regardless of 5h state —
        # verified against Anthropic's docs/community reports, session 48).
        c7d = trend7d = None
        c7d_quad = False
        if np.isfinite(p7d).any():
            reset_idx_7d = np.where(r7d)[0]
            fit_start_7d = reset_idx_7d[-1] if len(reset_idx_7d) else 0
            c7d, trend7d, c7d_quad = adaptive_fit_xy(x5h_fit[fit_start_7d:], p7d[fit_start_7d:])
            c7d_label = make_pace_label(c7d_quad, x5h_fit[fit_start_7d:], p7d[fit_start_7d:])
            ax.scatter(x5h, p7d, color=COLOR_7D, s=6, alpha=0.5, zorder=2,
                       label=c7d_label(f"7-дневное окно{acct_tag} ({p7d[-1]:.0f}%)", c7d))
            if trend7d is not None:
                ax.plot(x5h[fit_start_7d:], trend7d, color=COLOR_7D, linewidth=1.3, linestyle="--", zorder=2)

        c_ctx = trend_ctx = None
        c_ctx_quad = False
        if np.isfinite(pct_ctx_y).any():
            c_ctx, trend_ctx, c_ctx_quad = adaptive_fit_xy(x_fit, pct_ctx_y)
            c_ctx_label = make_pace_label(c_ctx_quad, x_fit, pct_ctx_y)
            ax.scatter(x_plot, pct_ctx_y, color=COLOR_CTX, s=5, alpha=0.5, zorder=2,
                       label=c_ctx_label(f"контекст агента ({pct_ctx_y[-1]:.0f}%)", c_ctx))
            if trend_ctx is not None:
                ax.plot(x_plot, trend_ctx, color=COLOR_CTX, linewidth=1.2, linestyle="--", zorder=2)

        # Forecast: extend the same fitted trend (quadratic or linear,
        # whichever adaptive_fit_xy picked) to where it crosses target.
        x_last = x_fit[-1]
        x0 = x_plot[0]

        # Draw the forecast line/marker no further than a third of the
        # window's own elapsed span (x_fit[0] is always 0, so that's
        # x_last/3) past the last real point — a far-out target (hundreds of
        # steps, hours away) on a young window stretches the axis into a
        # near-useless straight diagonal. Scaling with elapsed time (instead
        # of a fixed 2h/200-call cap) means the forecast portion is always
        # exactly 1/4 of the resulting x-axis (elapsed + elapsed/3 total,
        # forecast/total = 1/4), whether the window is 10 minutes or 10
        # hours old. The legend text still reports the real, uncapped
        # target/time — only the drawn extent is clipped.
        horizon_x = x_last / 3.0

        # On the time panel, don't extrapolate the wall-clock fit itself —
        # a long human-side pause dilutes its %/minute rate (flat during
        # the pause, same as idle would look), so a forecast right after a
        # long pause reads as "ages away" even though the session's actual
        # working pace hasn't changed. time_pace_forecasts (built from the
        # step-domain rate — immune to pauses — converted through the
        # session's median seconds/call) overrides pred_x/coeffs when
        # available; falls back to this panel's own fit otherwise (step
        # panel always uses its own fit — it has no pace override).
        # Dict keys are semantic labels ("5h"/"ctx"/"7d"), not the numeric
        # target — 5h and 7d both target 90%, so keying by target would
        # collide and one forecast would silently overwrite the other.
        # Anchor every fallback solve to the last OBSERVED value (5h/7d live on
        # the x5h_fit domain, ctx on x_fit) — the pace-based path already
        # measures from the real current value, this makes the fit fallback do
        # the same instead of measuring from its own fitted value at x_last.
        x5h_last = x5h_fit[-1]
        forecasts = []
        # is_quad tag: pace-based forecasts already know their own shape
        # (3rd tuple element); the direct-fit fallback reuses this panel's
        # own c*_quad flag from the legend fit above — same model, same tag.
        pace_5h = time_pace_forecasts.get("5h") if time_pace_forecasts else None
        if pace_5h is not None:
            pred5h_x, c5h_fc, quad5h = pace_5h
        else:
            pred5h_x, c5h_fc, quad5h = (
                solve_for_target(c5h, 90, x5h_last, anchor=(x5h_last, p5h[-1])), c5h, c5h_quad)
        if pred5h_x is not None:
            forecasts.append((pred5h_x, 90, COLOR_5H, c5h_fc, p5h[-1], quad5h))
        pace_ctx = time_pace_forecasts.get("ctx") if time_pace_forecasts else None
        if pace_ctx is not None:
            pred_ctx_x, c_ctx_fc, quad_ctx = pace_ctx
        else:
            pred_ctx_x, c_ctx_fc, quad_ctx = (
                solve_for_target(c_ctx, 75, x_last, anchor=(x_last, pct_ctx_y[-1])), c_ctx, c_ctx_quad)
        if pred_ctx_x is not None:
            forecasts.append((pred_ctx_x, 75, COLOR_CTX, c_ctx_fc, pct_ctx_y[-1], quad_ctx))
        pace_7d = time_pace_forecasts.get("7d") if time_pace_forecasts else None
        if pace_7d is not None:
            pred7d_x, c7d_fc, quad7d = pace_7d
        else:
            pred7d_x, c7d_fc, quad7d = (
                solve_for_target(c7d, 90, x5h_last, anchor=(x5h_last, p7d[-1])), c7d, c7d_quad)
        if pred7d_x is not None:
            forecasts.append((pred7d_x, 90, COLOR_7D, c7d_fc, p7d[-1], quad7d))

        forecast_marker_ys = []
        if forecasts:
            capped_xs = [min(pred_x, x_last + horizon_x) for pred_x, *_ in forecasts]
            x_end = max(x_last, *capped_xs) * 1.06
            annotate_jobs = []
            for (pred_x, target, color, coeffs, last_actual, is_quad), capped_x in zip(forecasts, capped_xs):
                # Anchor to the last REAL value, not the fit's own value at
                # x_last (see the identical fix on the money forecast below,
                # `anchor_offset` there) — otherwise the dotted line can
                # visibly jump off from the last solid scatter dot.
                anchor_offset = last_actual - np.polyval(coeffs, x_last)
                # 30 points, not 2: coeffs may be quadratic now — 2 points
                # would chord straight across the curve instead of tracing it.
                x_ext = np.linspace(x_last, capped_x, 30)
                ax.plot([x_at(x0, v, is_time) for v in x_ext], np.polyval(coeffs, x_ext) + anchor_offset,
                        color=color, linewidth=1.3, linestyle=":", alpha=0.8, zorder=3)
                px = x_at(x0, capped_x, is_time)
                delta = pred_x - x_last
                when = fmt_forecast_minutes(delta) if is_time else f"+{delta * STEP_SCALE:.0f} шаг."
                # Explicit tag: this is the CURRENT (instantaneous) rate/
                # curvature, extrapolated — not the average "темп≈" the
                # legend shows for a quadratic series (see with_quad_trend).
                model_tag = "кв." if is_quad else "лин."
                # Marker sits on the trend curve at the (possibly capped) x —
                # only really at `target`% if the target is reached within
                # the horizon; otherwise it's wherever the trend has gotten
                # to by the horizon, target still noted in the annotation.
                # Annotation reads from the last REAL value now to the target
                # ("28%→75% · +45м"), not from the fitted value at the drawn
                # horizon — the current value is an observation, not a guess.
                if capped_x >= pred_x:
                    marker_y, ann = target, f"{last_actual:.0f}%→{target:.0f}% · {when} ({model_tag})"
                else:
                    marker_y = np.polyval(coeffs, capped_x) + anchor_offset
                    ann = f"{last_actual:.0f}%→{target:.0f}% · {when} ({model_tag})"
                forecast_marker_ys.append(marker_y)
                ax.scatter([px], [marker_y], color=color, s=28, marker="D", zorder=5,
                           edgecolors=COLOR_TEXT, linewidths=0.6,
                           label=f"прогноз {target:.0f}%: {when} ({model_tag})")
                annotate_jobs.append((marker_y, px, ann, color))
            # When both forecasts get capped to the same horizon x, their
            # markers can land close together in y (compressed further by
            # the adaptive axis) — placing each label by its OWN marker's
            # fixed offset then overlaps the two strings whenever that
            # marker isn't already the higher one. Rank by actual y instead:
            # whichever marker sits higher gets pushed further up, the
            # other pushed down — guaranteed separation regardless of which
            # target/color ends up on top.
            for rank, (marker_y, px, ann, color) in enumerate(
                    sorted(annotate_jobs, key=lambda j: -j[0])):
                fc_ytext = 6 if rank == 0 else -16
                # Text to the LEFT of the marker (negative x, ha="right"),
                # not the right: these markers sit at the forecast horizon,
                # right at the plot's own right edge — text extending
                # further right ran straight into the "Использовано, %"
                # axis label on the right spine.
                ax.annotate(ann, xy=(px, marker_y), xytext=(-6, fc_ytext),
                            textcoords="offset points", fontsize=8, color=color,
                            fontweight="bold", ha="right",
                            va="bottom" if fc_ytext > 0 else "top")
            ax.set_xlim(x_plot[0] if is_time else x_fit[0], x_at(x0, x_end, is_time))
        # Cost forecast rides on the same horizon: "what will it cost by the
        # time we hit whichever limit comes first" (min, not max — the
        # first one hit is the one that actually matters) rather than its
        # own arbitrary dollar target.
        money_forecast_x = min((p[0] for p in forecasts), default=None)

        # 80/95% reference lines drawn after y_top is known (below) — a label
        # anchored at data y=80/95 floats up into the legend band whenever the
        # axis tops out lower than that.

        for d, is_reset in zip(x5h, r5h):
            if is_reset:
                ax.axvline(d, color=COLOR_RESET, linewidth=1, linestyle="--", alpha=0.5, zorder=1)

        # Mark where THIS window starts: the agent's own context was just
        # reset there (that's the whole point of _trim_to_current_context_
        # epoch — see its docstring). A vertical line at x_plot[0] would
        # just sit on top of the left spine, invisible — a corner label
        # naming the actual ctx% at that point is what actually reads.
        ax.annotate(f"◀ контекст сброшен ({_first_finite(pct_ctx_y):.0f}%)", xy=(x_plot[0], 0),
                    xytext=(6, 6), textcoords="offset points", fontsize=7.5,
                    color=COLOR_CTX, alpha=0.85, ha="left", va="bottom")

        # Adaptive top instead of a fixed 0-100: early in a window (usage
        # still in single/low double digits) a fixed 100% squashes
        # everything into a thin strip at the bottom. Scale to the actual
        # data (+ forecast markers) with headroom instead; still caps at
        # 100 since these are all %-of-limit series that can't sensibly go
        # higher.
        pct_values = np.concatenate([p5h, pct_ctx_y, p7d, np.array(forecast_marker_ys)])
        finite_pct = pct_values[np.isfinite(pct_values)]
        y_max = finite_pct.max() if finite_pct.size else 0.0
        y_top = min(100.0, max(20.0, y_max * 1.15))
        ax.set_ylim(0, y_top)
        ax.set_ylabel("Использовано, %", labelpad=20)

        # 80/95% reference lines — not data, so kept subordinate to the three
        # saturated series (5h blue / CTX crimson / COST orange): a faint
        # neutral-gray dotted rule, with the caution/danger meaning carried by
        # a small amber/red label. Only drawn when the axis actually reaches
        # that high — otherwise the label floats up into the legend band.
        for y, lab_color, lab in ((80, COLOR_WARN, "80%"), (95, COLOR_DANGER, "95%")):
            if y > y_top:
                continue
            ax.axhline(y, color=COLOR_MUTED, linewidth=0.8, linestyle=":", alpha=0.5, zorder=1)
            ax.annotate(lab, xy=(0.0, y), xycoords=("axes fraction", "data"),
                        xytext=(3, 1), textcoords="offset points", fontsize=7,
                        color=lab_color, ha="left", va="bottom", fontweight="bold", zorder=1)

        # ax.twinx() internally resets ITS OWN yaxis to the left (and the
        # new twin to the right) as part of creating the twin — so the
        # left/right swap below must happen AFTER twinx(), not before, or
        # twinx() silently undoes it.
        ax_cost = ax.twinx()

        # % on the right, $ on the left — most series here are %, so that
        # axis keeps the gridlines (still driven by ax; ax_cost stays
        # gridless below).
        ax.yaxis.tick_right()
        ax.yaxis.set_label_position("right")
        ax.spines["left"].set_visible(False)
        ax.spines["right"].set_visible(True)
        ax.spines["top"].set_visible(False)

        # Cost: quadratic when it curves the way it actually can (cache-read
        # cost per call grows ~linearly with call index, so cumulative cost
        # grows ~quadratically) — but through adaptive_fit_xy, same as
        # pct5h/pct_ctx above, not a raw quad_fit_xy. A raw quadratic fit has
        # no guard against a<0 (a pause/slowdown in call rate curves it
        # concave, i.e. "peaks then falls"), and cost is monotonically
        # non-decreasing by construction — extrapolating a concave fit past
        # its peak forecasts cost going DOWN, which showed up as a real bug
        # (predicted future cost below the current value).
        c_cost, trend_cost, c_cost_quad = adaptive_fit_xy(x_fit, cost_y)
        cost_label_fn = (with_quad_trend if c_cost_quad else
                         lambda lbl, c: with_rate_trend(lbl, c, money_rate_scale, money_rate_unit))
        cost_label = cost_label_fn(fr"стоимость сессии (\${fmt_dollar(cost_y[-1])})", c_cost)
        ax_cost.scatter(x_plot, cost_y, color=COLOR_COST, s=5, alpha=0.5, zorder=4, label=cost_label)
        if trend_cost is not None:
            ax_cost.plot(x_plot, trend_cost, color=COLOR_COST, linewidth=1.3, linestyle="--", zorder=4)
        # Same reset-scoped fit as pct5h above — overage's baseline resets
        # on the same five_hour_pct rollover, so its "instant" trend should
        # only see data since that same reset too. fit_start_5h indexes the
        # (possibly global) 5h array; overage_y/x_fit are agent-length, so
        # derive an agent-space start from the agent's own resets_y here.
        _agent_reset_5h = np.where(resets_y)[0]
        fit_start_over = _agent_reset_5h[-1] if len(_agent_reset_5h) else 0
        c_over, trend_over = linear_fit_xy(x_fit[fit_start_over:], overage_y[fit_start_over:])
        ax_cost.scatter(x_plot, overage_y, color=COLOR_OVERAGE, s=5, alpha=0.5, zorder=4,
                        label=with_rate_trend(fr"переплата сверх лимита (\${fmt_dollar(overage_y[-1])})", c_over,
                                               money_rate_scale, money_rate_unit))
        if trend_over is not None:
            ax_cost.plot(x_plot[fit_start_over:], trend_over, color=COLOR_OVERAGE, linewidth=1.3, linestyle="--", zorder=4)

        if money_forecast_x is not None:
            # Same horizon cap as the pct forecasts above — the drawn line
            # stops at +2h/+200 calls, legend keeps the real $ at the real
            # (possibly farther-out) target time.
            capped_money_x = min(money_forecast_x, x_last + horizon_x)
            for coeffs, color, last_actual in ((c_cost, COLOR_COST, cost_y[-1]), (c_over, COLOR_OVERAGE, overage_y[-1])):
                if coeffs is None:
                    continue
                # Anchor the extrapolation to the last REAL data point, not
                # wherever the least-squares fit happens to land at x_last —
                # a fit rarely passes exactly through its own last point, so
                # drawing raw polyval(coeffs, x_ext) makes the dotted
                # forecast visibly jump off from the last solid scatter dot
                # instead of continuing from it. Shifting by the fit's own
                # residual at x_last keeps the fitted shape/slope but forces
                # continuity with the actual observed value.
                anchor_offset = last_actual - np.polyval(coeffs, x_last)
                # 30 points, not 2: c_cost is quadratic now — 2 points would
                # chord straight across the curve instead of tracing it.
                x_ext = np.linspace(x_last, capped_money_x, 30)
                y_ext = np.polyval(coeffs, x_ext) + anchor_offset
                ax_cost.plot([x_at(x0, v, is_time) for v in x_ext], y_ext, color=color,
                             linewidth=1.3, linestyle=":", alpha=0.8, zorder=4)
                px = x_at(x0, capped_money_x, is_time)
                money_delta = money_forecast_x - x_last
                money_when = fmt_forecast_minutes(money_delta) if is_time else f"+{money_delta * STEP_SCALE:.0f} шаг."
                y_target = np.polyval(coeffs, money_forecast_x) + anchor_offset
                ax_cost.scatter([px], [y_ext[-1]], color=color, s=28, marker="D", zorder=6,
                                edgecolors=COLOR_TEXT, linewidths=0.6,
                                label=fr"прогноз \${y_target:.2f}: {money_when}")
                ax_cost.annotate(fr"\${y_ext[-1]:.2f}", xy=(px, y_ext[-1]), xytext=(4, -10),
                                  textcoords="offset points", fontsize=8, color=color,
                                  fontweight="bold")

        ax_cost.set_ylabel(r"\$, накопительно", color=COLOR_COST)
        ax_cost.yaxis.tick_left()
        ax_cost.yaxis.set_label_position("left")
        ax_cost.tick_params(axis="y", colors=COLOR_COST)
        ax_cost.spines["left"].set_visible(True)
        ax_cost.spines["left"].set_color(COLOR_COST)
        ax_cost.spines["right"].set_visible(False)
        ax_cost.spines["top"].set_visible(False)
        ax_cost.grid(False)
        ax_cost.set_ylim(bottom=0)

        h1, l1 = ax.get_legend_handles_labels()
        h2, l2 = ax_cost.get_legend_handles_labels()
        # Move "7-day window" to the front — it's a flat reference line, not
        # one of the trend-fitted series, so it leads the column instead of
        # sitting in its plot-call order (between 5h and context).
        for i, lab in enumerate(l1):
            if lab.startswith("7-дневное"):
                h1.insert(0, h1.pop(i))
                l1.insert(0, l1.pop(i))
                break
        # Split into two legend artists side by side, not stacked: main
        # series (labels carry a fit equation + "темп≈", long — left
        # column, wide) and short "прогноз …" forecast entries ("when will
        # X hit target" — right column, narrow). Stacking them in separate
        # vertical bands (old layout) needed each band's height to match its
        # own row count exactly; any mismatch let the bands' rows overlap
        # and interleave. Side by side at the same y-span has no such
        # coupling — each column's own row count only affects its own
        # internal spacing.
        all_h, all_l = h1 + h2, l1 + l2
        main_h = [h for h, lab in zip(all_h, all_l) if not lab.startswith("прогноз")]
        main_l = [lab for lab in all_l if not lab.startswith("прогноз")]
        fc_h = [h for h, lab in zip(all_h, all_l) if lab.startswith("прогноз")]
        fc_l = [lab for lab in all_l if lab.startswith("прогноз")]
        # Main column widened 0.62->0.70 (and forecast narrowed/shifted to
        # match): the added "ср.темп≈…" text on a quadratic series still
        # ran into the forecast column's markers at the old split — checked
        # visually, this gives it enough room.
        leg_main = ax.legend(main_h, main_l, loc="lower left", bbox_to_anchor=(0, 1.02, 0.70, 0.24),
                              ncol=1, frameon=False, fontsize=9.5, mode="expand")
        ax.add_artist(leg_main)
        if fc_h:
            ax.legend(fc_h, fc_l, loc="lower left", bbox_to_anchor=(0.72, 1.02, 0.28, 0.24),
                      ncol=1, frameon=False, fontsize=9.5, mode="expand")
        if is_time:
            ax.set_xlabel("время")
        else:
            # Raw tick values are still real event indices (0, 100, 200…)
            # for correct bar/point placement — only the printed label is
            # divided by 100, so the axis reads "1 2 3 4 5" not "100 200…".
            ax.xaxis.set_major_formatter(mticker.FuncFormatter(lambda x, _pos: f"{x / 100:g}"))
            ax.set_xlabel("№ события, сотни")

    # Pace-based forecast for the time panel (see render_cumulative's
    # time_pace_forecasts docstring above): fit against the STEP axis
    # (call count — immune to how long the user's been away), take that
    # fit's derivative at the current point to get a %/call rate, then
    # convert to %/minute using the session's own MEAN seconds/call — not
    # the median: the gap distribution is dominated by rapid in-turn tool
    # calls (sub-second to a few seconds), so the median tracks that burst
    # rate, not real between-turn pauses. The mean is pulled up by those
    # (rarer but much longer) pauses and matches actual working pace better.
    bot_step_scaled = bot_step_idx / STEP_SCALE
    finite_gaps_sec = call_gaps_min[np.isfinite(call_gaps_min) & (call_gaps_min > 0)] * 60
    mean_gap_sec = np.mean(finite_gaps_sec) if finite_gaps_sec.size else None

    def _agent_pace_forecast(pct_step_series, target, fit_start=0):
        # Step-domain fit -> time-domain forecast (see module comment above:
        # immune to human pauses, unlike fitting %(wall-clock) directly).
        # Constant-pace assumption: step ≈ t_min * calls_per_min, so
        # d(step)/d(t_min) = step_per_min is one fixed conversion factor,
        # used below for BOTH the 1st derivative (linear case) and, via the
        # chain rule squared, the 2nd derivative (quadratic case).
        if mean_gap_sec is None or len(pct_step_series) - fit_start < 2:
            return None
        x_step = bot_step_scaled[fit_start:]
        coeffs, _, _ = adaptive_fit_xy(x_step, pct_step_series[fit_start:])
        if coeffs is None:
            return None
        x_last_step = x_step[-1]
        cur_val = pct_step_series[-1]
        is_quad = len(coeffs) == 3
        step_per_min = (1.0 / STEP_SCALE) * (60.0 / mean_gap_sec)
        # Current velocity (%/min) — the fit's own tangent AT NOW. On a line
        # this is also the session average; on a parabola it's the
        # instantaneous rate (see with_quad_trend for the separate "average"
        # number shown in the legend — a different, smaller figure).
        deriv_step = coeffs[0] if not is_quad else 2 * coeffs[0] * x_last_step + coeffs[1]
        rate_per_min = deriv_step * step_per_min
        # `<=` comparisons are silently False for NaN (e.g. cur_val is NaN
        # when the most recent kept record has ctx_pct/five_hour_pct == None
        # — the known statusLine null-at-reset bug), so a plain `<= 0` guard
        # lets NaN sail through instead of being rejected. `not (... > ...)`
        # catches NaN too, since NaN > anything is also False.
        if not (rate_per_min > 1e-9):
            return None
        x_last_time = elapsed_min[-1]
        if is_quad:
            # A parabola's 2nd derivative is CONSTANT, so "at now" already
            # equals "average over the session" — no separate averaging
            # step needed. d²%/dstep² = 2*a_step, chain-ruled (squared,
            # since step_per_min is itself constant) into %/min².
            accel_per_min2 = 2 * coeffs[0] * step_per_min ** 2
            # Integrate the constant acceleration forward from the known
            # current position (cur_val) and velocity (rate_per_min) at
            # x_last_time: y(t) = A(t-t0)² + B(t-t0) + C, rewritten in
            # absolute-x form (A,B,C) so it plugs into np.polyval/
            # solve_for_target exactly like a direct quadratic fit would.
            A = accel_per_min2 / 2.0
            B = rate_per_min - 2 * A * x_last_time
            C = cur_val - A * x_last_time ** 2 - B * x_last_time
            time_coeffs = np.array([A, B, C])
            pred_x = solve_for_target(time_coeffs, target, x_last_time)
        else:
            delta_min = (target - cur_val) / rate_per_min
            pred_x = x_last_time + delta_min if delta_min > 0 else None
            time_coeffs = np.array([rate_per_min, cur_val - rate_per_min * x_last_time])
        if pred_x is None:
            return None
        return pred_x, time_coeffs, is_quad

    reset_idx_5h_bot = np.where(bot_resets)[0]
    fit_start_5h_bot = reset_idx_5h_bot[-1] if len(reset_idx_5h_bot) else 0
    reset_idx_7d_bot = np.where(bot_resets7d)[0]
    fit_start_7d_bot = reset_idx_7d_bot[-1] if len(reset_idx_7d_bot) else 0
    time_pace_forecasts = {
        "5h": _agent_pace_forecast(pct5h[changed], 90, fit_start_5h_bot),
        "ctx": _agent_pace_forecast(pct_ctx[changed], 75),
        "7d": _agent_pace_forecast(pct7d[changed], 90, fit_start_7d_bot),
    }
    time_pace_forecasts = {k: v for k, v in time_pace_forecasts.items() if v is not None}

    # Per-agent series (ctx %, $, this agent's own 5h/7d ticks) use the deduped
    # subset — one point per real call, not one per statusLine sample — so the
    # scatter and the cost fit aren't skewed by streaming/heartbeat repeats.
    # The account-global g_* limit series stay on every raw tick (wider set,
    # both concurrent agents draw them down).
    render_cumulative(ax_cum_time, bot_elapsed_min, bot_dts, pct5h[changed], pct7d[changed],
                       pct_ctx[changed], cost_usd[changed], overage_usd[changed],
                       bot_resets, bot_resets7d, is_time=True,
                       time_pace_forecasts=time_pace_forecasts,
                       g_x5h=g_dts, g_x5h_fit=g_elapsed_min, g_pct5h=g_pct5h,
                       g_pct7d=g_pct7d, g_resets5h=g_resets, g_resets7d=g_resets7d)
    # By-step must use the same dedup as the token panels: without it, the
    # ~60s heartbeat re-reporting unchanged values during any quiet stretch
    # (no messages, no tool calls) still advances the step index, stretching
    # a flat run across dozens of "steps" that were never actual events —
    # a plateau that has nothing to do with real usage.
    step_idx_all = np.arange(int(changed.sum()), dtype=float)
    render_cumulative(ax_cum_step, step_idx_all / STEP_SCALE, step_idx_all,
                       pct5h[changed], pct7d[changed], pct_ctx[changed], cost_usd[changed],
                       overage_usd[changed], bot_resets, bot_resets7d, is_time=False)

    # 5h/7d are account-wide (see header note) — report the latest value from
    # the global window, not this agent's last tick.
    current = g_pct5h[-1]
    reset_at = g_records[-1].get("five_hour_resets_at")
    reset_str = ""
    if reset_at:
        remaining = reset_at - time.time()
        if remaining > 0:
            h, rem = divmod(int(remaining), 3600)
            m = rem // 60
            reset_str = f"  ·  сброс через {h}ч {m}м"
    fig.suptitle(f"5h rate-limit: {current:.0f}%{reset_str}",
                 fontsize=15, fontweight="bold", color=COLOR_TEXT, x=0.03, y=0.985, ha="left")
    fig.text(0.03, 0.955, f"обновлено {datetime.now(MSK).strftime('%Y-%m-%d %H:%M:%S')} МСК",
              fontsize=10, color=COLOR_MUTED)
    # Which agent this dashboard is scoped to, and what is / isn't per-agent.
    n_other = len({r.get("session_id") for r in g_records}) - 1
    sid_disp = (session_id[:8] if session_id else "?")
    overlap_note = f"  ·  ⚠ пересечение с {n_other} др. агент(ами) в окне" if n_other > 0 else ""
    fig.text(0.03, 0.925,
             f"агент-сессия {sid_disp} (источник: {session_src or 'n/a'}){overlap_note}   |   "
             f"контекст и стоимость — только эта сессия;  5ч/7д — общий лимит аккаунта "
             f"(расходуют все живые агенты)",
             fontsize=9, color=COLOR_MUTED)

    def render_tokens(ax, x_plot, width, x_fit, is_time):
        # Cents, not dollars: per-call amounts are $0.02-0.2, awkward
        # decimals: on this axis, in the fitted equation, and (previously)
        # in the "ускорение" line — all read cleaner as whole-ish cents.
        stack_bottom = np.zeros(len(bot_dts))
        type_handles = []
        for key, color, label in TOKEN_STACK:
            vals = bot_cost_series[key] * 100
            bars = ax.bar(x_plot, vals, width=width, bottom=stack_bottom, color=color,
                          linewidth=0, label=label, zorder=2)
            type_handles.append(bars)
            stack_bottom += vals
        total = stack_bottom

        # Linear (not quadratic) trend: its slope IS the average acceleration
        # — ¢-per-call is already a rate (the "производная"), so the slope of
        # a line fit through it is that rate's own rate of change. x_fit is
        # in minutes (time) or single calls (step); the legend converts that
        # raw ¢/x slope to ¢/hour or ¢/100 calls for readability.
        # Step mode needs no extra scale: x_fit already arrives in hundreds
        # of calls (STEP_SCALE), so the fit is already "¢ per 100 calls".
        accel_scale, accel_unit = (60, "¢/ч") if is_time else (1, "¢/100 выз.")
        c_lin, trend_lin = linear_fit_xy(x_fit, total)
        trend_handle = None
        if trend_lin is not None:
            trend_handle, = ax.plot(x_plot, trend_lin, color=COLOR_TEXT, linewidth=1.8,
                                     linestyle="--", zorder=3,
                                     label=with_linear_trend("тренд ¢ за вызов", c_lin,
                                                              accel_scale, accel_unit))

        ax.yaxis.set_major_formatter(decimal_fmt)
        ax.yaxis.set_minor_formatter(mticker.NullFormatter())

        if is_time:
            for d, is_reset in zip(bot_dts, bot_resets):
                if is_reset:
                    ax.axvline(d, color=COLOR_RESET, linewidth=1, linestyle="--", alpha=0.5, zorder=1)

        # Same corner label as the cumulative panels above: this window
        # starts exactly where the agent's context was last reset.
        ax.annotate(f"◀ контекст сброшен ({_first_finite(pct_ctx):.0f}%)", xy=(x_plot[0], 0),
                    xytext=(6, 6), textcoords="offset points", fontsize=7.5,
                    color=COLOR_CTX, alpha=0.85, ha="left", va="bottom")

        ax.set_ylabel("¢ за вызов (list price)")
        if is_time:
            ax.set_xlabel("время")
        else:
            ax.xaxis.set_major_formatter(mticker.FuncFormatter(lambda x, _pos: f"{x / 100:g}"))
            ax.set_xlabel("№ вызова, сотни")
        # Two rows, not one legend: a row of 4 category swatches plus a
        # 5th "трend" entry crowded into a single expanded row and ended up
        # overlapping. Splitting types (row, ncol=4) from the approximation
        # (row, ncol=1) needs a 2nd legend artist — a single ax.legend()
        # call can't mix two different column counts in one call.
        leg_types = ax.legend(type_handles, [h.get_label() for h in type_handles],
                               loc="lower left", bbox_to_anchor=(0, 1.07, 1, 0.06),
                               ncol=len(type_handles), frameon=False, fontsize=9.5, mode="expand")
        ax.add_artist(leg_types)
        if trend_handle is not None:
            ax.legend([trend_handle], [trend_handle.get_label()],
                      loc="lower left", bbox_to_anchor=(0, 1.005, 1, 0.06),
                      ncol=1, frameon=False, fontsize=9.5, mode="expand")
        ax.spines[["top", "right"]].set_visible(False)

    if len(bot_dts) > 1:
        width_time = np.median(np.diff(mdates.date2num(bot_dts))) * 0.8
    else:
        width_time = 0.01
    bot_dnums = mdates.date2num(bot_dts)

    render_tokens(ax_tok_time, bot_dnums, width_time, bot_elapsed_min, is_time=True)
    render_tokens(ax_tok_step, bot_step_idx, 0.8, bot_step_idx / STEP_SCALE, is_time=False)

    ax_tok_time.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax_cum_time.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    # fig.autofmt_xdate() resets the figure's bottom margin to its own
    # default (0.2), clobbering the bottom= we set in subplots_adjust above
    # and leaving a large dead strip under the x-axis label. Rotate the tick
    # labels directly instead so our margin sticks.
    plt.setp(ax_tok_time.get_xticklabels(), rotation=30, ha="right")
    # Shown on both panels (not hidden on the top one) — each chart should
    # read on its own without needing the panel below it for a time axis.
    plt.setp(ax_cum_time.get_xticklabels(), visible=True, rotation=30, ha="right")

    # --- 3rd column: gaps between calls, and tokens (not $) per call ---
    finite_gaps_sec = (call_gaps_min[np.isfinite(call_gaps_min) & (call_gaps_min > 0)]) * 60
    if len(finite_gaps_sec) > 1:
        bins = np.geomspace(finite_gaps_sec.min(), finite_gaps_sec.max(), 25)
        ax_gap_hist.hist(finite_gaps_sec, bins=bins, color=COLOR_5H, alpha=0.85,
                          edgecolor=COLOR_BG, linewidth=0.5, zorder=2)
        ax_gap_hist.set_xscale("log", base=2)
        ax_gap_hist.xaxis.set_major_locator(mticker.LogLocator(base=2))
        ax_gap_hist.xaxis.set_major_formatter(
            mticker.FuncFormatter(lambda x, _pos: f"{x:.10g}")
        )
        median_gap = np.median(finite_gaps_sec)
        mean_gap = np.mean(finite_gaps_sec)
        # Mode on a log-binned histogram = center of the tallest bin, not a
        # single repeated value — geometric mean of that bin's edges, since
        # the bins are log-spaced (an arithmetic center would skew toward
        # the bin's wide/high end).
        counts, edges = np.histogram(finite_gaps_sec, bins=bins)
        peak_i = np.argmax(counts)
        mode_gap = float(np.sqrt(edges[peak_i] * edges[peak_i + 1]))
        # median / mean / mode markers. Colors kept apart from the bars (blue)
        # and from each other. Each label sits at its own fixed height with a
        # white background plate (bbox) — the three labels are wide enough that
        # they overlap horizontally whenever the stats are close (median and
        # mode routinely land in the same log bin), so they are always stacked,
        # not conditionally.
        marker_specs = [
            (median_gap, COLOR_TEXT, "медиана", 0.97),
            (mean_gap, COLOR_COST, "среднее", 0.83),
            (mode_gap, COLOR_MUTED, "мода", 0.69),
        ]
        for gap_val, color, label, y_frac in marker_specs:
            ax_gap_hist.axvline(gap_val, color=color, linewidth=1.2, linestyle="--",
                                 alpha=0.7, zorder=3)
            ax_gap_hist.annotate(
                f"{label} {gap_val:.1f}с",
                xy=(gap_val, y_frac),
                xycoords=("data", "axes fraction"),
                xytext=(4, 0), textcoords="offset points", fontsize=8,
                color=color, va="top", ha="left", fontweight="bold", zorder=6,
                bbox=dict(boxstyle="round,pad=0.25", fc=COLOR_PANEL, ec=color,
                          lw=0.6, alpha=0.9))
    ax_gap_hist.set_title("Перерывы между вызовами", fontsize=11, loc="left", pad=10)
    ax_gap_hist.set_xlabel("секунд между вызовами (лог₂ шкала)")
    ax_gap_hist.set_ylabel("количество вызовов")
    ax_gap_hist.spines[["top", "right"]].set_visible(False)

    # Same shape as the $-per-call step chart, but raw token counts instead
    # of $ — deliberately not the categories' usual choice (cache-read
    # dwarfs everything else on a linear scale), but that imbalance is
    # exactly the point here: it's *why* the $ view exists elsewhere.
    # Thousands of tokens, not raw counts — same reasoning as $->cents.
    stack_bottom_tok = np.zeros(len(bot_dts))
    type_handles_tok = []
    for key, color, label in TOKEN_STACK:
        vals = bot_token_counts[key] / 1000
        bars = ax_tok_count.bar(bot_step_idx, vals, width=0.8, bottom=stack_bottom_tok,
                                 color=color, linewidth=0, label=label, zorder=2)
        type_handles_tok.append(bars)
        stack_bottom_tok += vals
    bot_step_scaled = bot_step_idx / STEP_SCALE
    c_tok, trend_tok = linear_fit_xy(bot_step_scaled, stack_bottom_tok)
    trend_tok_handle = None
    if trend_tok is not None:
        trend_tok_handle, = ax_tok_count.plot(
            bot_step_idx, trend_tok, color=COLOR_TEXT, linewidth=1.8, linestyle="--", zorder=3,
            label=with_linear_trend("тренд токенов", c_tok, 1, "тыс.ток./100 выз."))

        # Same forecast horizon as the cost panel: extend to whichever of
        # 90%/75% is hit first (recomputed here since it's step-only and
        # this axis lives outside render_cumulative's scope).
        c5h_tok, _, _ = adaptive_fit_xy(bot_step_scaled, pct5h[changed])
        c_ctx_tok, _, _ = adaptive_fit_xy(bot_step_scaled, pct_ctx[changed])
        tok_x_last = bot_step_scaled[-1]
        # Anchor to the last real reading, not the fit's value there (see
        # solve_for_target's docstring).
        tok_candidates = [x for x in (
            solve_for_target(c5h_tok, 90, tok_x_last, anchor=(tok_x_last, pct5h[changed][-1])),
            solve_for_target(c_ctx_tok, 75, tok_x_last, anchor=(tok_x_last, pct_ctx[changed][-1]))
        ) if x is not None]
        if tok_candidates:
            tok_forecast_x = min(tok_candidates)
            # Same 1/3-of-elapsed horizon cap as render_cumulative's
            # forecasts (=1/4 of the resulting x-axis) — legend keeps the
            # real, uncapped target value/distance, the drawn line/marker
            # stop at the horizon.
            tok_horizon = tok_x_last / 3.0
            capped_tok_x = min(tok_forecast_x, tok_x_last + tok_horizon)
            x_ext = np.linspace(tok_x_last, capped_tok_x, 2)
            tok_anchor_off = stack_bottom_tok[-1] - np.polyval(c_tok, tok_x_last)
            y_ext = np.polyval(c_tok, x_ext) + tok_anchor_off
            ax_tok_count.plot(x_ext * STEP_SCALE, y_ext, color=COLOR_TEXT, linewidth=1.3,
                               linestyle=":", alpha=0.8, zorder=3)
            when_tok = f"+{(tok_forecast_x - tok_x_last) * STEP_SCALE:.0f} шаг."
            y_target_tok = np.polyval(c_tok, tok_forecast_x) + tok_anchor_off
            ax_tok_count.scatter([capped_tok_x * STEP_SCALE], [y_ext[-1]], color=COLOR_TEXT,
                                  s=28, marker="D", zorder=5, edgecolors=COLOR_5H, linewidths=0.6,
                                  label=f"прогноз {y_target_tok:.0f} тыс.ток.: {when_tok}")
            ax_tok_count.annotate(f"{y_ext[-1]:.0f} тыс.", xy=(capped_tok_x * STEP_SCALE, y_ext[-1]),
                                   xytext=(4, 6), textcoords="offset points", fontsize=8,
                                   color=COLOR_TEXT, fontweight="bold")
    ax_tok_count.set_ylabel("тыс. токенов за вызов")
    ax_tok_count.xaxis.set_major_formatter(mticker.FuncFormatter(lambda x, _pos: f"{x / 100:g}"))
    ax_tok_count.set_xlabel("№ вызова, сотни")
    # Types in one row (ncol=4, matches the working ¢-per-call panel above)
    # — ncol=2 wrapped 4 items into 2 rows inside a 1-row-tall box, and the
    # "rest" legend below it (trend + forecast = 2 rows, also squeezed into
    # a 1-row box) collided with it.
    leg_tok_types = ax_tok_count.legend(
        type_handles_tok, [h.get_label() for h in type_handles_tok],
        loc="lower left", bbox_to_anchor=(0, 1.14, 1, 0.055),
        ncol=4, frameon=False, fontsize=9.5, mode="expand")
    ax_tok_count.add_artist(leg_tok_types)
    h_tok_rest, l_tok_rest = [], []
    if trend_tok_handle is not None:
        h_tok_rest, l_tok_rest = ax_tok_count.get_legend_handles_labels()
        h_tok_rest = [h for h, l in zip(h_tok_rest, l_tok_rest) if l not in [tl.get_label() for tl in type_handles_tok]]
        l_tok_rest = [l for l in l_tok_rest if l not in [tl.get_label() for tl in type_handles_tok]]
        ax_tok_count.legend(h_tok_rest, l_tok_rest,
                             loc="lower left", bbox_to_anchor=(0, 1.005, 1, 0.125),
                             ncol=1, frameon=False, fontsize=9.5, mode="expand")
    ax_tok_count.spines[["top", "right"]].set_visible(False)

    _atomic_save(fig, OUT_PATH)
    _save_session_copy(OUT_PATH, session_id, "usage_plot.png")

    # --- second image: each token category on its own panel, by step ---
    # The first image's token row sums all 4 categories into one stacked bar
    # + one trend — good for the total, but it hides whether e.g. cache-read
    # is accelerating while output stays flat. One panel per category, same
    # linear-trend-as-average-acceleration treatment, all by step index
    # (the gap-immune x from the "по шагам" discussion).
    fig2 = plt.figure(figsize=(17, 11))
    gs2 = fig2.add_gridspec(2, 2, wspace=0.2, hspace=0.4)
    fig2.subplots_adjust(top=0.87, bottom=0.07, left=0.05, right=0.97)
    fig2.suptitle("Токены по категориям, по шагам", fontsize=15,
                  fontweight="bold", color=COLOR_TEXT, x=0.03, y=0.97, ha="left")
    fig2.text(0.03, 0.935, f"обновлено {datetime.now(MSK).strftime('%Y-%m-%d %H:%M:%S')} МСК",
               fontsize=10, color=COLOR_MUTED)

    for (key, color, label), (row, col) in zip(TOKEN_STACK, [(0, 0), (0, 1), (1, 0), (1, 1)]):
        ax_cat = fig2.add_subplot(gs2[row, col])
        vals = bot_cost_series[key] * 100
        ax_cat.bar(bot_step_idx, vals, width=0.8, color=color, linewidth=0, zorder=2,
                   label=label)
        c_lin, trend_lin = linear_fit_xy(bot_step_idx / STEP_SCALE, vals)
        if trend_lin is not None:
            ax_cat.plot(bot_step_idx, trend_lin, color=COLOR_TEXT, linewidth=1.8,
                        linestyle="--", zorder=3,
                        label=with_linear_trend("тренд", c_lin, 1, "¢/100 выз."))
        ax_cat.yaxis.set_major_formatter(decimal_fmt)
        ax_cat.yaxis.set_minor_formatter(mticker.NullFormatter())
        ax_cat.set_ylabel("¢ за вызов")
        ax_cat.set_xlabel("№ вызова")
        # Category name is a legend entry (not a separate title) — a title
        # and a legend both anchored just above the axes collided.
        ax_cat.legend(loc="lower left", bbox_to_anchor=(0, 1.005, 1, 0.08),
                      ncol=1, frameon=False, fontsize=9.5)
        ax_cat.spines[["top", "right"]].set_visible(False)

    _atomic_save(fig2, OUT_PATH2)
    _save_session_copy(OUT_PATH2, session_id, "usage_plot_categories.png")


def render_once(session=None):
    """One load+render pass. Raises on failure — the caller (main()'s loop,
    or token_usage_watcher.py running this as a subprocess) decides how to
    handle/log that; this function doesn't swallow errors itself.

    `session` (full id or >=8-hex prefix) overrides auto session resolution."""
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    sid, src, agent, window = load_session_window(session)
    if len(agent) >= 1:
        render(agent, window_records=window, session_id=sid, session_src=src)
        n_other = len({r.get("session_id") for r in window}) - 1
        print(f"[{datetime.now().strftime('%H:%M:%S')}] "
              f"session {(sid or '?')[:8]} via {src}: {len(agent)} agent pts, "
              f"{len(window)} in-window ({n_other} other session(s)), "
              f"5h={window[-1]['five_hour_pct']:.0f}% -> {OUT_PATH}")
    else:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] no data for session "
              f"{(sid or '?')[:8]} (via {src}) in {LOG_PATH}")


def _parse_cli_session(argv):
    if "--session" in argv:
        i = argv.index("--session")
        if i + 1 < len(argv):
            return argv[i + 1]
        print("--session needs an id argument; ignoring", file=sys.stderr)
    return None


def main():
    session = _parse_cli_session(sys.argv)
    if "--once" in sys.argv:
        render_once(session)
        return
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    print(f"token_usage_plot: watching {LOG_PATH} -> {OUT_PATH}, {OUT_PATH2} (every {INTERVAL_SEC}s)")
    try:
        while True:
            try:
                render_once(session)
            except Exception as e:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] render error: {e}", file=sys.stderr)
            time.sleep(INTERVAL_SEC)
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    main()
