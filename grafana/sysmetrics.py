#!/usr/bin/env python3
"""sysmetrics — нагрузка на железо машин (CPU, GPU, RAM, диск) для Grafana (fixer-3, 2026-11-12, слово пользователя).
Раз в INTERVAL с снимает метрики с каждой машины (хаб — локально, остальные — по ssh, ТОЛЬКО чтение: /proc, df, nvidia-smi;
Windows — PowerShell, -EncodedCommand), копит историю в sysmetrics.jsonl (HOURS_KEEP ч) и отдаёт на :8771
  GET /m?metric=cpu|mem|disk|gpu|gpumem|gputemp|gpufan|gpupower|cputemp|mbtemp|disktemp|fans&from=<мс>  ->  [{t, series, v}]   (series — имя машины, у многокарточных "имя:i")
Машина не ответила — точки нет (дыра на графике). Запуск: hub_services.sh. Добавить машину — в MACHINES ниже."""
import base64, json, os, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
STORE = os.path.join(HERE, "sysmetrics.jsonl")
INTERVAL = 15
HOURS_KEEP = 72
PORT = 8771
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"]
# kind: linux | windows; ssh — аргументы (None = локально)
def _machines():
    """Machines come from ~/claude-work/system/infra/machines/machines.json: this machine (by hostname / CHAIN_MACHINE)
    is sampled locally, the others over ssh using the alias from this machine's "ssh" map; "kind": "windows" -> PowerShell."""
    import socket
    try:
        mj = json.load(open(os.path.expanduser("~/claude-work/system/infra/machines/machines.json")))["machines"]
    except Exception:
        return {"local": {"kind": "linux", "ssh": None}}
    me = os.environ.get("CHAIN_MACHINE") or next((n for n, m in mj.items() if socket.gethostname() in m.get("hostnames", [])), None)
    out = {}
    for n, m in mj.items():
        if n == me:
            out[n] = {"kind": m.get("kind", "linux"), "ssh": None}
        elif (mj.get(me, {}).get("ssh") or {}).get(n):
            a = mj[me]["ssh"][n].split()
            out[n] = {"kind": m.get("kind", "linux"), "ssh": a[1:] if a[0] == "ssh" else a}
    return out or {"local": {"kind": "linux", "ssh": None}}


MACHINES = _machines()

LINUX = r"""head -1 /proc/stat; grep -E '^(MemTotal|MemAvailable):' /proc/meminfo; echo DF; df -P -B1 / | tail -1; echo GPU
nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,fan.speed,power.draw --format=csv,noheader,nounits 2>/dev/null
echo TEMP
for d in /sys/class/hwmon/hwmon*; do n=$(cat $d/name 2>/dev/null); case "$n" in
 k10temp|coretemp|zenpower) k=cpu;; nct*|it87*|asus_wmi_sensors|asusec|acpitz) k=mb;; *) continue;; esac
 for f in $d/temp*_input; do [ -r "$f" ] || continue; l=$(cat ${f%_input}_label 2>/dev/null)
  case "$k:$l" in cpu:Tctl|cpu:Package*|cpu:Tdie) echo "$k $(cat $f)";; cpu:*) ;; *) echo "$k $(cat $f)";; esac; done; done; true"""

WIN_PS = r"""
$ErrorActionPreference='SilentlyContinue'
$o=Get-CimInstance Win32_OperatingSystem
$c=(Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average
$d=Get-PSDrive -Name C
$g=@(& nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,fan.speed,power.draw --format=csv,noheader,nounits 2>$null)
@{cpu=[double]$c;memtot=[double]$o.TotalVisibleMemorySize*1024;memav=[double]$o.FreePhysicalMemory*1024;dused=[double]$d.Used;dfree=[double]$d.Free;gpu=$g} | ConvertTo-Json -Compress
"""

_prev_cpu = {}
LOCK = threading.Lock()
DATA = []  # [{t, m, cpu, mem, disk, gpus:[[util,memused,memtot,temp],...]}]


