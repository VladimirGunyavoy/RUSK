# WORKER_FINISH — сдача смены worker'а (`<маш>-<проект>-worker-N`)
Вынесено из `WORKER_ROUTINE.md` (слово пользователя 2026-12-08: «старт можно облегчить» — §Финиш нужен только в конце смены, на старте его не читать).
Читать, когда пора сдавать: софт ctx из пульса, `SOLVED`, лимит, слово пользователя. Остальные правила — `WORKER_ROUTINE.md`.

## Финиш (≤ 10 вызовов)
- **Ротация `PLAN.md` (слово пользователя 2026-10-01):** в `PLAN.md` — все активные задачи и последние ~10 выполненных (одной строкой каждая: что, итог, где лежит); остальное выполненное — в `history/plan_archive.md` (дописывать сверху, читать по нужде). Переносить на §Финиш и когда `PLAN.md` больше ~150 строк.

1. T_BEFORE_END, `task_log "начал: финиш"`. Идущие расчёты оставить (назвать в handoff, кто их заберёт); платные внешние ресурсы без работы погасить. **Не запускать новые
   долгие прогоны, если проверка лимита показала близко к порогу смены** — недозапущенный эксперимент перед
   хендоффом только усложняет передачу.
2. `STATUS.md`/`PLAN.md`/`ISSUES.md` — актуальны (снимки, без истории). **Ротация — обязательно:** `python3 ~/claude-work/system/infra/chain/rotate_chain.py` (PLAN/STATUS; новые записи помечай ✓/ВЫПОЛНЕН, когда закрыты, иначе скрипт их не увидит; PLAN должен остаться ≤ 25 КБ — длинные спеки выноси в `knowledge/research/*.md`, в PLAN одна строка со ссылкой). Выполненное сверх
   ~10 последних — в `history/plan_archive.md`. Имя преемника — **по новой схеме** `<маш>-<проект>-worker-<N+1>`, даже если твоё имя старое
   (`hub-worker-14` → `hub-myproject-worker-15`): не копируй своё.
3. `.llm/roles/worker/HANDOFF.md` ≤ 100 строк:
   ```
   # Session Handoff
   [РУТИНА НЕ ВЫПОЛНЕНА]
   Звено: <маш>-<проект>-worker-N (accN, модель, время), причина смены: ctx NN% | limit | solved | human
   Сделано: {1–3 строки}
   Стоп на / следующий шаг: {конкретно}
   Грабли: {неочевидное}
   Решения цепочки: {кратко или «нет»}
   Коммиты: {git log --oneline -3}
   Токены: T_START … / T_BEFORE_END …
   NEXT_LINK: <маш>-<проект>-worker-<N+1>   NEXT_MODEL: sonnet|opus
   ```
4. Коммит + пуш. `echo "<маш>-<проект>-worker-N | done | <причина> | <одна фраза> | next=<маш>-<проект>-worker-<N+1> | $(date +%T)" >> .llm/chain/JOURNAL.md`,
   токены T_END — `>> .llm/chain/history/token_stats.md`, коммит + пуш. **Та же новость — строкой в пульс-журнал**
   (`... | закончил смену: <причина>, next=<маш>-<проект>-worker-<N+1>`).
5. **Убрать свою crontab-строку пульса:**
   `crontab -l | grep -v "pulse.py worker <маш>-<проект>-worker-N " | crontab -`.
6. **Цепочка закончена** (`SOLVED`, подтверждённый по `TASK.md`, или слово пользователя закончить цепочку; пауза не считается) **и dispatcher'а нет — подними мету на Opus** через fixer: `ARCHITECTURE_CURRENT.md` §Финал цепочки. Есть dispatcher — это делает он.
7. **Нет `CHAIN_STOPPED`/`SOLVED`/`WAIT_UNTIL` — сам подними следующее звено** (никакой скрипт этого не делает).
   Аккаунт — только через `pick_account.py`
   (`ARCHITECTURE_CURRENT.md` §Выбор аккаунта; `--why` объясняет выбор; пусто → `WAIT_UNTIL`):
   ```bash
   tmux has-session -t hop-<маш>-<проект>-worker-<N+1> 2>/dev/null || tmux new-session -d -s hop-<маш>-<проект>-worker-<N+1> -c $(pwd) $(python3 ~/claude-work/system/infra/accounts/pick_account.py --env --trust $(pwd) --role worker) claude -n <маш>-<проект>-worker-<N+1> --remote-control <маш>-<проект>-worker-<N+1> --permission-mode auto --model <m> --effort medium --disable-slash-commands "Цепочка: ты звено <маш>-<проект>-worker-<N+1>. Прочитай ~/claude-work/system/llm/routines/WORKER_ROUTINE.md и выполни §Старт."
   # effort medium — решение пользователя 2026-09-18 (worker ведёт эксперименты; dispatcher/fixer — low)
   # --disable-slash-commands — без списка скиллов (−6.5k токенов на старте; слово пользователя 2026-12-08 «старт можно облегчить»)
   ```
   **В линии B/C** — имя с буквой (`…-worker-b<N+1>`), а в тексте промпта: «Цепочка: ты звено (линия B) <имя>. Параллельно работают другие
   линии — ARCHITECTURE_CURRENT.md §Параллельные линии. Прочитай … §Старт. Хендофф: .llm/roles/worker/b/HANDOFF.md». В линии A — «(линия A)».
   Через ~30 с `tmux capture-pane -p -t hop-<маш>-<проект>-worker-<N+1> -S -15` — поднялось. Свою сессию не закрывать, но
   **пометить готовой к уборке:** `python3 ~/claude-work/system/infra/chain/roster.py mark <маш>-<проект>-worker-N handed_off --next <маш>-<проект>-worker-<N+1>` — `~/claude-work/system/infra/chain/reap_idle.py`
   уберёт сессию, когда промпт опустеет (иначе зомби на графике `agents_plot.py`).
