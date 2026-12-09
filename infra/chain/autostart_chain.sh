#!/bin/bash
# research-6 2026-10-23 (слово пользователя: автозапуск при перезагрузке/падении). Поднимает ТОЛЬКО звенья проекта,
# у которых есть строка пульса в crontab (= живые по протоколу), нет tmux-сессии hop-<имя> и нет finished_-метки.
# Вызов: autostart_chain.sh <папка проекта>. Из cron: @reboot (с задержкой) и */5 (сторож).
PROJ=${1:?project dir}; cd "$PROJ" || exit 1
# один экземпляр: @reboot и */5 не должны пересекаться (23.10: duplicate session при поэтапном подъёме)
exec 9>/tmp/autostart_chain.lock; flock -n 9 || exit 0
/bin/bash ~/claude-work/system/infra/chain/hub_services.sh 9>&-   # fd 9 (flock) не наследовать сервисами: иначе долгоживущий mkloop/grafana держит lock вечно и */5-сторож не стартует (fixer-9, 24.11)
export PATH=~/.local/bin:/usr/local/bin:/usr/bin:/bin
tmux set-environment -g PATH "$PATH" 2>/dev/null   # глобальный PATH tmux-сервера без ~/.local/bin: `tmux new-session … claude` молча умирал (fixer-10, 24.11)
LOG=journals/_sentinel/autostart.log
# fixer-1 2026-10-28 (просьба research-9): диспетчер сообщений ноутбука->агенты хаба (msg_laptop.py watch-from-laptop) — один на проект, где
# есть msg_from_laptop.log. Не поднят -> сообщения laptop никому не доставляются (так и было). Дедуп/маршрутизация по --to — внутри скрипта.
if [ -e journals/_sentinel/msg_from_laptop.log ] || [ -d ~/claude-work/mail ]; then   # диспетчер читает ВСЕ msg_from_laptop.log хаба и ящик mail/ (не только этот проект)
  YS=msg-from-laptop-$(basename "$PROJ" | tr -d -)
  if ! tmux has-session -t "$YS" 2>/dev/null && ! pgrep -f "msg_laptop.py watch-from-laptop" >/dev/null; then
    echo "$(date '+%F %T') $YS нет → старт" >> $LOG
    tmux new-session -d -s "$YS" -c "$PROJ" "python3 ~/claude-work/system/infra/machines/laptop/msg_laptop.py watch-from-laptop 2>&1 | tee -a journals/_sentinel/watch_from_laptop.log"
  fi
fi
NAMES=$(crontab -l 2>/dev/null | grep "cd $PROJ " | grep -o "pulse.py [a-z]* [^ ]*" | awk '{print $3}' | sort -u)
TODO=""
for n in $NAMES; do
  tmux has-session -t "hop-$n" 2>/dev/null && continue
  [ -e "journals/_sentinel/finished_$n" ] && continue
  TODO="$TODO,$n"
done
TODO=${TODO#,}
[ -z "$TODO" ] && exit 0
echo "$(date '+%F %T') мертвы: $TODO → resurrect" >> $LOG
AUTO_MSG=""; [ -e journals/_sentinel/AUTONOMOUS ] && AUTO_MSG="АВТОНОМНЫЙ РЕЖИМ."   # только если файл есть (баг: дописывалось безусловно)
/usr/bin/python3 ~/claude-work/system/infra/chain/resurrect.py --only "$TODO" --since 240 --gap 40 --max 7 \
  --msg "Ты воскрешён автоматически (autostart_chain.sh: перезагрузка/падение хаба). Проверь свои фоновые процессы (tmux jb*/train-*/watch-* на хабе, задачи на gpu1/Colab), подними упавшие, допиши строку в журнал и JOURNAL. $AUTO_MSG" >> $LOG 2>&1