def run(m, cmd_local, win=False):
    conf = MACHINES[m]
    if conf["ssh"] is None:
        r = subprocess.run(["bash", "-c", cmd_local], capture_output=True, text=True, errors="replace", timeout=20)
    elif win:
        enc = base64.b64encode(WIN_PS.encode("utf-16-le")).decode()
        r = subprocess.run(SSH + conf["ssh"] + ["powershell -NoProfile -NonInteractive -EncodedCommand " + enc],
                           capture_output=True, text=True, errors="replace", timeout=40)
    else:
        r = subprocess.run(SSH + conf["ssh"] + ["bash -s"], input=cmd_local, capture_output=True, text=True, errors="replace", timeout=30)
    if r.returncode != 0 and not r.stdout.strip():
        raise RuntimeError(r.stderr.strip()[:200] or f"rc={r.returncode}")
    return r.stdout


def _num(x):
    try:
        return float(x)
    except ValueError:
        return None   # «[N/A]», «[Not Supported]» — датчика нет


def parse_gpus(lines):
    """[util, memused, memtot, temp, fan%, power W]; fan/power — None, если датчика нет (старые записи — 4 поля)."""
    out = []
    for ln in lines:
        p = [x.strip() for x in ln.split(",")]
        if len(p) >= 4:
            v = [_num(x) for x in p[:6]]
            if None in v[:4]:
                continue
            v += [None] * (6 - len(v))
            out.append(v)
    return out


def sample_linux(m):
    out = run(m, LINUX)
    ls = out.splitlines()
    cpu = ls[0].split()[1:]
    vals = list(map(int, cpu)); idle = vals[3] + vals[4]; tot = sum(vals)
    prev = _prev_cpu.get(m); _prev_cpu[m] = (idle, tot)
    cpu_pct = None if not prev or tot == prev[1] else 100.0 * (1 - (idle - prev[0]) / (tot - prev[1]))
    mt = int(next(l for l in ls if l.startswith("MemTotal")).split()[1]) * 1024
    ma = int(next(l for l in ls if l.startswith("MemAvailable")).split()[1]) * 1024
    i = ls.index("DF"); df = ls[i + 1].split(); disk = 100.0 * int(df[2]) / (int(df[2]) + int(df[3]))
    gpus = parse_gpus(ls[ls.index("GPU") + 1:])
    rec = {"cpu": cpu_pct, "mem": 100.0 * (1 - ma / mt), "disk": disk, "gpus": gpus}
    if "TEMP" in ls:   # hwmon, только чтение; нет датчика (VM, нет драйвера платы) — поля нет, точки на графике нет
        t = {"cpu": [], "mb": []}
        for ln in ls[ls.index("TEMP") + 1:]:
            p = ln.split()
            if len(p) == 2 and p[0] in t and p[1].lstrip("-").isdigit() and 0 < int(p[1]) < 150000:
                t[p[0]].append(int(p[1]) / 1000.0)
        if t["cpu"]:
            rec["cputemp"] = t["cpu"][0]   # Tctl/Package — первое значение
        if t["mb"]:
            rec["mbtemp"] = max(t["mb"])
    return rec


def _val(txt):
    """«45,0 °C» / «1200 RPM» -> float; нет числа — None."""
    import re
    m = re.search(r"-?\d+(?:[.,]\d+)?", txt or "")
    return float(m.group(0).replace(",", ".")) if m else None


