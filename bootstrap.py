#!/usr/bin/env python3
"""bootstrap.py — installs RUSK on this machine. Idempotent: re-running breaks nothing and never overwrites your settings.

  python3 bootstrap.py --machine hub [--project myproject] [--accounts .claude,.claude-b] [--install-cron] [--grafana] [--dry-run]
  python3 bootstrap.py --project another --install-cron   # add a project later
  python3 bootstrap.py --check                             # self-check of an existing installation only

What it does (details: BOOTSTRAP.md):
  1. checks dependencies (python3 >= 3.8, git, tmux, claude, crontab; node is not needed);
  2. puts the repo into ~/claude-work/system (copies it there if cloned elsewhere; leaves .git alone);
  3. writes ~/claude-work/config.json and derives machine configs from it: infra/machines/machines.json, accounts/accounts.json,
     agentdeck/machines.json, accounts/claude_settings.json (existing files are NOT overwritten);
  4. statusLine + permissions in every Claude account's settings.json (merged, with a *.rusk-bak-* backup);
  5. ~/agentdeck -> ~/claude-work/system/agentdeck (the deck);
  6. project skeleton ~/claude-work/projects/<project>/ (.llm/chain/TASK, STATUS, PLAN, JOURNAL, corridors.json; journals/_sentinel);
  7. crontab: prints the lines; installs them only with --install-cron (marked "# rusk", never duplicated);
  8. self-check: compile all .py, tests, roster.py show, machine.py.
"""
import argparse, json, os, re, shutil, socket, subprocess, sys, time
from pathlib import Path

HOME = Path.home()
CW = HOME / "claude-work"
SYS = CW / "system"
SRC = Path(__file__).resolve().parent
MARK = "# rusk"
DRY = False


def say(msg):
    print(("[dry-run] " if DRY else "") + msg)


def write_new(path: Path, text: str, what: str):
    if path.exists():
        say(f"exists, left alone: {path}  ({what})")
        return
    say(f"creating: {path}  ({what})")
    if not DRY:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def deps():
    ok = True
    if sys.version_info < (3, 8):
        print("MISSING: python3 >= 3.8"); ok = False
    for b, need in (("git", True), ("tmux", True), ("claude", True), ("crontab", True), ("node", False)):
        p = shutil.which(b) or (str(HOME / ".local/bin" / b) if (HOME / ".local/bin" / b).exists() else None)
        print(f"{'ok ' if p else ('NO ' if need else '—  ')} {b}{'' if p else ('  <- please install' if need else '  (optional)')}")
        ok &= bool(p) or not need
    for mod in ("numpy", "matplotlib", "tqdm"):
        try:
            __import__(mod); print(f"ok  python: {mod}")
        except ImportError:
            print(f"—   python: {mod}  (optional: charts and some tests; Ubuntu/Debian: sudo apt install python3-{mod}, otherwise python3 -m pip install --user {mod})")
    return ok


