#!/usr/bin/env python3
"""Reads claude.ai/settings/usage to capture 5-hour / weekly rate-limit usage
for the VS Code extension, where Claude Code's own statusLine hook
(~/.claude/statusline.js, which feeds .claude/usage_log.jsonl /
~/claude-work/system/infra/plots/token_usage_plot.py) never fires — that's a CLI-only mechanism, so the
agent has no local source for its own quota there.

A single real Chrome (not Playwright's bundled Chromium) stays resident in
its own dedicated profile — started once, minimized, then reused over CDP by
every poll (open a tab, read it, close the tab; the browser itself keeps
running). Two things forced this shape, both confirmed empirically:
  - headless (--headless=new) reliably trips claude.ai's Cloudflare bot
    check; a plain headed launch doesn't. There is no working headless mode
    for this site, so the browser has to run headed.
  - relaunching a fresh headed window per poll works but visibly flashes in
    the taskbar/Alt-Tab every interval, which is exactly what this avoids by
    keeping one minimized window alive instead of open-collect-close cycles.

The dedicated profile (PROFILE_DIR below) is separate from your everyday
Chrome profile — deliberately, so this doesn't interfere with anything you
have open, and its debug port never collides with anything else (port 9222
is often taken on this machine by an unrelated msedgewebview2.exe — this
uses 9333 instead).

Modes:
    py -3 ~/claude-work/system/infra/tokens/web_usage_scraper.py login    one-time: opens the dedicated
                                               profile headed, log in by
                                               hand, then it minimizes and
                                               stays running
    py -3 ~/claude-work/system/infra/tokens/web_usage_scraper.py inspect  one-off fetch (auto-starts the
                                               browser if it isn't running),
                                               dumps the raw page text
    py -3 ~/claude-work/system/infra/tokens/web_usage_scraper.py          loop: fetch every INTERVAL_SEC,
                                               appends JSONL
    py -3 ~/claude-work/system/infra/tokens/web_usage_scraper.py stop     kill the resident browser
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

from playwright.sync_api import sync_playwright

USAGE_URL = "https://claude.ai/settings/usage"
PORT = int(os.environ.get("WEB_USAGE_CDP_PORT", "9333"))
PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".claude", "web_usage_chrome_profile")
SYSTEM_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))  # ~/claude-work/system
REPO_ROOT = os.path.abspath(os.environ.get("CHAIN_PROJECT") or os.getcwd())  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
LOG_PATH = os.path.join(REPO_ROOT, ".claude", "usage_log.jsonl")
DEBUG_TEXT_PATH = os.path.join(REPO_ROOT, ".claude", "web_usage_last_page.txt")
INTERVAL_SEC = 5 * 60

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def find_browser():
    for path in CHROME_CANDIDATES:
        if os.path.exists(path):
            return path
    raise SystemExit(f"No Chrome/Edge found in: {CHROME_CANDIDATES}")


def is_running():
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/version", timeout=1)
        return True
    except Exception:
        return False


def launch_browser(url=None, start_minimized=False):
    os.makedirs(PROFILE_DIR, exist_ok=True)
    args = [
        find_browser(),
        f"--remote-debugging-port={PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        # This instance only ever reads text off one settings page — none of
        # Chrome's GPU compositing, audio, camera/mic, sync, or background
        # update machinery is used. Cutting those subsystems' own processes
        # is most of the realistic RAM saving available here (a plain
        # single-tab Chrome is inherently multi-process regardless).
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--mute-audio",
        "--disable-features=AudioServiceOutOfProcess,MediaRouter,DialMediaRouteProvider,Translate,OptimizationHints,IsolateOrigins,site-per-process",
        "--disable-sync",
        "--disable-background-networking",
        "--disable-breakpad",
        "--disable-component-update",
        "--disable-domain-reliability",
        "--disable-extensions",
        "--disable-default-apps",
        # Site isolation gives claude.ai's page a separate renderer process
        # per origin/frame (measured: 5 renderer processes, ~420MB, for one
        # tab) — irrelevant for a text-scraping-only automated profile with
        # nothing sensitive to isolate. Cap it to one shared renderer.
        "--disable-site-isolation-trials",
        "--renderer-process-limit=1",
    ]
    if start_minimized:
        # Windows tends to drag a window back onto a monitor if it thinks
        # it's "too far" off-screen (confirmed — an off-screen window
        # position alone wasn't enough, it kept landing on the side
        # monitor), so start minimized outright instead of positioning it
        # anywhere. minimize_window() below is a CDP-based backup for the
        # rare case this flag doesn't stick.
        args.append("--start-minimized")
    if url:
        args.append(url)
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_for_cdp(timeout=20):
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        if is_running():
            return
        time.sleep(0.3)
        last_err = "timed out"
    raise SystemExit(f"Chrome never opened its debug port on {PORT}: {last_err}")


def minimize_window():
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.pages[0] if context.pages else context.new_page()
        cdp = context.new_cdp_session(page)
        window_id = cdp.send("Browser.getWindowForTarget")["windowId"]
        cdp.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": "minimized"}})


def kill_resident_browser():
    # A plain Popen handle isn't reliable here: on Windows, chrome.exe can
    # hand off to a different final PID and exit the one Popen is tracking,
    # so terminate() on that handle kills a stub while the real browser
    # (plus its renderer/gpu/utility children) keeps running — this has
    # actually happened. Sweep for anything whose command line references
    # our dedicated profile dir and kill that instead.
    try:
        out = subprocess.run(
            ["wmic", "process", "where",
             "name='chrome.exe' or name='msedge.exe'",
             "get", "ProcessId,CommandLine"],
            capture_output=True, text=True, timeout=15,
        ).stdout
    except Exception:
        return
    for line in out.splitlines():
        if PROFILE_DIR in line:
            pid = line.strip().rsplit(None, 1)[-1]
            if pid.isdigit():
                subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True)


def ensure_running():
    if is_running():
        return
    launch_browser(start_minimized=True)
    wait_for_cdp()
    minimize_window()


def do_login():
    if is_running():
        print("Already running — killing it first so login opens a visible window.")
        kill_resident_browser()
        time.sleep(1)
    proc = launch_browser(url=USAGE_URL)
    wait_for_cdp()
    print("Log in inside the opened Chrome window, then come back here and press Enter...")
    input()
    minimize_window()
    print(f"Minimized and left running (profile at {PROFILE_DIR}). "
          f"Run 'stop' to kill it, or just start polling — it'll reuse this session.")


def fetch_usage_text():
    ensure_running()
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
        try:
            page.goto(USAGE_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(4000)  # let client-rendered usage widgets settle
            url = page.url
            text = page.inner_text("body")
        finally:
            page.close()  # only the tab — the resident browser stays up
    return url, text


# Confirmed against a real logged-in dump of claude.ai/settings/usage (see
# DEBUG_TEXT_PATH): the "Plan usage limits" block renders as a fixed sequence
# of (Resets ..., NN% used) pairs, in order — current session (5h), then
# weekly. A third such pair follows under "Usage credits" (monthly credit
# balance, unrelated to rate limits) — ignored, we only take the first two.
RESET_PCT_PATTERN = r"(Resets[^\n]*)\n\s*(\d{1,3})%\s*used"
# "$72.03 spent" under Usage credits — this is the monthly usage-credits
# balance, NOT a per-Claude-Code-session cost like the CLI's statusLine
# figure; kept in the same cost_usd field for schema compatibility with
# usage_log.jsonl, distinguished by "source": "web_scrape".
COST_SPENT_PATTERN = r"\$\s?([\d.]+)\s*spent"


def parse_usage(text):
    pairs = re.findall(RESET_PCT_PATTERN, text)
    five_hour_resets_raw, five_hour_pct = pairs[0] if len(pairs) > 0 else (None, None)
    seven_day_resets_raw, seven_day_pct = pairs[1] if len(pairs) > 1 else (None, None)
    cost_match = re.search(COST_SPENT_PATTERN, text)
    return {
        "five_hour_pct": int(five_hour_pct) if five_hour_pct is not None else None,
        "five_hour_resets_raw": five_hour_resets_raw,
        "seven_day_pct": int(seven_day_pct) if seven_day_pct is not None else None,
        "seven_day_resets_raw": seven_day_resets_raw,
        "cost_usd": float(cost_match.group(1)) if cost_match else None,
    }


def looks_logged_out(url, text):
    return "login" in url.lower() or re.search(r"\blog\s?in\b", text, re.IGNORECASE) is not None


def poll_once():
    url, text = fetch_usage_text()
    os.makedirs(os.path.dirname(DEBUG_TEXT_PATH), exist_ok=True)
    with open(DEBUG_TEXT_PATH, "w", encoding="utf-8") as f:
        f.write(text)

    if looks_logged_out(url, text):
        print(f"[{datetime.now().strftime('%H:%M:%S')}] session looks expired "
              f"(landed on {url}) — rerun: py -3 ~/claude-work/system/infra/tokens/web_usage_scraper.py login",
              file=sys.stderr)
        return None

    parsed = parse_usage(text)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "source": "web_scrape",
        "five_hour_pct": parsed["five_hour_pct"],
        "five_hour_resets_raw": parsed["five_hour_resets_raw"],
        "seven_day_pct": parsed["seven_day_pct"],
        "seven_day_resets_raw": parsed["seven_day_resets_raw"],
        "cost_usd": parsed["cost_usd"],
    }
    if record["five_hour_pct"] is None and record["seven_day_pct"] is None:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] could not find any %"
              f" fields — check {DEBUG_TEXT_PATH} and adjust PCT_PATTERNS",
              file=sys.stderr)
        return record

    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    print(f"[{datetime.now().strftime('%H:%M:%S')}] 5h={record['five_hour_pct']}% "
          f"7d={record['seven_day_pct']}% cost={record['cost_usd']} -> {LOG_PATH}")
    return record


def loop():
    print(f"web_usage_scraper: polling {USAGE_URL} every {INTERVAL_SEC}s -> {LOG_PATH}")
    try:
        while True:
            try:
                poll_once()
            except SystemExit as e:
                print(e, file=sys.stderr)
            except Exception as e:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] poll error: {e}", file=sys.stderr)
            time.sleep(INTERVAL_SEC)
    except KeyboardInterrupt:
        print("stopped (browser left running — 'stop' to kill it too)")


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "loop"
    if mode == "login":
        do_login()
    elif mode == "inspect":
        record = poll_once()
        print(json.dumps(record, indent=2, ensure_ascii=False))
        print(f"raw page text dumped to {DEBUG_TEXT_PATH}")
    elif mode == "loop":
        loop()
    elif mode == "stop":
        kill_resident_browser()
        print("stopped")
    else:
        raise SystemExit(f"unknown mode {mode!r} — use login | inspect | loop | stop")


if __name__ == "__main__":
    main()
