#!/usr/bin/env python3
"""idle_machines — сторож «железо стоит, а работа идёт» (fixer-13, 2026-11-26, слово пользователя через research-44). Cron раз в 10 мин, без LLM:
  */10 * * * * cd <проект> && python3 ~/claude-work/system/infra/chain/idle_machines.py >> journals/_sentinel/idle_machines.log 2>&1
Простой = GPU util < 5% И нет наших процессов обучения/эвала, ≥ 20 мин подряд → сообщение живому research проекта (send_verified),
повтор не чаще раза в 60 мин. Недоступность — отдельное сообщение (pc2 — один раз за эпизод: комп второго пользователя часто выключен).
Молчит: цепочка не живая (нет research в tmux / CHAIN_STOPPED), PAUSE машины (файл journals/_sentinel/PAUSE_<машина> или последняя
строка «PAUSE <машина> | …» в JOURNAL не «СНЯТА»; снимает только пользователь), pc2 с выключателем расчётов (C:\\claude-work\\STOP).
--dry-run: ничего не слать и не сохранять."""
import base64, json, os, re, subprocess, sys, time
from pathlib import Path

PROJ = Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()).resolve()
SENT = PROJ / "journals" / "_sentinel"
STATE = SENT / "idle_machines_state.json"
MACHINES = {"gpu1": "gpu1", "gpu2": "gpu2", "pc2": "pc2"}   # имя -> ssh-алиас
IDLE_S, REPEAT_S, UTIL_MAX = 20 * 60, 60 * 60, 5
SLACK = 60          # cron стартует не секунда в секунду: «20 мин» не должны превращаться в 30

LINUX = r'''
import os,re,subprocess
u=subprocess.run(["nvidia-smi","--query-gpu=utilization.gpu","--format=csv,noheader,nounits"],capture_output=True,text=True,check=True).stdout.split()
n=0
for p in os.listdir("/proc"):
    if not p.isdigit(): continue
    try:
        a=open("/proc/%s/cmdline"%p,"rb").read().decode(errors="replace").split("\0"); c=os.readlink("/proc/%s/cwd"%p)
    except OSError: continue
    s=" ".join(a)
    if "python" in os.path.basename(a[0]) and re.search(r"-m jbench\.|(train|eval)\w*\.py",s) and "myproject" in c+" "+s: n+=1
print("STAT",max(map(int,u)),n,os.getloadavg()[0])
'''
WIN = r'''
if (Test-Path C:\claude-work\STOP) { "STOPPED"; exit }
$u = (& nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits | ForEach-Object {[int]$_} | Measure-Object -Maximum).Maximum
$n = @(Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object { $_.CommandLine -match 'jbench|(train|eval)\w*\.py' }).Count
$l = (Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Average).Average
"STAT $u $n $l"
'''


def probe(name):
    """{'util','procs','load'} | {'stopped': True} | {'offline': причина}"""
    if name == "pc2":
        cmd, inp = ["powershell -NoProfile -EncodedCommand " + base64.b64encode(WIN.encode("utf-16-le")).decode()], None
    else:
        cmd, inp = ["python3 -"], LINUX
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=25", MACHINES[name]] + cmd, input=inp or "", capture_output=True, text=True, errors="replace", timeout=70)
    except subprocess.TimeoutExpired:
        return {"offline": "ssh таймаут"}
    if "STOPPED" in r.stdout.split():
        return {"stopped": True}
    m = re.search(r"STAT (\d+) (\d+) ([\d.,]*)", r.stdout)
    if not m:
        return {"offline": (r.stderr.strip().splitlines() or [f"rc={r.returncode}"])[-1][:120]}
    return {"util": int(m[1]), "procs": int(m[2]), "load": m[3]}


def paused(name):
    if (SENT / f"PAUSE_{name}").exists():
        return True
    last = None
    try:
        for ln in open(PROJ / ".llm" / "chain" / "JOURNAL.md", encoding="utf-8", errors="replace"):
            m = re.match(rf"PAUSE {re.escape(name)} \| (\S+)", ln)
            if m:
                last = m[1]
    except OSError:
        pass
    return bool(last) and not last.startswith("СНЯТА")


def live_research():
    if (SENT / "CHAIN_STOPPED").exists() or (PROJ / "CHAIN_STOPPED").exists():
        return None
    out = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{session_name} #{pane_current_command}"], capture_output=True, text=True).stdout
    found = []
    for ln in out.splitlines():
        s, _, c = ln.partition(" ")
        m = re.fullmatch(r"hop-(hub-myproject-research-(\d+))", s)
        if m and c not in ("bash", "sh", "zsh") and not (SENT / f"finished_{m[1]}").exists():
            found.append((int(m[2]), m[1]))
    return max(found)[1] if found else None


def step(name, st, r, now):
    """Обновляет st (состояние машины), возвращает текст сообщения или None."""
    if r.get("stopped"):
        st.clear(); return None
    kind = "offline" if "offline" in r else "idle" if r["util"] < UTIL_MAX and r["procs"] == 0 else None
    if kind is None:
        st.clear(); return None
    if st.get("kind") != kind:
        st.clear(); st.update(kind=kind, since=now)
    dur = now - st["since"]
    if dur < IDLE_S - SLACK:
        return None
    if st.get("sent") and (now - st["sent"] < REPEAT_S - SLACK or (kind == "offline" and name == "pc2")):
        return None
    if kind == "offline":
        return f"[idle_machines] {name} недоступна {dur / 60:.0f} мин ({r['offline']}) — состояние железа неизвестно (не «простой»)"
    return f"[idle_machines] {name} простаивает {dur / 60:.0f} мин: GPU {r['util']}%, процессов 0, load {r['load']}"


def main():
    dry = "--dry-run" in sys.argv
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mail"))
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    who = live_research()
    stamp = time.strftime("%F %T")
    if not who:
        print(stamp, "цепочка не живая — молчу")
        if not dry:
            STATE.unlink(missing_ok=True)
        return
    for name in MACHINES:
        if paused(name):
            state.pop(name, None); print(stamp, name, "PAUSE"); continue
        r = probe(name)
        st = state.setdefault(name, {})
        msg = step(name, st, r, time.time())
        print(stamp, name, json.dumps(r, ensure_ascii=False), "->", msg or "-")
        if msg and not dry:
            from send_verified import send_verified
            res = send_verified(who, msg, sender="idle_machines")
            ok = res[0] in (0, True)
            print(stamp, "отправка", who, res)
            if ok:
                st["sent"] = time.time()
    if not dry:
        STATE.write_text(json.dumps(state))


if __name__ == "__main__":
    main()
