#!/bin/bash
# research-6 2026-10-23 (просьба пользователя через fixer-2): поднять сервисы хаба, если их порт не слушает.
# Дека :8765, Grafana :3000, feeder :8770 — проверка по ss -ltn; mkloop.sh — по pgrep. Из cron (@reboot и */5 через autostart_chain.sh).
export PATH=~/.local/bin:/usr/local/bin:/usr/bin:/bin HOME=~
up() { ss -ltn | grep -q "127.0.0.1:$1 "; }
LOG=$HOME/claude-work/system/infra/chain/hub_services.log
if ! up 8765; then echo "$(date '+%F %T') дека :8765 нет → старт" >> $LOG
  (cd $HOME/agentdeck && setsid nohup bash -c "python3 deck.py serve 2>&1 | tee -a $HOME/.agentdeck/serve.log" >/dev/null 2>&1 &); fi
[ -d $HOME/grafana ] || exit 0   # Grafana/фидер — необязательная надстройка, в RUSK не входит
if ! up 3000; then echo "$(date '+%F %T') grafana :3000 нет → старт" >> $LOG
  (cd $HOME/grafana && setsid nohup ./grafana-v11.2.0/bin/grafana server --homepath ./grafana-v11.2.0 --config custom.ini cfg:default.paths.data=$HOME/grafana/data >> grafana.log 2>&1 &); fi
if ! up 8770; then echo "$(date '+%F %T') feeder :8770 нет → старт" >> $LOG
  (cd $HOME/grafana && CHAIN_PROJECT=$HOME/claude-work/projects/myproject setsid nohup python3 feeder.py >> feeder.log 2>&1 &); fi
if ! up 8771; then echo "$(date '+%F %T') sysmetrics :8771 нет → старт" >> $LOG
  (cd $HOME/grafana && setsid nohup python3 sysmetrics.py >> sysmetrics.log 2>&1 &); fi
if ! pgrep -f "mkloop.sh" >/dev/null; then echo "$(date '+%F %T') mkloop нет → старт" >> $LOG
  (cd $HOME/grafana && setsid nohup ./mkloop.sh >> mkloop.log 2>&1 &); fi
# usage_log агентов с удалённых машин (vps1/vps2) → общий лог для Grafana/деки (pull_usage.py; под flock — скрипт зовут из нескольких проектов)
(flock -n 9 || exit 0; timeout 120 python3 $HOME/claude-work/system/infra/machines/pull_usage.py >> $HOME/.agentdeck/usage_pull.log 2>&1) 9>$HOME/.agentdeck/usage_pull.lock
