#!/usr/bin/env python3
"""Relaunches token_usage_plot.py as a fresh subprocess every 30s.

Why a subprocess instead of just calling render() in a loop: a long-running
process only ever has the code that was loaded at its own startup — Python
doesn't hot-reload token_usage_plot.py from disk. During active development
(the plot script gets edited every few minutes) a long-running watcher keeps
rendering with stale code until someone manually restarts it. Re-executing
the script as a subprocess every cycle picks up whatever is on disk right
now. One bad render (e.g. a syntax error mid-edit) just fails that cycle —
it doesn't kill the watcher.

Usage: py -3 ~/claude-work/system/infra/plots/token_usage_watcher.py
Stop with Ctrl+C.
"""
import os
import subprocess
import sys
import time
from datetime import datetime

INTERVAL_SEC = 30
PLOTTER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "token_usage_plot.py")
SCRIPT_ARGS = [sys.executable, PLOTTER, "--once"]


def main():
    print(f"token_usage_watcher: relaunching {' '.join(SCRIPT_ARGS)} every {INTERVAL_SEC}s")
    try:
        while True:
            start = time.time()
            ts = datetime.now().strftime("%H:%M:%S")
            try:
                result = subprocess.run(SCRIPT_ARGS, capture_output=True, text=True, timeout=60)
                if result.returncode == 0:
                    lines = result.stdout.strip().splitlines()
                    print(f"[{ts}] {lines[-1] if lines else 'ok'}")
                else:
                    err = result.stderr.strip().splitlines()
                    print(f"[{ts}] render failed (exit {result.returncode}): "
                          f"{err[-1] if err else '(no stderr)'}", file=sys.stderr)
            except subprocess.TimeoutExpired:
                print(f"[{ts}] render timed out after 60s", file=sys.stderr)
            except Exception as e:
                print(f"[{ts}] watcher error: {e}", file=sys.stderr)
            elapsed = time.time() - start
            time.sleep(max(0.0, INTERVAL_SEC - elapsed))
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    main()