def layout():
    if SRC == SYS.resolve() if SYS.exists() else False:
        say(f"repo is already in {SYS}")
        return
    say(f"copying {SRC} -> {SYS} (without .git; your local configs are left alone)")
    if DRY:
        return
    SYS.mkdir(parents=True, exist_ok=True)
    shutil.copytree(SRC, SYS, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", "__pycache__"))


def make_config(a):
    cfg_path = CW / "config.json"
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text())
        say(f"using existing {cfg_path}")
        if a.project and a.project not in [p["name"] for p in cfg["projects"]]:
            if not re.fullmatch(r"[a-z0-9]+", a.project):
                sys.exit("--project: lowercase latin letters and digits only, no hyphens")
            cfg["projects"].append({"name": a.project, "path": f"~/claude-work/projects/{a.project}"})
            say(f"adding project {a.project} to {cfg_path}")
            if not DRY:
                cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    else:
        if not a.machine:
            sys.exit("--machine is required on the first run; --project can be added later by running again")
        if not re.fullmatch(r"[a-z0-9]+", a.machine) or (a.project and not re.fullmatch(r"[a-z0-9]+", a.project)):
            sys.exit("--machine and --project: lowercase latin letters and digits only, no hyphens (they are part of agent names)")
        dirs = [d.strip() for d in (a.accounts or ".claude").split(",") if d.strip()]
        cfg = {"machine": a.machine, "hostname": socket.gethostname(), "home": "~",
               "accounts": [{"id": i + 1, "config_dir": d, "label": f"acc{i + 1}", "default": d == ".claude", "enabled": True}
                            for i, d in enumerate(dirs)],
               "projects": [{"name": a.project, "path": f"~/claude-work/projects/{a.project}"}] if a.project else [],
               "deck": {"listen": "127.0.0.1:8765", "autostart": True}}
        if not any(x["default"] for x in cfg["accounts"]):
            cfg["accounts"][0]["default"] = True
        write_new(cfg_path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", "main config of this installation")
    return cfg


def derived(cfg):
    m, host = cfg["machine"], cfg["hostname"]
    write_new(SYS / "infra/machines/machines.json", json.dumps({"machines": {m: {
        "hostnames": [host], "master": True, "slave": True, "root": "~/claude-work", "ssh": {}}}}, ensure_ascii=False, indent=2) + "\n",
        "chain machines (machine.py)")
    accs = []
    for x in cfg["accounts"]:
        accs.append({"id": x["id"], "config_dir": x["config_dir"], "label": x["label"],
                     "hint": None if x.get("default") else x["config_dir"].lstrip(".").replace("claude-", ""),
                     "default": bool(x.get("default")), "enabled": x.get("enabled", True)})
    ex = json.loads((SYS / "infra/accounts/accounts.example.json").read_text()) if (SYS / "infra/accounts/accounts.example.json").exists() else {}
    write_new(SYS / "accounts/accounts.json", json.dumps({"defaults": ex.get("defaults", {}), "accounts": accs},
              ensure_ascii=False, indent=2) + "\n", "Claude accounts (pick_account.py, account_watchdog.py)")
    write_new(SYS / "agentdeck/machines.json", json.dumps({"listen": cfg.get("deck", {}).get("listen", "127.0.0.1:8765"),
              "machines": [{"name": m, "hostname": host}]}, ensure_ascii=False, indent=2) + "\n", "deck machines")
    tpl = SYS / "infra/claude/claude_settings.example.json"
    if tpl.exists():
        write_new(SYS / "accounts/claude_settings.json", tpl.read_text().replace("__HOME__", str(HOME)), "shared Claude Code settings")


def merge_settings(cfg):
    shared_p = SYS / "accounts/claude_settings.json"
    shared = json.loads(shared_p.read_text()) if shared_p.exists() else \
        json.loads((SYS / "infra/claude/claude_settings.example.json").read_text().replace("__HOME__", str(HOME)))
    sl_src = SYS / "infra/claude/statusline.py"; sl_dst = HOME / ".claude/statusline.py"
    if not (sl_dst.exists() or sl_dst.is_symlink()):
        say(f"link {sl_dst} -> {sl_src}")
        if not DRY:
            sl_dst.parent.mkdir(parents=True, exist_ok=True); sl_dst.symlink_to(sl_src)
    for x in cfg["accounts"]:
        f = HOME / x["config_dir"] / "settings.json"
        cur = json.loads(f.read_text()) if f.exists() else {}
        new = dict(cur)
        new["statusLine"] = shared["statusLine"]
        allow = list(dict.fromkeys(cur.get("permissions", {}).get("allow", []) + shared["permissions"]["allow"]))
        new["permissions"] = {**cur.get("permissions", {}), "allow": allow}
        if "autoMode" not in cur:
            new["autoMode"] = shared["autoMode"]
        if new == cur:
            say(f"settings already fine: {f}"); continue
        say(f"updating {f} (statusLine, permissions.allow{', autoMode' if 'autoMode' not in cur else ''})")
        if not DRY:
            f.parent.mkdir(parents=True, exist_ok=True)
            if f.exists():
                shutil.copy2(f, f.with_name(f"settings.json.rusk-bak-{time.strftime('%Y%m%d-%H%M%S')}"))
            f.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n")


def deck_link():
    link = HOME / "agentdeck"
    if link.exists() or link.is_symlink():
        say(f"exists: {link}"); return
    say(f"link {link} -> {SYS / 'agentdeck'}")
    if not DRY:
        link.symlink_to(SYS / "agentdeck")


GRAFANA_VER = "11.2.0"   # плагин infinity 3.7.1 (4.x требует Grafana >= 11.6)


def grafana():
    """Grafana for the deck's "Graphs" tab: download the official tarball into ~/grafana, add our feeders/dashboards
    (from <repo>/grafana), install the Infinity datasource plugin, build dashboards, start everything via hub_services.sh."""
    import tarfile, urllib.request
    G = HOME / "grafana"; gdir = G / f"grafana-v{GRAFANA_VER}"
    if G.exists() and any(G.iterdir()) and not (G / ".rusk").exists():
        print(f"Grafana: {G} already exists and was not installed by RUSK — left alone (move it away to install ours)"); return
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine)
    if not gdir.exists():
        if not arch:
            print(f"Grafana: unsupported CPU {os.uname().machine}, skipped"); return
        url = f"https://dl.grafana.com/oss/release/grafana-{GRAFANA_VER}.linux-{arch}.tar.gz"
        say(f"downloading {url} (~120 MB) -> {G}")
        if DRY:
            return
        G.mkdir(parents=True, exist_ok=True)
        tgz = G / "grafana.tar.gz"
        urllib.request.urlretrieve(url, tgz)
        with tarfile.open(tgz) as t:
            t.extractall(G)
        tgz.unlink()
    else:
        say(f"Grafana already in {gdir}")
    if DRY:
        return
    (G / ".rusk").write_text("installed by RUSK bootstrap.py --grafana\n")
    for d in ("dash", "data", "plugins"):
        (G / d).mkdir(parents=True, exist_ok=True)
    src = SYS / "grafana"
    for f in sorted(src.rglob("*")):
        if not f.is_file():
            continue
        dst = G / f.relative_to(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        text = f.read_text(encoding="utf-8").replace("__HOME__", str(HOME))
        if f.suffix in (".ini", ".yaml"):
            write_new(dst, text, "Grafana config")
        else:
            dst.write_text(text, encoding="utf-8"); dst.chmod(f.stat().st_mode & 0o777)   # code: always the repo's version
    if not (G / "plugins" / "yesoreyeram-infinity-datasource").exists():
        say("installing Grafana plugin yesoreyeram-infinity-datasource 3.7.1")
        subprocess.run([str(gdir / "bin" / "grafana"), "cli", "--homepath", str(gdir), "--pluginsDir", str(G / "plugins"),
                        "plugins", "install", "yesoreyeram-infinity-datasource", "3.7.1"], check=False)
    subprocess.run([sys.executable, "mkhw.py"], cwd=G, check=False)
    say("starting deck / Grafana / feeders (infra/chain/hub_services.sh)")
    subprocess.run(["bash", str(SYS / "infra/chain/hub_services.sh")], check=False)
    time.sleep(8)
    up = subprocess.run(["bash", "-c", "ss -ltn | grep -c '127.0.0.1:3000 '"], capture_output=True, text=True).stdout.strip()
    print(f"Grafana :3000 {'listening' if up not in ('', '0') else 'NOT listening yet (see ~/grafana/grafana.log)'};"
          " in the deck: the 📈 Graphs tab, or http://localhost:8765/grafana/")


def project(cfg):
    for p in cfg["projects"]:
        root = Path(os.path.expanduser(p["path"]))
        tpl = SYS / "templates/project/.llm/chain"
        for f in sorted(tpl.iterdir()):
            write_new(root / ".llm/chain" / f.name, f.read_text().replace("<PROJECT>", p["name"]), f"project {p['name']}")
        for d in ("journals/_sentinel", ".llm/roles", ".llm/chain/history", ".llm/chain/knowledge", ".llm/context"):
            if not (root / d).exists():
                say(f"folder {root / d}")
                if not DRY:
                    (root / d).mkdir(parents=True, exist_ok=True)


def cron_lines(cfg):
    py = shutil.which("python3") or "/usr/bin/python3"
    out = []
    for p in cfg["projects"]:
        d = os.path.expanduser(p["path"])
        out += [f"@reboot sleep 120 && /bin/bash {SYS}/infra/chain/autostart_chain.sh {d} >> {d}/journals/_sentinel/autostart.log 2>&1 {MARK}",
                f"*/5 * * * * /bin/bash {SYS}/infra/chain/autostart_chain.sh {d} >> {d}/journals/_sentinel/autostart.log 2>&1 {MARK}",
                f"*/5 * * * * cd {d} && /usr/bin/timeout -k 10 240 {py} {SYS}/infra/chain/reap_idle.py >> journals/_sentinel/reap_idle.log 2>&1 {MARK}",
                f"*/5 * * * * cd {d} && /usr/bin/timeout -k 10 240 {py} {SYS}/infra/accounts/account_watchdog.py >> journals/_sentinel/account_watchdog.log 2>&1 {MARK}"]
    return out


def cron(cfg, install):
    lines = cron_lines(cfg)
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout if shutil.which("crontab") else ""
    todo = [l for l in lines if l not in cur]
    print("\ncrontab (chain service lines):" + ("" if todo else " already installed"))
    for l in todo:
        print("  " + l)
    if todo and install and not DRY:
        subprocess.run(["crontab", "-"], input=cur + ("" if cur.endswith("\n") or not cur else "\n") + "\n".join(todo) + "\n", text=True, check=True)
        print("  -> installed")
    elif todo:
        print("  (not installed: needs --install-cron — ask the human first)")


def check():
    bad = 0
    for p in sorted(SYS.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        try:
            compile(p.read_text(encoding="utf-8"), str(p), "exec")
        except (SyntaxError, UnicodeDecodeError) as e:
            print(f"DOES NOT COMPILE {p}: {e}"); bad += 1
    print(f".py compile: {'ok' if not bad else f'{bad} errors'}")
    tests = sorted(SYS.glob("infra/*/test_*.py"))
    failed, skipped = [], []
    for t in tests:
        r = subprocess.run([sys.executable, str(t)], cwd=t.parent, capture_output=True, text=True, timeout=300)
        if r.returncode and "ModuleNotFoundError" in r.stderr:
            print(f"test skipped {t.name}: {r.stderr.strip().splitlines()[-1]}"); skipped.append(t.name); continue
        if r.returncode:
            failed.append(t.name); print(f"TEST FAILED {t.name}:\n{(r.stdout + r.stderr)[-800:]}")
    print(f"tests: {len(tests) - len(failed) - len(skipped)}/{len(tests)} ok" + (f", {len(skipped)} skipped (optional module missing)" if skipped else ""))
    cfg_p = CW / "config.json"
    for x in (json.loads(cfg_p.read_text())["accounts"] if cfg_p.exists() else []):
        f = HOME / x["config_dir"] / "settings.json"
        try:
            sl = json.loads(f.read_text()).get("statusLine", {}).get("command", "")
        except (OSError, ValueError):
            sl = ""
        if "statusline.py" in sl:
            print(f"account {x['config_dir']}: statusLine ok")
        else:
            bad += 1
            print(f"account {x['config_dir']}: NO statusLine -> usage_log.jsonl is not written, agents can't see their ctx/limits.\n"
                  f"  An agent may not be allowed to edit its own account settings; the human runs (backup + shared settings):\n"
                  f"  cp {f} ~/claude_settings_backup_{x['config_dir'].lstrip('.')}_$(date +%F).json 2>/dev/null; "
                  f"ln -sfn {SYS}/accounts/claude_settings.json {f}")
    for cmd in (["infra/machines/machine.py"], ["infra/chain/roster.py", "show"]):
        r = subprocess.run([sys.executable, str(SYS / cmd[0]), *cmd[1:]], capture_output=True, text=True)
        print(f"{' '.join(cmd)}: {'ok' if r.returncode == 0 else 'ERROR'} {(r.stdout or r.stderr).strip()[:300]}")
        bad += r.returncode != 0
    return bad + len(failed)


def main():
    global DRY
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--machine"); ap.add_argument("--project"); ap.add_argument("--accounts")
    ap.add_argument("--install-cron", action="store_true"); ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--grafana", action="store_true", help="also install Grafana dashboards (tokens, limits, machines) for the deck")
    a = ap.parse_args(); DRY = a.dry_run
    if a.check:
        sys.exit(1 if check() else 0)
    print("== dependencies");
    if not deps():
        sys.exit("install what is missing and run again")
    print("== layout"); layout()
    print("== configs"); cfg = make_config(a)
    if DRY and not (CW / "config.json").exists():
        print(json.dumps(cfg, ensure_ascii=False, indent=2)); return
    derived(cfg)
    print("== Claude Code: statusLine and permissions"); merge_settings(cfg)
    print("== deck"); deck_link()
    if a.grafana:
        print("== Grafana"); grafana()
    print("== project"); project(cfg)
    cron(cfg, a.install_cron)
    if DRY:
        return
    print("\n== self-check"); bad = check()
    if not cfg["projects"]:
        print("\n== next\nDeck: python3 ~/agentdeck/deck.py serve\nNo project yet: python3 ~/claude-work/system/bootstrap.py --project <name> [--install-cron]")
        sys.exit(1 if bad else 0)
    p = cfg["projects"][-1]; m = cfg["machine"]; d = os.path.expanduser(p["path"])
    print(f"""
== next
Deck:      python3 ~/agentdeck/deck.py serve   -> http://localhost:8765/#t=$(cat ~/.agentdeck/token)
First agent (dispatcher) of project {p['name']}:
  tmux new-session -d -s hop-{m}-{p['name']}-dispatcher-1 -c {d} claude
  tmux send-keys -t hop-{m}-{p['name']}-dispatcher-1 -l "You are {m}-{p['name']}-dispatcher-1. Read ~/claude-work/system/llm/routines/DISPATCHER_ROUTINE.md and do its start section (§Старт)."
  tmux send-keys -t hop-{m}-{p['name']}-dispatcher-1 Enter
First fill in {d}/.llm/chain/TASK.md (the project goal).
""")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
