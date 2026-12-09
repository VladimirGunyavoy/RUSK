#!/usr/bin/env python3
"""Agent pulse — one abstract base class, one subclass per role (worker/
watcher/meta), per ~/claude-work/system/llm/ARCHITECTURE_CURRENT.md.

Journal format (one line = one pulse, plain text so tail-by-index is a
trivial awk/grep, no parser needed):
    IDX | HH:MM | 5ч%/ctx%/7д% | $сессии | статус

Each agent runs this itself on its own cadence (its own crontab entry
added at start, or its own ScheduleWakeup calling it) — NOT a shared
central cron. It:
  1. reads its own token snapshot + predict matrices (~/claude-work/system/infra/chain/predict.py),
  2. reads the tail of the journal(s) it is responsible for watching,
     since the last index it has already seen (role-specific — a worker
     watches nothing, a watcher watches its worker, a meta watches its
     watcher AND its worker),
  3. sends the composed message into ITS OWN tmux pane (send-keys + a
     separate Enter, per the routine lesson: a long pasted text eats a
     combined Enter) so the running agent sees it as a normal turn,
  4. does NOT append the journal itself — the agent, after reading the
     pulse, writes its own status line. The pulse's job is only delivery.

Usage (имя агента — <машина>-<роль>-<N>, ~/claude-work/system/infra/machines/machines.json; laptop — машина, не роль:
её worker пульсится как worker, третий аргумент — реальная tmux-цель `сессия:окно`):
    python3 ~/claude-work/system/infra/chain/pulse.py worker hub-worker-5 hop-hub-worker-5
    python3 ~/claude-work/system/infra/chain/pulse.py watcher hub-watcher-2 hop-hub-watcher-2 hub-worker-5
    python3 ~/claude-work/system/infra/chain/pulse.py worker laptop-worker-3 laptop-worker-3:0
"""
import re
import os
import json
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path

SYSTEM_ROOT = Path(__file__).resolve().parents[2]  # ~/claude-work/system
REPO_ROOT = Path(os.environ.get("CHAIN_PROJECT") or os.getcwd()).resolve()  # папка проекта: сессии и cron запускаются из неё (или env CHAIN_PROJECT)
CHAIN_DIR = REPO_ROOT  # journals/ лежит в корне myproject
PREDICT_PY = SYSTEM_ROOT / "infra" / "chain" / "predict.py"
sys.path.insert(0, str(SYSTEM_ROOT / "infra" / "machines"))
sys.path.insert(0, str(SYSTEM_ROOT / "infra" / "chain"))
import machine  # noqa: E402 — current_worker() для `auto`
import cron_guard  # noqa: E402 — сигнал «ПАДАЕТ» при 3 падениях подряд


