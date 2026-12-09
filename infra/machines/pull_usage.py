#!/usr/bin/env python3
"""pull_usage — хаб тянет usage_log.jsonl агентов с удалённых машин (vps1, vps2, …) в общий лог для Grafana/деки.

statusline.py на машине пишет <проект>/.claude/usage_log.jsonl ТАМ; на хаб это само не попадает (нет общей ФС). Здесь: по ssh читаем
НОВЫЕ целые строки всех ~/claude-work/projects/*/.claude/usage_log.jsonl (курсор по байтам в ~/.agentdeck/usage_pull_pos.json)
и дописываем в <главный проект Grafana>/.claude/usage_log_<машина>.jsonl — его подмешивает agents_plot.py (как usage_log_laptop.jsonl).
Имена аккаунтов: accounts.json → machine_aliases[<машина>] (каталог конфига машины → аккаунт хаба), иначе на графиках будут «чужие» акки.

  python3 pull_usage.py [машина ...]      # по умолчанию — все ssh-машины деки (кроме hub, gpu1); ssh-алиас берётся из agentdeck/machines.json
Запускается из hub_services.sh (cron */5 через autostart_chain.sh), под flock. Пишет «ничего нового» молча.
"""
import json, os, subprocess, sys
from pathlib import Path

SYS = Path(__file__).resolve().parents[2]
MAIN = Path(os.environ.get("CHAIN_PROJECT") or Path.home() / "claude-work/projects/myproject")   # главный проект feeder.py
POS = Path.home() / ".agentdeck" / "usage_pull_pos.json"
MAX = 4_000_000   # байт за один заход на файл


def alias_of(machine):
    try:
        return json.load(open(SYS / "accounts" / "accounts.json", encoding="utf-8")).get("machine_aliases", {}).get(machine) or {}
    except Exception:
        return {}


def ssh(host, cmd):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)


def pull(machine, host, pos):
    r = ssh(host, "find $HOME/claude-work/projects -maxdepth 6 -path '*/.claude/usage_log.jsonl' 2>/dev/null; true")
    if r.returncode != 0:
        print(f"{machine}: ssh/find rc={r.returncode} {r.stderr.decode()[:120]}"); return 0
    out, n = MAIN / ".claude" / f"usage_log_{machine}.jsonl", 0
    al = alias_of(machine)
    for f in r.stdout.decode().split():
        off = pos.setdefault(machine, {}).get(f, 0)
        c = ssh(host, f"s=$(stat -c %s {f}); if [ $s -lt {off} ]; then echo RESET; else tail -c +{off + 1} {f} | head -c {MAX}; fi")
        data = c.stdout
        if data.startswith(b"RESET\n"):
            pos[machine][f] = 0; continue
        end = data.rfind(b"\n") + 1          # только целые строки
        if end <= 0:
            continue
        lines = []
        for ln in data[:end].decode(errors="replace").splitlines():
            try:
                d = json.loads(ln)
                if d.get("account") in al:
                    d["account"] = al[d["account"]]
                lines.append(json.dumps(d, ensure_ascii=False))
            except ValueError:
                lines.append(ln)
        with open(out, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        pos[machine][f] = off + end; n += len(lines)
    return n


def main():
    mj = {m["name"]: m for m in json.load(open(SYS / "agentdeck" / "machines.json", encoding="utf-8"))["machines"]}
    names = sys.argv[1:] or [n for n, m in mj.items() if m.get("ssh") and n not in ("hub", "gpu1")]   # все ssh-машины деки, кроме хаба и gpu1
    POS.parent.mkdir(exist_ok=True)
    try:
        pos = json.load(open(POS))
    except Exception:
        pos = {}
    for m in names:
        host = (mj.get(m) or {}).get("ssh")
        if not host:
            print(f"{m}: нет ssh в machines.json"); continue
        try:
            n = pull(m, host, pos)
        except Exception as e:
            print(f"{m}: {e!r}"); continue
        if n:
            print(f"{m}: +{n} строк → usage_log_{m}.jsonl")
    tmp = POS.with_suffix(".tmp"); tmp.write_text(json.dumps(pos)); os.replace(tmp, POS)


if __name__ == "__main__":
    main()
