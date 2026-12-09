#!/usr/bin/env python3
"""Mass resurrection of chain agents after the tmux server / all sessions died
(hub 2026-10-19 19:16: OOM killer took `systemd --user`, tmux + every claude died;
crontab survives — it is system cron — so pulses keep ticking, only the sessions are gone).

Run from the project folder (cwd = where journals/_sentinel lives):
    python3 ~/claude-work/system/infra/chain/resurrect.py --dry-run     # show the plan
    python3 ~/claude-work/system/infra/chain/resurrect.py               # do it

For each journals/_sentinel/sid_<role>-<name>.txt:
  * skip if tmux session hop-<name> is alive, or finished_<name> marker exists (handed off);
  * skip if the transcript <sid>.jsonl is not found in any ~/.claude*/projects/*/ (account is
    detected by WHERE the transcript lives; CLAUDE_CONFIG_DIR is set to that dir) or is older
    than --since hours (default 12) and the name has no pulse line in crontab;
  * cwd and model are read from the transcript; resume = `claude --resume <sid>` in tmux
    session hop-<name> (same name as before; `-n`/`--remote-control` like the dispatcher spawn).
Order: dispatcher, fixer, research, searcher, worker. Staggered (--gap s) and capped by free RAM
(--min-avail-mb) and by --max live claude: a mass start is exactly what caused the OOM.
Pulses: not touched (system cron survived); names that should have one but have no crontab line
are only reported, with the line to add.
"""
import argparse, glob, json, os, re, shlex, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from trust_dir import trust

SENT = "journals/_sentinel"
ORDER = ["dispatcher", "fixer", "research", "searcher", "worker"]
HOME = os.path.expanduser("~")
CLAUDE_BIN = os.path.expanduser("~/.local/bin/claude")   # tmux-сервер может не иметь ~/.local/bin в PATH (24.11) — голый `claude` молча не находится


def disabled_cfgs():
    """config_dir (абсолютные) аккаунтов с enabled=false: на них не воскрешаем (слово пользователя 24.11: акк4 выключен)."""
    try:
        acc = json.load(open(os.path.expanduser("~/claude-work/system/accounts/accounts.json")))["accounts"]
        return {os.path.join(HOME, a["config_dir"]) for a in acc if not a.get("enabled", True)}
    except Exception:
        return set()


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout


def live_tmux():
    return set(sh("tmux ls -F '#{session_name}' 2>/dev/null").split())


def n_claude():
    return len(sh("pgrep -u $(id -u) -x claude").split())


def mem_avail_mb():
    for l in open("/proc/meminfo"):
        if l.startswith("MemAvailable"):
            return int(l.split()[1]) // 1024
    return 0


def find_transcript(sid):
    hits = glob.glob(f"{HOME}/.claude*/projects/*/{sid}.jsonl")
    return max(hits, key=os.path.getmtime) if hits else None


