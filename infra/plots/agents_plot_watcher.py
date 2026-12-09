#!/usr/bin/env python3
"""Re-runs agents_plot.py as a fresh subprocess once a minute and swallows failures.

Why a subprocess and not a render loop in one process: Python loads the plotting
code once at startup, so a long-lived loop keeps drawing with whatever was on
disk when it began — during active development that means stale pictures until
someone remembers to restart it. Re-executing the script each cycle always picks
up the current file, and a broken edit (syntax error, half-saved file) costs one
skipped frame instead of killing the watcher. Same reasoning as
~/claude-work/system/infra/plots/token_usage_watcher.py, which this is modelled on.

Usage: python3 ~/claude-work/system/infra/plots/agents_plot_watcher.py [--interval 60] [--hours 6] [--agent-hours 3] [--out PATH]
Stop with Ctrl+C. Background it with:
  nohup python3 ~/claude-work/system/infra/plots/agents_plot_watcher.py > /tmp/agents_plot_watcher.out 2>&1 &
"""
import argparse
import os
import subprocess
import sys
import time
from datetime import datetime

PLOTTER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agents_plot.py")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=float, default=60.0)
    ap.add_argument("--hours", type=float, default=6.0)
    ap.add_argument("--agent-hours", type=float, default=3.0)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    cmd = [sys.executable, PLOTTER, "--hours", str(a.hours), "--agent-hours", str(a.agent_hours)]
    if a.out:
        cmd += ["--out", a.out]
    print(f"agents_plot_watcher: {' '.join(cmd)} каждые {a.interval:g} с", flush=True)

    fails = 0
    while True:
        start = time.time()
        ts = datetime.now().strftime("%H:%M:%S")
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                fails = 0
                out = r.stdout.strip().splitlines()
                print(f"[{ts}] {out[-1] if out else 'ok'}", flush=True)
            else:
                fails += 1
                err = (r.stderr.strip().splitlines() or ["<без stderr>"])[-1]
                print(f"[{ts}] отрисовка не удалась (код {r.returncode}, подряд {fails}): {err}", flush=True)
        except subprocess.TimeoutExpired:
            fails += 1
            print(f"[{ts}] отрисовка не уложилась в 60 с (подряд {fails})", flush=True)
        except KeyboardInterrupt:
            print("agents_plot_watcher: остановлен")
            return 0
        except Exception as e:                      # noqa: BLE001 — watcher must outlive any error
            fails += 1
            print(f"[{ts}] непредвиденная ошибка (подряд {fails}): {e!r}", flush=True)
        try:
            time.sleep(max(0.0, a.interval - (time.time() - start)))
        except KeyboardInterrupt:
            print("agents_plot_watcher: остановлен")
            return 0


if __name__ == "__main__":
    sys.exit(main())