class AgentPulse(ABC):
    role: str = ""
    cadence_min: int = 0
    soft_ctx: int = 0
    hard_ctx: int = 0
    hard_ctx_risk: int = 0        # allowed extension of hard_ctx under real risk of losing data
    watches: str | None = None    # role this agent is responsible for watching, or None

    def __init__(self, name: str, session: str):
        self.name = name
        self.session = session

    def effective_soft(self):
        """(софт, источник): <проект>/.llm/chain/corridors.json {"<роль>": {"soft": N}} (ставит мета по недельному замеру
        session_length.py, ARCH §Коридоры «Длина смены по замеру») — вместо софта класса; хард всегда из класса. Нет/битый файл — класс."""
        key = self.role + "-s" if re.fullmatch(r"s\d+", self.name.rsplit("-", 1)[-1]) else self.role   # worker-s<N> старшего: свой ключ, иначе класс
        try:
            v = int(json.loads((CHAIN_DIR / ".llm" / "chain" / "corridors.json").read_text(encoding="utf-8"))[key]["soft"])
            if 0 < v < self.hard_ctx:
                return v, "проект"
        except Exception:
            pass
        return self.soft_ctx, ""

    # ---- journal (this agent's own) ----
    def journal_path(self) -> Path:
        d = CHAIN_DIR / "journals" / self.role
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{self.name}.log"

    def last_index(self) -> int:
        p = self.journal_path()
        if not p.exists():
            return 0
        try:
            last = p.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1]
            return int(last.split("|")[0].strip())
        except (IndexError, ValueError):
            return 0

    # ---- watching a subordinate's journal (role-specific: who, and the
    # "last seen index" file so a tail is only the NEW lines) ----
    def _seen_index_path(self, watched_role: str, watched_name: str) -> Path:
        return CHAIN_DIR / "journals" / "_sentinel" / f"seen_{self.role}-{self.name}_{watched_role}-{watched_name}"

    def tail_new_lines(self, watched_role: str, watched_name: str) -> str:
        jp = CHAIN_DIR / "journals" / watched_role / f"{watched_name}.log"
        if not jp.exists():
            return f"(нет журнала {watched_role}/{watched_name})"
        seen_p = self._seen_index_path(watched_role, watched_name)
        seen = int(seen_p.read_text().strip()) if seen_p.exists() else 0
        lines = [ln for ln in jp.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        new = [ln for ln in lines if _line_index(ln) > seen]
        if new:
            seen_p.parent.mkdir(parents=True, exist_ok=True)
            seen_p.write_text(str(_line_index(new[-1])))
        return "\n".join(new) if new else "(нового с прошлого раза нет)"

    @abstractmethod
    def watched_targets(self) -> list[tuple[str, str]]:
        """[(role, name), ...] this agent is responsible for watching, or []."""

    def start_soft(self):
        """(софт, c_start, W) от старта сессии (ctx_start.py) или None — тогда фиксированный софт effective_soft()."""
        try:
            sid = self.own_session_id()
            if not sid:
                return None
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import predict as PR, ctx_start as CS
            PR.LOG_PATH = str(CHAIN_DIR / ".claude" / "usage_log.jsonl")
            pts = [(r[0], r[1]) for r in PR.load_records(session_id=sid, lookback_h=CS.LOOKBACK_H)]
            return CS.start_soft(CHAIN_DIR, self.role, self.name, pts, self.hard_ctx)
        except Exception:
            return None

    # ---- token snapshot + predict ----
    def sid_file(self) -> Path:
        d = CHAIN_DIR / "journals" / "_sentinel"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"sid_{self.role}-{self.name}.txt"

    def own_session_id(self) -> str | None:
        """This agent's own session_id — authoritative source is the sid file the agent itself writes at
        start (`echo $CLAUDE_CODE_SESSION_ID > <sid_file>`, see routines §Старт). Falls back to
        agent_names.json name-matching (last match) ONLY if that file is missing, with a warning printed to
        the pulse text — that fallback is ambiguous (agent_names.json can hold >1 session_id under the same
        display name, e.g. a restart or reused name; caught live 2026-09-16, meta-6's own pulse showed
        nonsense numbers because CLAUDE_CODE_SESSION_ID isn't set under cron and predict.py silently
        blended every session's records together before this fix)."""
        import json
        sp = self.sid_file()
        if sp.exists():
            sid = sp.read_text(encoding="utf-8").strip()
            if sid:
                return sid
        names_path = REPO_ROOT / ".claude" / "agent_names.json"
        if not names_path.exists():
            return None
        names = json.loads(names_path.read_text(encoding="utf-8"))
        matches = [sid for sid, n in names.items() if n == self.name]
        return matches[-1] if matches else None

    def predict_json(self) -> dict:
        import json
        sid = self.own_session_id()
        if sid is None:
            return {"error": f"no session_id found in agent_names.json for name={self.name!r}"}
        r = subprocess.run(["python3", str(PREDICT_PY), "--session-id", sid],
                            capture_output=True, text=True, timeout=30)
        try:
            return json.loads(r.stdout)
        except Exception:
            return {"error": r.stderr.strip() or "predict.py failed"}

    # ---- message composition ----
    def build_message(self) -> str:
        pred = self.predict_json()
        idx = self.last_index() + 1
        lines = []
        auto = CHAIN_DIR / "journals" / "_sentinel" / "AUTONOMOUS"
        if auto.exists():   # автономный режим (ARCH §Автономный режим): файл не трогаем, только читаем
            try:
                first = (auto.read_text(encoding="utf-8", errors="replace").splitlines() or [""])[0]
            except OSError:
                first = ""
            lines.append("АВТОНОМНЫЙ РЕЖИМ: пользователя не спрашивать и не ждать (ARCH §Автономный режим)" + (f" — {first}" if first else ""))
        soft, soft_src = self.effective_soft()
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        ss = self.start_soft()
        text_ = ""
        if ss:
            import ctx_start as CS
            text_ = CS.text(ss[1], ss[2], ss[0])
        if ss:
            soft, soft_src = ss[0], "от старта"
        else:
            # W задан, но c_start ещё не измерен (первые 10 мин): фиксированный софт тут ложный — c44 08.12 сдал смену на 8-й минуте по 30%
            import ctx_start as CS
            if CS.work_of(CHAIN_DIR, CS.corridor_key(self.role, self.name)) is not None and not CS._cache(CHAIN_DIR, self.name).exists():
                soft, soft_src = self.hard_ctx - 1, "временный"
                ss, text_ = True, "временный: софт «от старта» посчитается на 10-й минуте, по 30% не сдавать"
        lines += [
            f"Пульс {self.role} {self.name} (#{idx}, каденс {self.cadence_min} мин, "
            f"коридор ctx {soft}%софт{f' ({text_})' if ss else ' (софт проекта)' if soft_src else ''}/{self.hard_ctx}%хард"
            + (f" (+{self.hard_ctx_risk - self.hard_ctx}% при риске потерять данные)" if self.hard_ctx_risk else "")
            + "):",
            format_pred(pred),
        ]
        if self.watches and not self.watched_targets():
            lines.append("--- активного worker'а нет (в JOURNAL.md нет открытого started) ---")
        for role, name in self.watched_targets():
            lines.append(f"--- новое в журнале {role}/{name} с прошлого раза ---")
            lines.append(self.tail_new_lines(role, name))
        hint = getattr(self, "extra_hint", "")
        if hint:
            lines.append(hint)
        lines.append(
            f"Напиши статус (что делал/делаешь/дальше) и допиши строку в свой журнал "
            f"({self.journal_path()}): "
            f"'{idx} | {datetime.now().strftime('%H:%M')} | 5ч%/ctx%/7д% | $сессии | <статус>'."
        )
        return "\n".join(lines)

    # ---- delivery: send into own tmux pane, separate Enter (routine lesson) ----
    def send(self) -> None:
        msg = self.build_message()
        subprocess.run(["tmux", "send-keys", "-t", self.session, "-l", msg])
        time.sleep(1)
        subprocess.run(["tmux", "send-keys", "-t", self.session, "Enter"])
        sentinel_log = CHAIN_DIR / "journals" / "_sentinel" / f"pulse_{self.role}-{self.name}.log"
        sentinel_log.parent.mkdir(parents=True, exist_ok=True)
        with sentinel_log.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().strftime('%F %T')} | delivered pulse to {self.session}\n")