def probe(path):
    """cwd and last assistant model from the transcript (cheap: head + tail)."""
    cwd = model = None
    with open(path, "rb") as f:
        for _ in range(40):
            l = f.readline()
            if not l:
                break
            m = re.search(rb'"cwd":"([^"]+)"', l)
            if m:
                cwd = m.group(1).decode()
                break
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 400000))
        tail = f.read().decode("utf8", "ignore")
    ms = re.findall(r'"model":"(claude-[a-z0-9-]+)"', tail)
    if ms:
        m = ms[-1]
        model = "opus" if "opus" in m else "fable" if "fable" in m else "haiku" if "haiku" in m else "sonnet"
    return cwd, model


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--since", type=float, default=12, help="hours: transcript newer than this counts as 'worked'")
    ap.add_argument("--gap", type=float, default=25, help="seconds between starts")
    ap.add_argument("--min-avail-mb", type=int, default=1500)
    ap.add_argument("--max", type=int, default=20, help="stop when this many claude processes are live")
    ap.add_argument("--only", help="comma list of names (without hop-) to resurrect")
    ap.add_argument("--msg", default="Ты воскрешён через claude --resume после падения tmux-сервера хаба (resurrect.py). "
                    "Проверь свой пульс в crontab (crontab -l | grep <имя>), сверься с журналом и своим HANDOFF/задачей и продолжай с того же места.")
    a = ap.parse_args()

    cron = sh("crontab -l 2>/dev/null")
    alive = live_tmux()
    only = set(a.only.split(",")) if a.only else None
    plan, skipped = [], []
    for p in sorted(glob.glob(f"{SENT}/sid_*.txt")):
        stem = os.path.basename(p)[4:-4]                    # <role>-<name>
        role, name = stem.split("-", 1)
        if only and name not in only:
            continue
        sid = open(p).read().strip()
        tr = find_transcript(sid) if sid else None
        pulse = name in cron
        if f"hop-{name}" in alive:
            skipped.append((name, "tmux жив")); continue
        if os.path.exists(f"{SENT}/finished_{name}"):
            skipped.append((name, "finished-метка")); continue
        if not tr:
            skipped.append((name, "транскрипт не найден")); continue
        age_h = (time.time() - os.path.getmtime(tr)) / 3600
        if age_h > a.since and not pulse:
            skipped.append((name, f"давно молчит ({age_h:.0f} ч), пульса нет")); continue
        cfg = tr.split("/projects/")[0]
        if cfg in disabled_cfgs():
            skipped.append((name, f"аккаунт {cfg.replace(HOME + '/', '~/')} выключен (accounts.json enabled=false)")); continue
        cwd, model = probe(tr)
        plan.append(dict(role=role, name=name, sid=sid, cfg=cfg, cwd=cwd or os.getcwd(), model=model or "sonnet",
                         age=age_h, pulse=pulse))
    plan.sort(key=lambda d: (ORDER.index(d["role"]) if d["role"] in ORDER else 9, d["name"]))

    print(f"К воскрешению: {len(plan)}; пропущено: {len(skipped)}; claude живых: {n_claude()}; MemAvailable: {mem_avail_mb()} МБ")
    for n, why in skipped:
        print(f"  - skip {n}: {why}")
    started = 0
    for d in plan:
        cmd = (f"env CLAUDE_CONFIG_DIR={shlex.quote(d['cfg'])} {CLAUDE_BIN} --resume {d['sid']} -n {d['name']} "
               f"--remote-control {d['name']} --permission-mode auto --model {d['model']} "
               f"{'--disable-slash-commands ' if d['role'] == 'worker' else ''}{shlex.quote(a.msg)}")   # worker'ам скиллы не нужны (−6.5k на старте)
        tag = "" if d["pulse"] else "  [нет пульса в crontab — норма только для fixer/dispatcher-idle]"
        print(f"  + {d['name']} ({d['cfg'].replace(HOME + '/', '~/')}, {d['model']}, транскрипт {d['age']:.1f} ч){tag}")
        if a.dry_run:
            continue
        if n_claude() >= a.max or mem_avail_mb() < a.min_avail_mb:
            print(f"    СТОП: claude={n_claude()}/{a.max}, MemAvailable={mem_avail_mb()} МБ < {a.min_avail_mb} — остальные позже (--only)")
            break
        trust(d["cwd"], d["cfg"])
        r = subprocess.run(["tmux", "new-session", "-d", "-s", f"hop-{d['name']}", "-c", d["cwd"], "bash", "-c", cmd])
        started += r.returncode == 0
        if r.returncode == 0:
            try:   # реестр ролей
                import roster
                roster.record(d["cwd"] if os.path.isdir(d["cwd"] + "/journals/_sentinel") else os.getcwd(), d["name"], "resurrected", by="resurrect")
            except Exception as e:
                print(f"    roster: {e!r}")
        time.sleep(a.gap)
    if not a.dry_run:
        print(f"запущено: {started}")


if __name__ == "__main__":
    sys.exit(main())
