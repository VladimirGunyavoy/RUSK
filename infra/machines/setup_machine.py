#!/usr/bin/env python3
"""setup_machine — поставить на новую (ssh-доступную с хаба) машину всё стандартное разом (слово пользователя 16.11:
«на новой машине это должно сразу ставиться»). Идемпотентен: повторный запуск = обновление.

  python3 ~/claude-work/system/infra/machines/setup_machine.py <ssh-алиас> [--home /root] [--no-accounts]

Что делает (процедура — infra-rules/infra.md §Регистрация новой машины):
  1. ~/claude-work/system на машине — tar с хаба (без .git/library/журналов; ключ GitHub на сервер НЕ копируем);
  2. ~/agentdeck → симлинк на ~/claude-work/system/agentdeck;
  3. аккаунты: для КАЖДОГО аккаунта хаба папка ~/.claude-<имя> (.credentials.json + .claude.json, 600); пропуск, если такой email там уже есть;
  4. statusLine (statusline.py из system/infra/claude) в settings.json каждой папки аккаунта — иначе токены агента не видны в деке.
  5. с --name <имя-в-деке>: accounts.json → machine_aliases[<имя>] (каталог конфига машины → аккаунт хаба) — по нему pull_usage.py/agents_plot
     называют аккаунты на графиках; сам сбор usage_log с машины на хаб — pull_usage.py (из hub_services.sh, cron */5), нужна запись машины в agentdeck/machines.json.
НЕ делает (руками/отдельно): запись машины в agentdeck/machines.json (+перезапуск деки) и в infra/machines/machines.json, README машины,
мониторинг (sysmetrics), доверие папкам проекта (дека ставит сама при запуске агента).
"""
import json, os, subprocess, sys
from pathlib import Path

HUB = Path.home()
SYS = HUB / "claude-work" / "system"
sys.path.insert(0, str(SYS / "agentdeck"))
import agent_ops  # noqa: E402


def ssh(host, cmd, inp=None):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd], input=inp, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout.decode()


def main():
    a = sys.argv[1:]
    if not a or a[0].startswith("-"):
        sys.exit(__doc__)
    host = a[0]
    home = a[a.index("--home") + 1] if "--home" in a else ssh(host, "echo $HOME").strip()
    # 1. system
    print(f"[{host}] system → {home}/claude-work/system")
    ssh(host, f"mkdir -p {home}/claude-work")
    tar = subprocess.Popen(["tar", "-c", "--exclude=.git", "--exclude=library", "--exclude=__pycache__", "--exclude=*.bak*", "--exclude=node_modules",
                            "--exclude=journals", "--exclude=legacy-colab", "-C", str(HUB / "claude-work"), "system"], stdout=subprocess.PIPE)
    subprocess.run(["ssh", host, f"tar -x -C {home}/claude-work"], stdin=tar.stdout, check=True); tar.wait()
    # 2. agentdeck
    ssh(host, f"[ -L {home}/agentdeck ] || {{ [ -e {home}/agentdeck ] && mv {home}/agentdeck {home}/agentdeck.old-copy; ln -s {home}/claude-work/system/agentdeck {home}/agentdeck; }}; echo ok")
    print(f"[{host}] ~/agentdeck → симлинк")
    # 3. аккаунты
    have = {}
    if "--no-accounts" not in a:
        out = ssh(host, f"python3 - <<'E'\nimport json,glob,os\nfor d in sorted(glob.glob('{home}/.claude*/')):\n    d=d.rstrip('/')\n    f=d+'/.claude.json' if d!='{home}/.claude' else '{home}/.claude.json'\n    try: print(d, json.load(open(f)).get('oauthAccount',{{}}).get('emailAddress'))\n    except Exception: pass\nE")
        have = {ln.split()[1]: ln.split()[0] for ln in out.splitlines() if len(ln.split()) == 2 and ln.split()[1] != "None"}
        for acc in agent_ops.account_dirs():
            info = agent_ops.account_info(acc)
            em = info["email"]
            if em in have:
                print(f"[{host}] {em}: уже есть ({have[em]})"); continue
            name = em.split("@")[0]
            dst = f"{home}/.claude-{name}"
            cj = HUB / ".claude.json" if info["default"] else Path(acc) / ".claude.json"
            ssh(host, f"mkdir -p {dst} && chmod 700 {dst}")
            for src, nm in ((Path(acc) / ".credentials.json", ".credentials.json"), (cj, ".claude.json")):
                subprocess.run(["scp", "-q", str(src), f"{host}:{dst}/{nm}"], check=True)
            ssh(host, f"chmod 600 {dst}/.credentials.json {dst}/.claude.json")
            have[em] = dst; print(f"[{host}] {em}: → {dst}")
    # 4. statusLine во всех папках аккаунтов
    cmd = f"python3 {home}/claude-work/system/infra/claude/statusline.py"
    print(ssh(host, f"python3 - <<'E'\nimport json,glob\nfor d in sorted(glob.glob('{home}/.claude*/')):\n    f=d+'settings.json'\n    try: s=json.load(open(f))\n    except Exception: s={{}}\n    if 'statusLine' in s: print(f,'statusLine уже есть'); continue\n    s['statusLine']={{'type':'command','command':{cmd!r},'refreshInterval':60}}\n    open(f,'w').write(json.dumps(s,indent=2,ensure_ascii=False)); print(f,'statusLine добавлен')\nE").strip())
    if "--name" in a:
        nm = a[a.index("--name") + 1]
        byemail = {agent_ops.account_info(x)["email"]: (".claude" if agent_ops.account_info(x)["default"] else Path(x).name) for x in agent_ops.account_dirs()}
        mp = {Path(d).name: byemail[em] for em, d in have.items() if em in byemail}
        f = SYS / "accounts" / "accounts.json"; cfg = json.load(open(f, encoding="utf-8")); cfg.setdefault("machine_aliases", {})[nm] = mp
        json.dump(cfg, open(f, "w", encoding="utf-8"), ensure_ascii=False, indent=2); print(f"[{host}] machine_aliases[{nm}] = {mp}")
    print(f"[{host}] проверка деки: " + ssh(host, f"echo '{{\"op\":\"ping\"}}' | python3 {home}/agentdeck/deck.py agent").strip()[:120])


if __name__ == "__main__":
    main()