def format_pred(pred: dict) -> str:
    """JSON predict.py -> таблицы (пользователь читает пульс в деке, сырой dict нечитаем)."""
    if "error" in pred:
        return f"Токены/предикт: {pred['error']}"
    sys.path.insert(0, str(PREDICT_PY.parent))
    import predict as PR
    nice = lambda k: k[:-1] + (" мин" if k.endswith("m") else " ч")
    out = []
    for key, name in (("ctx_pct", "ctx"), ("five_hour_pct", "5ч"), ("seven_day_pct", "7д")):
        m, last = pred[key]["matrix"], pred[key]["last"]
        hs = [h for h in next(iter(m.values())) if h != "rate_pct_per_h"]
        rows = [(nice(w), r["rate_pct_per_h"], [r[h] for h in hs]) for w, r in m.items()]
        now = "нет данных" if last is None else f"{last:.0f}%"
        out.append(PR.fmt_table(f"Прогноз {name} (сейчас {now}):", [nice(h) for h in hs], rows))
    return "\n\n".join(out)


def _line_index(line: str) -> int:
    try:
        return int(line.split("|")[0].strip())
    except (IndexError, ValueError):
        return 0


class WorkerPulse(AgentPulse):
    """Коридор worker: 45% софт / 60% хард (+10% при риске потерять данные) — слово пользователя 2026-12-08.
    Единственное описание всех коридоров и список мест, где они записаны, —
    llm/ARCHITECTURE_CURRENT.md §Коридоры; меняешь цифры здесь — поправь таблицу там.
    Временный оверрайд (без правки кода) пишется первой строкой STATUS.md проекта."""
    role = "worker"
    cadence_min = 10
    soft_ctx = 45
    hard_ctx = 60
    hard_ctx_risk = 70
    watches = None
    # слово пользователя 2026-11-12 (ARCH §Массовые эксперименты, meta-1 4f84672): напоминание о загрузке машины
    extra_hint = ("Железо до горла (ARCH §Массовые эксперименты): если идут/планируются прогоны — проверь загрузку машин (nproc, free -g, nvidia-smi, "
                  "Grafana «Железо машин»): свободные ядра/GPU — догрузить (ядра до ~90%), ОЗУ — запас ~10 ГБ. pc2 — только в окне будни 09–21 "
                  "(выходные свободно), первый прогон с пользователем (machines/pc2/README.md).")

    def watched_targets(self):
        return []