def parse_lhm(tree):
    """LibreHardwareMonitor /data.json (дерево Text/Children/Value/ImageURL: Computer → железо → «Temperatures»/«Fans» → датчик).
    -> {"cputemp", "mbtemp", "disktemp", "fans": [[имя, RPM], …]}. CPU: «Package» (иначе максимум), плата и диски — максимум датчиков узла.
    Узел железа определяем по ImageURL (cpu/mainboard/hdd/gpu); вентиляторы — все узлы, имя «<железо>/<датчик>»."""
    t = {"cpu": [], "cpupkg": [], "mb": [], "disk": []}; fans = []

    def kind(n):
        u = (n.get("ImageURL") or "").lower()
        for k, key in (("cpu", "cpu"), ("mainboard", "mb"), ("hdd", "disk"), ("nvme", "disk"), ("ssd", "disk")):
            if k in u:
                return key
        return None

    def walk(n, hw=None, cat=None):
        txt = n.get("Text") or ""
        ch = n.get("Children") or []
        if ch:
            u = (n.get("ImageURL") or "").lower()
            if u and "computer" not in u and txt not in ("Temperatures", "Fans"):
                hw = (txt, kind(n))
            c = txt if txt in ("Temperatures", "Fans") else cat
            for x in ch:
                walk(x, hw, c)
        elif hw and cat:
            v = _val(n.get("Value"))
            if v is None:
                return
            if cat == "Temperatures" and hw[1]:
                t[hw[1]].append(v)
                if hw[1] == "cpu" and "package" in txt.lower():
                    t["cpupkg"].append(v)
            elif cat == "Fans":
                fans.append([f"{hw[0]}/{txt}", v])

    walk(tree)
    out = {"fans": fans}
    if t["cpupkg"] or t["cpu"]:
        out["cputemp"] = t["cpupkg"][0] if t["cpupkg"] else max(t["cpu"])
    if t["mb"]:
        out["mbtemp"] = max(t["mb"])
    if t["disk"]:
        out["disktemp"] = max(t["disk"])
    return out


_lhm_next = {}   # машина -> время следующей попытки (LHM может быть не установлен — не долбим ssh каждые 15 с)


def sample_lhm(m):
    if time.time() < _lhm_next.get(m, 0):
        return {}
    r = subprocess.run(SSH + MACHINES[m]["ssh"] + ["curl.exe -s -m 5 http://127.0.0.1:8085/data.json"], capture_output=True, text=True, errors="replace", timeout=30)
    try:
        d = parse_lhm(json.loads(r.stdout))
    except ValueError:
        _lhm_next[m] = time.time() + 300   # веба нет — повторить через 5 мин
        return {}
    return {k: v for k, v in d.items() if v or v == 0}


def sample_windows(m):
    """pc2: GPU — nvidia-smi по ssh (быстро, без админа, всегда); cpu/mem/disk — C:\\claude-work\\Shared\\hwmon.ps1 (агент VPN; Get-CimInstance
    Win32_OperatingSystem из-под claudework запрещён), он флакует (Add-Type) — тогда запись без cpu/mem/disk, но с GPU."""
    import re
    rec = {"cpu": None, "mem": None, "disk": None, "gpus": []}
    r = subprocess.run(SSH + MACHINES[m]["ssh"] + ["nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,fan.speed,power.draw "
                       "--format=csv,noheader,nounits"], capture_output=True, text=True, errors="replace", timeout=40)
    rec["gpus"] = parse_gpus(r.stdout.splitlines()) if r.returncode == 0 else []
    try:
        r = subprocess.run(SSH + MACHINES[m]["ssh"] + ["powershell -NoProfile -ExecutionPolicy Bypass -File C:\\claude-work\\Shared\\hwmon.ps1"],
                           capture_output=True, text=True, errors="replace", timeout=40)
        out = r.stdout
        rec["cpu"] = float(re.search(r"cpu total:\s*([\d.,]+)", out).group(1).replace(",", "."))
        rec["mem"] = float(re.search(r"ram\s*:\s*([\d.,]+)%", out).group(1).replace(",", "."))
        fr, tot = map(float, re.search(r"disk C:\s*:\s*free\s*([\d.,]+)\s*/\s*([\d.,]+)", out).groups())
        rec["disk"] = 100.0 * (1 - fr / tot)
    except Exception as e:
        if not rec["gpus"]:
            raise
        print(time.strftime("%F %T"), m, "hwmon.ps1 FAIL (GPU есть)", repr(e)[:100], flush=True)
    try:
        rec.update(sample_lhm(m))   # температуры CPU/платы/дисков и вентиляторы — если на ПК стоит LHM (веб 127.0.0.1:8085)
    except Exception as e:
        print(time.strftime("%F %T"), m, "LHM FAIL", repr(e)[:100], flush=True)
    return rec


