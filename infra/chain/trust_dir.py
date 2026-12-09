#!/usr/bin/env python3
"""trust_dir — заранее отметить папку доверенной в .claude.json аккаунта, чтобы claude при старте не завис на
вопросе «Do you trust this folder?» (на laptop/WSL так завис агент 2026-10-28 — некому нажать).

  trust_dir.py <cwd> [<config_dir>]      config_dir пусто/~/.claude -> ~/.claude.json, иначе <config_dir>/.claude.json
Из кода:  from trust_dir import trust;  trust(cwd, config_dir)   (не бросает исключений, возвращает True/False)

Ставит projects[<cwd>].hasTrustDialogAccepted = true (+ hasCompletedProjectOnboarding). Запись атомарная (tmp+rename).
Звать ДО старта claude: живой claude может перезаписать файл своей копией. Только папки цепочки/проектов
(user_decisions.md 2026-09-29), для чужих папок не использовать.
"""
import json, os, sys
from pathlib import Path


def cfg_file(config_dir=None):
    home = Path.home()
    if not config_dir or Path(config_dir).resolve() == (home / ".claude").resolve():
        return home / ".claude.json"
    return Path(config_dir) / ".claude.json"


def trust(cwd, config_dir=None):
    try:
        f = cfg_file(config_dir)
        d = json.loads(f.read_text()) if f.exists() else {}
        p = d.setdefault("projects", {}).setdefault(str(Path(cwd).resolve()), {})
        if p.get("hasTrustDialogAccepted") is True:
            return True
        p["hasTrustDialogAccepted"] = True
        p.setdefault("hasCompletedProjectOnboarding", True)
        tmp = f.with_name(f.name + f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(d, indent=2))
        os.replace(tmp, f)
        return True
    except Exception as e:
        print(f"trust_dir: {e!r}", file=sys.stderr)
        return False


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    sys.exit(0 if trust(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None) else 1)