class ResearchPulse(AgentPulse):
    """Роль research (рисерч и математика, Opus): пульс реже worker'а — решение пользователя 2026-09-29 (30 мин).
    Коридор ctx 40/50/60 — слово пользователя 2026-09-29 («твой лимит 40–50% ctx»); сторожа над research нет (как у fixer/laptop), watcher его не наблюдает."""
    role = "research"
    cadence_min = 30
    soft_ctx = 40
    hard_ctx = 50
    hard_ctx_risk = 60
    watches = None

    def watched_targets(self):
        return []

    @property
    def extra_hint(self):
        return result_without_traj_hint()


def result_without_traj_hint() -> str:
    """Слово пользователя 17.11: RESULT в JOURNAL.md (последние ~100 строк — строки без времени, окно по числу строк) и ни одного
    свежего (<3 ч) traj_*.md в .llm/chain/knowledge/research/ -> напоминание поручить разбор траекторий tracer'у. Пусто, если всё в порядке."""
    try:
        jl = (CHAIN_DIR / ".llm" / "chain" / "JOURNAL.md").read_text(encoding="utf-8", errors="replace").splitlines()[-100:]
        k = sum(1 for ln in jl if " | RESULT | " in ln)
        if not k:
            return ""
        now = time.time()
        trajs = list((CHAIN_DIR / ".llm" / "chain" / "knowledge" / "research").glob("traj_*.md"))
        if any(now - f.stat().st_mtime < 3 * 3600 for f in trajs):
            return ""
        sent = CHAIN_DIR / "journals" / "_sentinel"
        tr = sorted(sent.glob("sid_tracer-*.txt"), key=lambda f: f.stat().st_mtime)
        if not tr:
            return f"RESULT без разбора траекторий: {k}, tracer не заведён — поручи (RESEARCH_ROUTINE «Траектории — через tracer»)"
        name = tr[-1].name[len("sid_tracer-"):-4]; sid = tr[-1].read_text().strip()
        last_growth = None; prev = None
        try:
            for ln in open(CHAIN_DIR / ".claude" / "usage_log.jsonl", encoding="utf-8", errors="replace"):
                if sid not in ln:
                    continue
                r = json.loads(ln)
                if r.get("session_id") != sid:
                    continue
                c = r.get("cost_usd")
                if prev is not None and c is not None and c > prev + 1e-9:
                    last_growth = r["ts"]
                prev = c if c is not None else prev
        except (OSError, ValueError):
            pass
        idle = alive = None
        if last_growth:
            idle = (now - datetime.fromisoformat(last_growth.replace("Z", "+00:00")).timestamp()) / 3600
        alive = subprocess.run(["tmux", "has-session", "-t", "hop-" + name], capture_output=True).returncode == 0
        return (f"RESULT без разбора траекторий: {k}, tracer {name} простаивает "
                f"{'?' if idle is None else f'{idle:.1f}'} ч (живой: {'да' if alive else 'нет'}) — поручи (RESEARCH_ROUTINE)")
    except Exception:
        return ""


class MechanicPulse(AgentPulse):
    """Роль mechanic (сборка/рендер, Blender по ssh на gpu2; MECHANIC_ROUTINE.md): пульс 20 мин, коридор ctx 40/50/60 (как research:
    рендеры, открытые для проверки, быстро едят контекст) — слово пользователя 2026-11-03. Сторожа нет; журнал journals/mechanic/.
    Цифры — llm/ARCHITECTURE_CURRENT.md §Коридоры."""
    role = "mechanic"
    cadence_min = 20
    soft_ctx = 40
    hard_ctx = 50
    hard_ctx_risk = 60
    watches = None

    def watched_targets(self):
        return []


