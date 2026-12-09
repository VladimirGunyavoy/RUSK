#!/bin/bash
# fixer-13 2026-11-25: usage с удалённых машин тянем раз в минуту (было только cron */5 из hub_services.sh); тот же flock, в фоне.
cd ~/grafana; while true; do
  (flock -n 9 || exit 0; timeout 120 python3 $HOME/claude-work/system/infra/machines/pull_usage.py >> $HOME/.agentdeck/usage_pull.log 2>&1) 9>$HOME/.agentdeck/usage_pull.lock &
  timeout 40 python3 $HOME/claude-work/system/infra/machines/pull_laptop.py >> $HOME/.agentdeck/usage_pull.log 2>&1   # ноутбук (relay)
  python3 heartbeat.py; python3 mkdash.py; sleep 60; done