def collect_one(m):
    try:
        s = sample_linux(m) if MACHINES[m]["kind"] == "linux" else sample_windows(m)
    except Exception as e:
        print(time.strftime("%F %T"), m, "FAIL", repr(e)[:160], flush=True)
        return
    rec = {"t": int(time.time() * 1000), "m": m, **s}
    with LOCK:
        DATA.append(rec)
        with open(STORE, "a") as fh:
            fh.write(json.dumps(rec) + "\n")


def loop():
    last_trim = 0
    while True:
        t0 = time.time()
        ths = [threading.Thread(target=collect_one, args=(m,)) for m in MACHINES]
        [t.start() for t in ths]; [t.join(60) for t in ths]
        if time.time() - last_trim > 3600:
            last_trim = time.time(); trim()
        time.sleep(max(1, INTERVAL - (time.time() - t0)))


SPOOL = os.path.join(HERE, "laptop_spool.jsonl")  # ноутбук (laptop) сам шлёт строки сюда: laptop_hw.py; хаб до него не ходит


def spool_loop():
    pos = None
    while True:
        try:
            sz = os.path.getsize(SPOOL)
            if pos is None or sz < pos:
                pos = sz if pos is None else 0
            if sz > pos:
                try:
                    with open(SPOOL) as fh:
                        fh.seek(pos); chunk = fh.read(); pos = fh.tell()
                except OSError:
                    pass
                for ln in chunk.splitlines():
                    try:
                        r = json.loads(ln)
                        if r.get("m") and r.get("t"):
                            with LOCK:
                                DATA.append(r)
                                with open(STORE, "a") as sf:
                                    sf.write(json.dumps(r) + "\n")
                    except ValueError:
                        pass
        except OSError:
            pass
        time.sleep(5)


def trim():
    cut = (time.time() - HOURS_KEEP * 3600) * 1000
    with LOCK:
        DATA[:] = [r for r in DATA if r["t"] >= cut]
        tmp = STORE + ".tmp"
        with open(tmp, "w") as fh:
            for r in DATA:
                fh.write(json.dumps(r) + "\n")
        os.replace(tmp, STORE)


def load():
    try:
        cut = (time.time() - HOURS_KEEP * 3600) * 1000
        for ln in open(STORE):
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r["t"] >= cut:
                DATA.append(r)
    except OSError:
        pass


def series(metric, frm):
    rows = []
    with LOCK:
        recs = [r for r in DATA if r["t"] >= frm]
    for r in recs:
        if metric == "fans":
            for name, rpm in r.get("fans") or []:
                rows.append({"t": r["t"], "series": f"{r['m']}:{name}", "v": round(rpm)})
        elif metric in ("cpu", "mem", "disk", "cputemp", "mbtemp", "disktemp"):
            if r.get(metric) is not None:
                rows.append({"t": r["t"], "series": r["m"], "v": round(r[metric], 1)})
        else:
            idx = {"gpu": 0, "gpumem": 1, "gputemp": 3, "gpufan": 4, "gpupower": 5}[metric]
            gs = r.get("gpus") or []
            for i, g in enumerate(gs):
                v = g[idx] if metric != "gpumem" and idx < len(g) else (100.0 * g[1] / g[2] if metric == "gpumem" else None)
                if v is None:
                    continue
                rows.append({"t": r["t"], "series": r["m"] if len(gs) == 1 else f"{r['m']}:{i}", "v": round(v, 1)})
    return rows


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path != "/m":
            self.send_response(404); self.end_headers(); return
        try:
            frm = float(q.get("from", ["0"])[0])
        except ValueError:
            frm = 0
        body = json.dumps(series(q.get("metric", ["cpu"])[0], frm)).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass


if __name__ == "__main__":
    load()
    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=spool_loop, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