class FixerPulse(AgentPulse):
    """Unlike worker/watcher/meta, fixer's pulse is NOT installed at agent-start — it exists only
    while fixer has an active task (see FIXER_ROUTINE.md §На задачу: crontab line installed when a task
    starts, removed the moment it's done). Idle fixer between tasks has no pulse at all — it would just
    be tokens spent asking "still nothing to report" (ARCHITECTURE_CURRENT.md §Роль fixer).

    Коридор 25%софт/35%хард — слово пользователя 2026-09-23 (через fixer-6), заменяет прежний
    захардкоженный 40/50 (тот был устаревшим: FIXER_ROUTINE.md §На задачу п.4a уже требовал 30/40 —
    код за этим не поспевал). Совпадает с текущим оверрайдом worker/watcher (см. WorkerPulse)."""
    role = "fixer"
    cadence_min = 10
    soft_ctx = 25
    hard_ctx = 35
    hard_ctx_risk = 45
    watches = None

    def watched_targets(self):
        return []


class SearcherPulse(FixerPulse):
    """Поисковик (SEARCHER_ROUTINE.md, слово пользователя 2026-10-01): как fixer — пульс только пока идёт задача, каденс 5 мин.
    Коридор 35 софт (закончил тему → выход) / 50 хард (незаконченную тему можно дотянуть: прочитанные источники — скрытая цена старта)."""
    role = "searcher"
    cadence_min = 5
    soft_ctx = 35
    hard_ctx = 50
    hard_ctx_risk = 60


class WatcherPulse(AgentPulse):
    role = "watcher"
    cadence_min = 30
    soft_ctx = 30
    hard_ctx = 40
    hard_ctx_risk = 0
    watches = "worker"

    def __init__(self, name, session, worker_name):
        super().__init__(name, session)
        # `auto` — текущий worker из .llm/chain/JOURNAL.md (machine.current_worker); None — активного нет
        # `auto` — все активные агенты наблюдаемой роли по линиям (machine.current_agents); иначе один заданный
        self.worker_names = machine.current_agents(CHAIN_DIR / ".llm" / "chain" / "JOURNAL.md", self.watches) if worker_name == "auto" else [worker_name]
        self.worker_name = self.worker_names[0] if self.worker_names else None

    def watched_targets(self):
        return [(self.watches, w) for w in self.worker_names]


class DispatcherPulse(WatcherPulse):
    """Новое имя роли watcher (решение пользователя 2026-09-30); `watcher` остаётся рабочим псевдонимом."""
    role = "dispatcher"


class MetaPulse(AgentPulse):
    role = "meta"
    cadence_min = 45
    soft_ctx = 40
    hard_ctx = 50
    hard_ctx_risk = 60
    watches = "watcher"

    def __init__(self, name, session, watcher_name, worker_name):
        super().__init__(name, session)
        j = CHAIN_DIR / ".llm" / "chain" / "JOURNAL.md"
        # `auto` для любой из двух целей — все активные агенты роли по линиям (dispatcher один, worker'ов может быть до трёх)
        self.watcher_names = machine.current_agents(j, "dispatcher") if watcher_name == "auto" else [watcher_name]
        self.worker_names = machine.current_agents(j, "worker") if worker_name == "auto" else [worker_name]
        self.watcher_name, self.worker_name = (self.watcher_names or [None])[0], (self.worker_names or [None])[0]

    def watched_targets(self):
        def role_of(n, dflt):   # журнал лежит в journals/<роль>/ — роль по имени (dispatcher, не watcher)
            m = machine.NAME_RE.match(n or "")
            return m["role"] if m else dflt
        return [(role_of(n, "watcher"), n) for n in self.watcher_names if n] + [("worker", n) for n in self.worker_names if n]


ROLE_CLASSES = {"worker": WorkerPulse, "research": ResearchPulse, "watcher": WatcherPulse, "dispatcher": DispatcherPulse, "meta": MetaPulse, "fixer": FixerPulse, "searcher": SearcherPulse, "mechanic": MechanicPulse}


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        print(__doc__)
        return 1
    role, name, session = argv[1], argv[2], argv[3]
    cls = ROLE_CLASSES.get(role)
    if cls is None:
        print(f"unknown role: {role}", file=sys.stderr)
        return 1
    if role in ("worker", "fixer", "research", "searcher", "mechanic"):
        agent = cls(name, session)
    elif role in ("watcher", "dispatcher"):
        worker_name = argv[4] if len(argv) > 4 else "worker-current"
        agent = cls(name, session, worker_name)
    else:
        watcher_name = argv[4] if len(argv) > 4 else "watcher-current"
        worker_name = argv[5] if len(argv) > 5 else "worker-current"
        agent = cls(name, session, watcher_name, worker_name)
    agent.send()
    return 0


if __name__ == "__main__":
    sys.exit(cron_guard.guarded("pulse.py", sys.argv[1:3], lambda: main(sys.argv)))
