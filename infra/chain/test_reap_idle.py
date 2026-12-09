"""Тест reap_idle: сданная сессия с пустым промптом и 15 мин тишины убирается без порога числа сессий; занятая — PAUSED; без метки — не трогается."""
import os, sys, time, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reap_idle as R

killed, paused = [], []
IDLE = "x\n❯ \n"; BUSY = "work esc to interrupt\n❯ "
R.tmux_sessions = lambda: ["hop-a", "hop-b", "hop-c", "hop-d"]      # всего 4 << прежнего лимита 20
R.has_finished_marker = lambda s: s != "hop-d"
R.capture = lambda s: BUSY if s == "hop-b" else IDLE
R.pause_revived = lambda s: paused.append(s)
orig_run = R.subprocess.run
R.subprocess.run = lambda cmd, *a, **k: killed.append(cmd[-1]) if cmd[:2] == ["tmux", "kill-session"] else None
R.IDLE_GRACE_MIN = 15
for s in ("hop-a", "hop-b", "hop-c", "hop-d"):
    open(f"/tmp/.reap_idle_{s}", "w").write(str(time.time() - 20 * 60 if s != "hop-c" else time.time() - 2 * 60))
try:
    R.main()
finally:
    R.subprocess.run = orig_run
    for s in ("hop-a", "hop-b", "hop-c", "hop-d"):
        try: os.remove(f"/tmp/.reap_idle_{s}")
        except OSError: pass
assert killed == ["hop-a"], killed          # a: 20 мин тишины; c: только 2 мин; d: нет метки
assert paused == ["hop-b"], paused
print("ok reap_idle")

# keep_ сильнее finished_ (fixer-17, 07.12)
killed.clear()
R.tmux_sessions = lambda: ["hop-k"]
R.has_finished_marker = lambda s: True
R.has_keep_marker = lambda s: True
open("/tmp/.reap_idle_hop-k", "w").write(str(time.time() - 60 * 60))
R.subprocess.run = lambda cmd, *a, **k: killed.append(cmd[-1]) if cmd[:2] == ["tmux", "kill-session"] else None
try:
    R.main()
finally:
    R.subprocess.run = orig_run
    for f in ("/tmp/.reap_idle_hop-k", "/tmp/.reap_reason_hop-k"):
        try: os.remove(f)
        except OSError: pass
assert killed == [], killed
print("ok reap_idle keep_ > finished_")
