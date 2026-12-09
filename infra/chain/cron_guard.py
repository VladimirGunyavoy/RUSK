#!/usr/bin/env python3
"""Сигнал о падении cron-скрипта цепочки (pulse.py, sentinel.py), без токенов.
`guarded(script, ident, fn)` вызывает fn() (main скрипта); исключение пробрасывается как раньше (Traceback идёт в cron_*.log),
но до этого ведётся счётчик подряд идущих падений в journals/_sentinel/fail_<скрипт>_<идент>.txt (успех сбрасывает в 0).
На 3-м падении подряд: строка в .llm/chain/JOURNAL.md `<скрипт> <роль> <имя> | ПАДАЕТ | <тип ошибки> | HH:MM:SS`
и сообщение последнему fixer'у через send_verified; не чаще раза в час на (скрипт, роль, имя).
Не ловит ошибки до запуска main (синтаксис/импорт самого скрипта) — их видно только в cron_*.log."""
import re
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

import os

SYSTEM_ROOT = Path(__file__).resolve().parents[2]
CHAIN_DIR = Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()).resolve()
SENT = CHAIN_DIR / "journals" / "_sentinel"
FAILS_TO_ALERT = 3
ALERT_EVERY_SEC = 3600


def _alert(script: str, role: str, name: str, err: BaseException) -> None:
    key = re.sub(r"[^\w.-]", "_", f"{script}_{role}-{name}")
    stamp = SENT / f"fail_alert_{key}.txt"
    try:
        if stamp.exists() and time.time() - float(stamp.read_text().strip()) < ALERT_EVERY_SEC:
            return
    except (OSError, ValueError):
        pass
    stamp.write_text(str(time.time()))
    now = datetime.now().strftime("%H:%M:%S")
    line = f"{script} {role} {name} | ПАДАЕТ | {type(err).__name__} | {now}\n"
    try:
        with (CHAIN_DIR / ".llm" / "chain" / "JOURNAL.md").open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass
    try:
        sys.path.insert(0, str(SYSTEM_ROOT / "infra" / "mail"))
        import call_fixer, send_verified
        fx = call_fixer.find_fixer_session()
        if fx:
            send_verified.send_verified(
                fx[len("hop-"):],
                f"Сторож cron: {script} {role} {name} падает {FAILS_TO_ALERT} запуска подряд ({type(err).__name__}: {err}). "
                f"Смотри journals/_sentinel/cron_*{name}*.log (Traceback); починить скрипт.", "cron_guard", 30)
    except Exception:
        pass


def guarded(script: str, ident: list, fn):
    role, name = (list(ident) + ["?", "?"])[:2]
    cf = SENT / f"fail_{re.sub(r'[^\w.-]', '_', f'{script}_{role}-{name}')}.txt"
    try:
        rc = fn()
    except BaseException as e:  # noqa: BLE001 — считаем любое падение, потом пробрасываем
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        try:
            SENT.mkdir(parents=True, exist_ok=True)
            n = (int(cf.read_text().strip()) if cf.exists() else 0) + 1
            cf.write_text(str(n))
            if n >= FAILS_TO_ALERT:
                _alert(script, role, name, e)
        except Exception:
            traceback.print_exc()
        raise
    try:
        if cf.exists():
            cf.write_text("0")
    except OSError:
        pass
    return rc
