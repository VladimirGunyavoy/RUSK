#!/usr/bin/env bash
# Бэкап settings.json всех аккаунтов и подключение общего файла настроек (symlink).
# Запускать вручную пользователем: `! bash ~/claude-work/system/infra/claude/settings_backup_link.sh` (агенты правку своих настроек делать не могут).
# Общий файл: ~/claude-work/system/accounts/claude_settings.json (шаблон — ~/claude-work/system/infra/claude/claude_settings.example.json) (должен существовать). Откат: cp <бэкап> <аккаунт>/settings.json.
set -euo pipefail
SHARED="${SHARED:-$HOME/claude-work/system/accounts/claude_settings.json}"
# Аккаунты: без аргументов — все config_dir из accounts/accounts.json (включая enabled=false); аргументы: accN (id) или имя папки.
AJ="${ACCOUNTS_JSON:-$HOME/claude-work/system/accounts/accounts.json}"
ACCOUNTS=()
while IFS= read -r l; do [ -n "$l" ] && ACCOUNTS+=("$HOME/$l"); done < <(python3 - "$AJ" "$@" <<'PY'
import json,sys
accs=json.load(open(sys.argv[1]))["accounts"]; want=sys.argv[2:]
for a in accs:
    if not want or any(w in (f"acc{a['id']}", a["config_dir"]) for w in want): print(a["config_dir"])
PY
)
[ ${#ACCOUNTS[@]} -gt 0 ] || { echo "нет подходящих аккаунтов (аргументы: accN или имя папки)"; exit 1; }
STAMP=$(date +%Y%m%d-%H%M%S)
[ -f "$SHARED" ] || { echo "нет общего файла: $SHARED"; exit 1; }
python3 -c "import json,sys; json.load(open(sys.argv[1]))" "$SHARED" || { echo "общий файл — невалидный JSON"; exit 1; }
BK="$HOME/claude_settings_backup_$STAMP"; mkdir -p "$BK"
for d in "${ACCOUNTS[@]}"; do
  n=$(basename "$d"); f="$d/settings.json"
  [ -d "$d" ] || { echo "пропуск (нет папки): $d"; continue; }
  if [ -L "$f" ] && [ "$(readlink -f "$f")" = "$(readlink -f "$SHARED")" ]; then echo "уже ссылка, пропуск: $f"; continue; fi
  [ -e "$f" ] && cp -L "$f" "$BK/$n.settings.json" && echo "бэкап: $f -> $BK/$n.settings.json"
  ln -sfn "$SHARED" "$f" && echo "ссылка: $f -> $SHARED"
done
echo "готово. Откат: for каждого аккаунта cp $BK/<имя>.settings.json <аккаунт>/settings.json (сначала rm ссылки)."
