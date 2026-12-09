"""agent_ops — всё, что agentdeck делает НА МАШИНЕ с агентами (stdlib only).

Источник правды — то, что пишет сам Claude Code в папке каждого аккаунта:
  <config_dir>/sessions/<pid>.json          — реестр живых процессов (sessionId, name, cwd, tmux, status)
  <config_dir>/projects/<cwd-slug>/<sid>.jsonl — транскрипт
Аккаунт = папка конфига с .credentials.json; email — из .claude.json (oauthAccount).

Вызывается либо напрямую (сервер на этой же машине), либо через `deck.py agent`
(JSON-запрос на stdin, JSON-ответ на stdout) — по ssh или через relay.
"""
import glob
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

HOME = Path.home()
HERE = Path(__file__).resolve().parent
LOCAL_CONF = HERE / "agentdeck.local.json"   # машинно-локальные настройки (gitignored)

TAIL_BYTES = 600_000        # сколько хвоста транскрипта отдавать при первом открытии
HEAD_CHUNK = 600_000        # порция более ранней истории по кнопке «подгрузить прошлые сообщения»
TEXT_CAP = 4000             # обрезка длинных tool_result/thinking
ALLOWED_KEYS = {"Enter", "Escape", "Up", "Down", "Left", "Right", "Tab", "BTab", "Space", "C-c",
                "y", "n", "1", "2", "3", "4", "5", "6", "7", "8", "9"}


def _make_log():
    """Журнал операций деки с ротацией: ~/.agentdeck/logs/ops.log (1 МБ × 5 файлов; каталог — env AGENTDECK_LOG_DIR).
    Пишем ошибки всех операций, все изменяющие операции (spawn/send/key/upload/dialog_act) и их длительность — чтобы
    «дека сказала запущен, а сессии нет» находилось по логу, а не по догадкам. Недоступный каталог не ломает деку."""
    lg = logging.getLogger("agentdeck")
    if lg.handlers:
        return lg
    lg.setLevel(logging.INFO)
    lg.propagate = False
    try:
        d = Path(os.environ.get("AGENTDECK_LOG_DIR") or (Path.home() / ".agentdeck" / "logs"))
        d.mkdir(parents=True, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(d / "ops.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(process)d] %(message)s"))
        lg.addHandler(h)
    except OSError:
        lg.addHandler(logging.NullHandler())
    return lg


LOG = _make_log()
_LOGGED_OPS = {"spawn", "send", "key", "upload", "dialog_act"}   # частые читающие (screen/read/sessions/ping) пишем только при ошибке


def _req_brief(req):
    """Параметры запроса для журнала: без текстов сообщений и содержимого файлов (длинное/секретное) — только размеры."""
    out = {}
    for k, v in req.items():
        if k in ("op",):
            continue
        out[k] = (f"<{len(v)} симв.>" if isinstance(v, str) and len(v) > 80 else v) if not isinstance(v, (bytes, bytearray, list, dict)) else f"<{type(v).__name__} {len(v)}>"
    return out


def _local_conf():
    try:
        return json.loads(LOCAL_CONF.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _read_json(p):
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


# --------------------------------------------------------------------------- accounts

def account_dirs():
    """Все папки конфигов с логином: ~/.claude* + extra_account_dirs из agentdeck.local.json
    (glob-шаблоны, напр. /mnt/c/GitHub/colab/.claude/accounts/*) + env AGENTDECK_ACCOUNT_DIRS."""
    cands = [p for p in HOME.glob(".claude*") if p.is_dir()]
    patterns = list(_local_conf().get("extra_account_dirs", []))
    patterns += [x for x in os.environ.get("AGENTDECK_ACCOUNT_DIRS", "").split(os.pathsep) if x]
    for pat in patterns:
        cands += [Path(x) for x in glob.glob(os.path.expanduser(pat)) if os.path.isdir(x)]
    seen, out = set(), []
    for p in cands:
        rp = os.path.realpath(p)
        if rp in seen or not (p / ".credentials.json").exists():
            continue
        seen.add(rp)
        out.append(p)
    return sorted(out, key=str)


def account_info(d):
    d = Path(d)
    is_default = os.path.realpath(d) == os.path.realpath(HOME / ".claude")
    meta = _read_json(HOME / ".claude.json" if is_default else d / ".claude.json") or {}
    oa = meta.get("oauthAccount") or {}
    st = (_read_json(d / "last_status.json") or {}).get("rate_limits") or {}
    fh, sd = st.get("five_hour") or {}, st.get("seven_day") or {}
    return {
        "dir": str(d),
        "default": is_default,
        "email": oa.get("emailAddress") or "?",
        "plan": oa.get("billingType") or oa.get("organizationType"),
        # Claude Code отдаёт rate_limits.five_hour только при открытом 5ч-окне; закрыто (простой >5ч) — есть один seven_day.
        # Это «окно не открыто» = 0%, а не «нет данных» (как pick_account: «простой >5ч → 0%»).
        "five_hour_pct": fh.get("used_percentage", 0 if sd and not fh else None),
        "five_hour_idle": bool(sd and not fh),
        "five_hour_resets_at": fh.get("resets_at"),
        "seven_day_pct": sd.get("used_percentage"),
        "seven_day_resets_at": sd.get("resets_at"),
    }


def _spawn_dirs():
    """Папки, которые предлагать для НОВЫХ агентов (spawn_account_dirs в agentdeck.local.json).
    Нужны, когда на машине один email залогинен в нескольких папках (ноут: старые ~/.claude-* и
    проектные .claude/accounts/*) — список сессий видит все, а создание предлагает только эти."""
    pats = _local_conf().get("spawn_account_dirs")
    if not pats:
        return None
    return {os.path.realpath(x) for pat in pats for x in glob.glob(os.path.expanduser(pat))}


def _login_state():
    """Состояние входа из кэша pick_account.auth_check (/tmp/pick_account_auth.json, ТТЛ 1 ч; пусто — неизвестно): {папка: (err, exp)}."""
    try:
        c = json.load(open("/tmp/pick_account_auth.json"))
    except (OSError, ValueError):
        return {}
    return {k: (v.get("err"), v.get("exp")) for k, v in c.items() if time.time() - v.get("ts", 0) < 6 * 3600}


def op_accounts(_req):
    accs = [account_info(d) for d in account_dirs()]
    ls = _login_state()
    for a in accs:
        e, x = ls.get(".claude" if a["default"] else Path(a["dir"]).name, (None, None))
        a["login_expired"] = bool(e); a["login_expires"] = x
    spawn = _spawn_dirs()
    for a in accs:
        a["spawn"] = spawn is None or os.path.realpath(a["dir"]) in spawn
    # один email = один аккаунт для СОЗДАНИЯ агента (ноут: ~/.claude и ~/.claude-acc1 — один логин): оставляем папку с данными лимитов
    best = {}
    for a in accs:
        if a["spawn"] and a["email"] != "?":
            k = a["email"]
            rank = (a["seven_day_pct"] is not None, a["five_hour_pct"] is not None, a["default"])
            if k not in best or rank > best[k][0]:
                best[k] = (rank, a)
    for a in accs:
        if a["spawn"] and a["email"] in best and best[a["email"]][1] is not a:
            a["spawn"] = False
    return {"accounts": accs}


# --------------------------------------------------------------------------- sessions

def _proc_alive(pid, proc_start=None):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            stat = fh.read()
    except OSError:
        return False
    if proc_start:
        fields = stat.rsplit(")", 1)[-1].split()
        # field 22 (starttime) -> index 19 after "pid (comm)"; защищает от переиспользованного pid
        if len(fields) > 19 and fields[19] != str(proc_start):
            return False
    return True


_META_CACHE = {}   # path -> ((size, mtime), meta); живёт в процессе `agent --loop`


def _tail_meta(path, nbytes=120_000):
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (st.st_size, st.st_mtime)
    hit = _META_CACHE.get(path)
    if hit and hit[0] == key:
        return hit[1]
    meta = _tail_meta_uncached(path, nbytes)
    _META_CACHE[path] = (key, meta)
    return meta


def _tail_meta_uncached(path, nbytes):
    """Название/последний промпт/последний текст ассистента — по хвосту файла, не читая целиком."""
    title = prompt = last_text = None
    last_ts = None
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            fh.seek(max(0, size - nbytes))
            chunk = fh.read().decode("utf-8", "replace")
    except OSError:
        return {}
    lines = chunk.splitlines()
    if size > nbytes:
        lines = lines[1:]
    for line in lines:
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = d.get("type")
        if t == "custom-title":
            title = d.get("customTitle") or title
        elif t == "agent-name" and not title:
            title = d.get("agentName")
        elif t == "last-prompt":
            prompt = d.get("lastPrompt") or prompt
        elif t == "assistant":
            for b in (d.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                    last_text = b["text"]
        if d.get("timestamp"):
            last_ts = d["timestamp"]
    return {"title": title, "last_prompt": (prompt or "")[:200], "preview": (last_text or "")[-300:],
            "last_ts": last_ts}


USAGE_TAIL = 2_000_000
_USAGE = {}   # путь usage_log.jsonl -> {"off": байт прочитано, "by_sid": {sid: последняя запись}, "agg": {sid: _Rate}}
RATE_KEYS = ("ctx_pct", "five_hour_pct", "seven_day_pct")
RATE_MIN_S = 600      # короче 10 минут скорость — шум


def _epoch(ts):
    from datetime import datetime
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


class _Rate:
    """Средняя скорость роста ctx/5h/7d за время сессии: сумма ПРИРОСТОВ / прошедшее время.
    Падения (сжатие контекста, сброс окна 5h/7d) не вычитаются — иначе скорость уходила бы в минус."""
    __slots__ = ("t0", "t1", "prev", "inc")

    def __init__(self):
        self.t0 = self.t1 = None
        self.prev, self.inc = {}, dict.fromkeys(RATE_KEYS, 0.0)

    def add(self, r):
        t = _epoch(r.get("ts"))
        if t is None:
            return
        self.t0 = t if self.t0 is None else self.t0
        self.t1 = t
        for k in RATE_KEYS:
            v = r.get(k)
            if not isinstance(v, (int, float)):
                continue
            p = self.prev.get(k)
            if p is not None and v > p:
                self.inc[k] += v - p
            self.prev[k] = v

    def rates(self):
        if self.t0 is None or self.t1 - self.t0 < RATE_MIN_S:
            return None
        h = (self.t1 - self.t0) / 3600
        # нет ни одного значения за сессию (у простаивающей сессии statusline не получает rate_limits) — «нет данных», не 0
        per = lambda k, mult=1: self.inc[k] / h * mult if k in self.prev else None
        return {"hours": round(h, 2), "ctx_per_h": per("ctx_pct"),
                "five_hour_per_h": per("five_hour_pct"), "seven_day_per_day": per("seven_day_pct", 24)}


def _usage_log_for(cwd):
    """statusline.py пишет в <project_dir>/.claude/usage_log.jsonl; project_dir — cwd или его предок."""
    p = Path(cwd or "/")
    for d in [p, *p.parents][:6]:
        f = d / ".claude" / "usage_log.jsonl"
        if f.is_file():
            return str(f)
    return None


def _usage_by_sid(path):
    """Последняя запись statusline для каждой сессии; дочитывает только новые байты."""
    st = _USAGE.setdefault(path, {"off": 0, "by_sid": {}, "agg": {}})
    try:
        size = os.path.getsize(path)
        if size < st["off"]:              # statusline ротировал лог
            st["off"], st["by_sid"], st["agg"] = 0, {}, {}
        if size == st["off"]:
            return st["by_sid"]
        start = st["off"] or max(0, size - USAGE_TAIL)
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read(size - start)
    except OSError:
        return st["by_sid"]
    cut = data.rfind(b"\n")
    if cut < 0:
        return st["by_sid"]
    lines = data[:cut + 1].decode("utf-8", "replace").splitlines()
    if start and not st["off"]:
        lines = lines[1:]                 # первая строка хвоста обрезана
    for line in lines:
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(r, dict) and r.get("session_id"):
            st["by_sid"][r["session_id"]] = r
            st["agg"].setdefault(r["session_id"], _Rate()).add(r)
    st["off"] = start + cut + 1
    return st["by_sid"]


def _usage(sid, cwd, acc):
    """Строка статуса как у statusline: модель, $, ctx — по сессии; 5h/7d — по аккаунту
    (last_status.json перезаписывается любой сессией аккаунта, поэтому он свежее записи сессии)."""
    path = _usage_log_for(cwd)
    r = (_usage_by_sid(path) if path else {}).get(sid) or {}
    agg = _USAGE[path]["agg"].get(sid) if path else None
    u = {k: r.get(k) for k in ("model", "cost_usd", "ctx_pct", "five_hour_pct", "five_hour_resets_at",
                               "seven_day_pct", "seven_day_resets_at")}
    u["ts"] = r.get("ts")
    u["rate"] = agg.rates() if agg else None
    for k in ("five_hour_pct", "five_hour_resets_at", "seven_day_pct", "seven_day_resets_at"):
        if acc.get(k) is not None:
            u[k] = acc[k]
    return u if any(v is not None for v in u.values()) else None


def _pane_from_tmux(tmux_field):
    # "hop-worker-56:@258.%260" -> pane "%260", session "hop-worker-56"
    if not tmux_field:
        return None, None
    sess = tmux_field.split(":", 1)[0]
    m = re.search(r"(%\d+)$", tmux_field)
    return (m.group(1) if m else None), sess


def op_sessions(req):
    days = float(req.get("days", 3))
    since = time.time() - days * 86400
    out, live_sids = [], set()
    for d in account_dirs():
        acc = account_info(d)
        # живые — из реестра процессов Claude Code
        for f in glob.glob(str(d / "sessions" / "*.json")):
            s = _read_json(f)
            if not s or not s.get("sessionId"):
                continue
            if not _proc_alive(s.get("pid"), s.get("procStart")):
                continue
            pane, tsess = _pane_from_tmux(s.get("tmux"))
            tr = glob.glob(str(d / "projects" / "*" / f"{s['sessionId']}.jsonl"))
            meta = _tail_meta(tr[0]) if tr else {}
            live_sids.add(s["sessionId"])
            out.append({
                "sid": s["sessionId"], "live": True, "pid": s.get("pid"),
                "name": s.get("name") or meta.get("title") or s["sessionId"][:8],
                "cwd": s.get("cwd"), "status": s.get("status"), "kind": s.get("kind"),
                "pane": pane, "tmux_session": tsess,
                "updated_at": (s.get("updatedAt") or 0) / 1000,
                "account": acc["email"], "account_dir": acc["dir"],
                "last_prompt": meta.get("last_prompt"), "preview": meta.get("preview"),
                "transcript": tr[0] if tr else None,
                "usage": _usage(s["sessionId"], s.get("cwd"), acc),
            })
        # завершённые — транскрипты за последние `days` дней
        for tr in glob.glob(str(d / "projects" / "*" / "*.jsonl")):
            sid = Path(tr).stem
            if sid in live_sids:
                continue
            try:
                mt = os.path.getmtime(tr)
            except OSError:
                continue
            if mt < since:
                continue
            meta = _tail_meta(tr)
            out.append({
                "sid": sid, "live": False, "name": meta.get("title") or sid[:8],
                "cwd": "/" + Path(tr).parent.name.lstrip("-").replace("-", "/"),  # приблизительно
                "status": "ended", "updated_at": mt,
                "account": acc["email"], "account_dir": acc["dir"],
                "last_prompt": meta.get("last_prompt"), "preview": meta.get("preview"),
                "transcript": tr,
            })
    out += _pending_tmux({x.get("pane") for x in out if x.get("pane")})
    out.sort(key=lambda x: (not x["live"], -(x["updated_at"] or 0)))
    return {"sessions": out}


# --------------------------------------------------------------------------- transcript

def _find_transcript(sid):
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid or ""):
        raise ValueError("bad sid")
    for d in account_dirs():
        hits = glob.glob(str(d / "projects" / "*" / f"{sid}.jsonl"))
        if hits:
            return hits[0]
    return None


def _cap(s, n=TEXT_CAP):
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + f"\n… [+{len(s) - n} симв.]"


def _tool_result_text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for x in c:
            if isinstance(x, dict) and x.get("type") == "text":
                parts.append(x.get("text", ""))
            elif isinstance(x, dict):
                parts.append(f"[{x.get('type')}]")
        return "\n".join(parts)
    return str(c)


def _is_narration(block):
    """Claude Code пишет видимые реплики между инструментами как thinking-блок; отличить можно только по
    метке 'narration' в (base64-protobuf) подписи блока. Настоящие размышления в транскрипте пустые."""
    import base64
    sig = (block.get("signature") or "")[:200]
    try:
        return b"narration" in base64.b64decode(sig[:len(sig) // 4 * 4])
    except ValueError:
        return False


SERVICE_MSG = re.compile(r"\s*<[a-z][a-z0-9-]*>")


def parse_record(d):
    """Одна строка jsonl -> список элементов ленты (может быть пустым)."""
    t, ts = d.get("type"), d.get("timestamp")
    if d.get("isSidechain"):
        return []
    items = []
    if t == "user":
        if d.get("isMeta"):
            return []
        c = (d.get("message") or {}).get("content")
        if isinstance(c, str):
            items.append({"kind": "user", "text": c, "origin": (d.get("origin") or {}).get("kind")})
        elif isinstance(c, list):
            for b in c:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_result":
                    items.append({"kind": "tool_result", "id": b.get("tool_use_id"),
                                  "text": _cap(_tool_result_text(b.get("content"))), "error": bool(b.get("is_error"))})
                elif b.get("type") == "text":
                    items.append({"kind": "user", "text": b.get("text", "")})
                elif b.get("type") == "image":
                    items.append({"kind": "user", "text": "[изображение]"})
    elif t == "assistant":
        for b in (d.get("message") or {}).get("content") or []:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "text" and b.get("text", "").strip():
                items.append({"kind": "assistant", "text": b["text"]})
            elif bt == "tool_use" and b.get("name") == "AskUserQuestion":
                # опрос: фронт рисует карточку с вариантами; input целиком — обрезанный JSON не разобрать
                items.append({"kind": "poll", "id": b.get("id"),
                              "questions": (b.get("input") or {}).get("questions") or []})
            elif bt == "tool_use":
                items.append({"kind": "tool_use", "id": b.get("id"), "name": b.get("name"),
                              "input": _cap(b.get("input"), 3000)})
            elif bt == "thinking" and (b.get("thinking") or "").strip():
                if _is_narration(b):   # реплика между вызовами инструментов — в консоли это обычный текст
                    items.append({"kind": "assistant", "text": b["thinking"]})
                else:
                    items.append({"kind": "thinking", "text": _cap(b["thinking"])})
    elif t == "queue-operation" and d.get("operation") == "enqueue" and isinstance(d.get("content"), str):
        # пишется сразу при отправке во время работы агента; queued_command появится, только когда
        # агент его заберёт (после текущего инструмента) — фронт склеит их по тексту
        # в ту же очередь Claude Code кладёт служебное (<task-notification> и т.п.) — это не человек
        if d["content"].strip() and not SERVICE_MSG.match(d["content"]):
            items.append({"kind": "user", "text": d["content"], "queued": True, "pending": True})
    elif t == "attachment" and (d.get("attachment") or {}).get("type") == "queued_command":
        # сообщение, отправленное, пока агент работал: Claude Code пишет его не как user, а как вложение
        a = d["attachment"]
        p = a.get("prompt")
        text = p if isinstance(p, str) else _tool_result_text(p)
        origin = (a.get("origin") or {}).get("kind")
        if not (text and text.strip()):
            pass
        elif origin in (None, "human"):
            items.append({"kind": "user", "text": text, "queued": True, "origin": origin})
        else:                                   # уведомление фоновой задачи и т.п.
            items.append({"kind": "system", "text": _cap(f"[{origin}] {text}", 600)})
    elif t == "system" and d.get("subtype") not in ("turn_duration",) and d.get("content"):
        items.append({"kind": "system", "text": _cap(str(d["content"]), 1000)})
    for it in items:
        it["ts"] = ts
    return items


def _parse_lines(lines):
    items = []
    for line in lines:
        try:
            items += parse_record(json.loads(line))
        except json.JSONDecodeError:
            continue
    return items


def op_read(req):
    """Инкрементальное чтение: offset=0 — хвост TAIL_BYTES; иначе с offset до последней полной строки.
    before=N (кнопка «подгрузить прошлые»): порция HEAD_CHUNK байт ДО байта N (N — границы строк из `head` прошлого ответа);
    ответ {items, head}: head — начало показанной части (0 — дошли до начала диалога)."""
    path = _find_transcript(req.get("sid"))
    if not path:
        return {"items": [], "offset": 0, "missing": True}
    if req.get("before"):
        end = int(req["before"])
        start = max(0, end - HEAD_CHUNK)
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read(max(0, end - start))
        head = start
        if start:
            nl = data.find(b"\n")                 # первая строка порции обрезана посередине — отбрасываем, граница = после неё
            if nl < 0:
                return {"items": [], "head": start}
            data, head = data[nl + 1:], start + nl + 1
        return {"items": _parse_lines(data.decode("utf-8", "replace").splitlines()), "head": head}
    offset = int(req.get("offset") or 0)
    size = os.path.getsize(path)
    if offset > size:          # файл пересоздан/обрезан
        offset = 0
    start = offset if offset else max(0, size - TAIL_BYTES)
    with open(path, "rb") as fh:
        fh.seek(start)
        data = fh.read(size - start)
    cut = data.rfind(b"\n")
    if cut < 0:
        return {"items": [], "offset": start}
    data = data[:cut + 1]
    head = 0
    if start and not offset:
        nl = data.find(b"\n")      # первая строка хвоста обрезана посередине
        data, head = data[nl + 1:], start + nl + 1
    return {"items": _parse_lines(data.decode("utf-8", "replace").splitlines()), "offset": start + cut + 1,
            "truncated_head": bool(start and not offset), "head": head}


# --------------------------------------------------------------------------- tmux

def _tmux(*args, input_text=None):
    r = subprocess.run(["tmux", *args], input=input_text, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=10)   # py3.6: без capture_output/text
    if r.returncode != 0:
        raise RuntimeError(f"tmux {args[0]}: {r.stderr.strip()}")
    return r.stdout


def _check_pane(pane):
    if not re.fullmatch(r"%\d+", pane or ""):
        raise ValueError("bad pane")
    return pane


def op_screen(req):
    pane = _check_pane(req.get("pane"))
    return {"text": _tmux("capture-pane", "-p", "-J", "-t", pane, "-S", str(-int(req.get("lines", 60))))}


def _screen_tail(pane, n=14):
    lines = [x for x in _tmux("capture-pane", "-p", "-J", "-t", pane).splitlines() if x.strip()]
    return "\n".join(lines[-n:])


def _dialog_open(pane):
    """Открыт диалог выбора (опрос, разрешение, доверие к папке) — см. parse_dialog.
    Текст, отправленный в такой диалог, съедается как нажатия клавиш — сообщение пропадает."""
    return parse_dialog(_tmux("capture-pane", "-p", "-J", "-t", pane))["open"]


def _paste(pane, text):
    buf = f"agentdeck-{os.getpid()}"
    _tmux("load-buffer", "-b", buf, "-", input_text=text)
    _tmux("paste-buffer", "-p", "-d", "-b", buf, "-t", pane)


def op_send(req):
    """Текст — через bracketed paste (многострочный доходит одним сообщением), затем отдельный Enter."""
    pane = _check_pane(req.get("pane"))
    text = req.get("text") or ""
    if not text.strip():
        raise ValueError("empty text")
    if _dialog_open(pane) and not req.get("force"):
        raise RuntimeError("у агента открыт диалог (вопрос или разрешение) — текст бы пропал. "
                           "Ответь в карточке опроса или через «Экран»")
    if text.lstrip().startswith("!") and len(text.lstrip()) > 1:
        # «! команда»: Claude Code входит в bash-режим только от НАБРАННОГО «!» (в вставленном тексте это обычный символ) —
        # шлём «!» клавишей, остальное вставкой (решение пользователя 2026-11-18: команды с телефона из деки)
        text = text.lstrip()[1:].lstrip()
        _tmux("send-keys", "-t", pane, "!")
        time.sleep(0.4)
    _paste(pane, text)
    time.sleep(0.2)
    _tmux("send-keys", "-t", pane, "Enter")
    # Enter иногда съедается (текст остаётся в поле ввода неотправленным — агент молчит): проверяем и дожимаем C-m — проверяем каждые 0.25 с, C-m только если застряло >=0.75 с
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")[:30]
    pressed = 0
    for i in range(12):
        time.sleep(0.25)
        scr = _tmux("capture-pane", "-p", "-t", pane, "-S", "-10")
        box = [ln for ln in scr.splitlines() if "❯" in ln][-1:]
        if not box or not (first in box[0] or "Pasted text" in box[0]):
            break
        if i % 3 == 2 and pressed < 3:
            _tmux("send-keys", "-t", pane, "C-m")
            pressed += 1
    return {"ok": True}


SEP_LINE = re.compile(r"^\s*─{10,}\s*$")
OPT_LINE = re.compile(r"^\s*(❯)?\s*(\d+)\.\s+(?:\[([ ✔])\]\s+)?(.*?)\s*$")
SUBMIT_LINE = re.compile(r"^\s*(❯)?\s*Submit\s*$")


def parse_dialog(screen):
    """Диалог выбора с экрана терминала. AskUserQuestion попадает в транскрипт только ПОСЛЕ ответа,
    поэтому открытый опрос (и диалог разрешения) видно только здесь. Вёрстка Claude Code 2.1:
      ────  / [← ☐ Вкладка ☒ Вкладка ✔ Submit →] / вопрос / «❯ 1. [✔] вариант» + строки описания /
      [Submit — строка под вариантами у множественного] / ──── / «5. Chat about this» / «… Esc to cancel».
    Курсор — «❯» в начале строки. Какая вкладка активна, в тексте не видно (только цветом)."""
    lines = [x.rstrip() for x in screen.splitlines() if x.strip()]
    foot = next((i for i in range(len(lines) - 1, max(-1, len(lines) - 6), -1) if "Esc to cancel" in lines[i]), None)
    if foot is None:           # экран «Review your answers» у опроса — без нижней подсказки
        if not any("Ready to submit your answers?" in x for x in lines[-6:]):
            return {"open": False}
        foot = len(lines)
    # начало диалога — ближайший разделитель сверху; у опроса под нижним разделителем только
    # «N. Chat about this» — тогда берём следующий (над вкладками)
    start = max(0, foot - 60)
    for i in range(foot - 1, max(-1, foot - 60), -1):
        if SEP_LINE.match(lines[i]):
            below = lines[i + 1:foot]
            if len(below) == 1 and "Chat about this" in below[0]:
                continue
            start = i + 1
            break
    tabs, text, opts, submit, cursor = [], [], [], None, None
    for ln in lines[start:foot]:
        if SEP_LINE.match(ln):
            continue
        if not opts and re.search(r"[☐☒]", ln):
            tabs = [t.strip() for t in re.split(r"\s{2,}", ln.replace("←", "").replace("→", "")) if t.strip()]
            continue
        m = OPT_LINE.match(ln)
        if m:
            opts.append({"n": int(m[2]), "label": m[4], "desc": "", "checked": m[3] == "✔" if m[3] else None})
            if m[1]:
                cursor = ("opt", int(m[2]))
            continue
        m = SUBMIT_LINE.match(ln)
        if m and opts:
            submit = True
            if m[1]:
                cursor = ("submit", None)
            continue
        if opts:
            opts[-1]["desc"] = (opts[-1]["desc"] + " " + ln.strip()).strip()
        else:
            text.append(ln.strip())
    poll = any(o["label"] == "Chat about this" for o in opts)
    if poll:     # «Type something» (или уже вписанный текст) — вариант прямо перед «Chat about this»
        k = next(i for i, o in enumerate(opts) if o["label"] == "Chat about this")
        if k > 0 and not any("Submit answers" == o["label"] for o in opts):
            opts[k - 1]["other"] = True
    return {"open": True, "poll": poll, "tabs": tabs, "text": "\n".join(text), "options": opts,
            "multi": any(o["checked"] is not None for o in opts), "submit_row": bool(submit),
            "cursor": cursor, "footer": lines[foot].strip() if foot < len(lines) else ""}


def op_dialog(req):
    pane = _check_pane(req.get("pane"))
    return parse_dialog(_tmux("capture-pane", "-p", "-J", "-t", pane))


def op_dialog_act(req):
    """Действие в открытом диалоге; ответ — диалог после действия (или open=false, если закрылся).
    pick n — цифра (одиночный: выбрать и дальше; множественный: галочка);
    text n text — свой вариант в поле n; next — у множественного перейти дальше (строка Submit + Enter).
    Порядок клавиш проверен на Claude Code 2.1; в поле текста ←/→ и цифры попадают в текст — выходим только ↓."""
    pane = _check_pane(req.get("pane"))
    d = op_dialog({"pane": pane})
    if not d["open"]:
        raise RuntimeError("диалог уже закрыт")
    act, nums = req.get("act"), [o["n"] for o in d["options"]]

    def key(k, pause=0.25):
        _tmux("send-keys", "-t", pane, k)
        time.sleep(pause)

    def move_to(idx):          # idx — позиция в списке вариантов (+ строка Submit в конце)
        cur = d["cursor"]
        pos = len(nums) if cur and cur[0] == "submit" else (nums.index(cur[1]) if cur else 0)
        for _ in range(abs(idx - pos)):
            key("Down" if idx > pos else "Up", 0.15)

    if act == "pick":
        n = int(req.get("n"))
        if n not in nums or n > 9:
            raise ValueError(f"нет варианта {n}")
        key(str(n), 0.35 if not d["multi"] else 0.15)
    elif act == "text":
        n, text = int(req.get("n")), (req.get("text") or "").strip()
        if n not in nums or not text:
            raise ValueError("нужен номер поля и текст")
        if d["multi"]:
            move_to(nums.index(n))
        else:
            key(str(n), 0.4)
        _paste(pane, text); time.sleep(0.4)
        if not d["multi"]:
            key("Enter", 0.35)
    elif act == "next":
        if not d["submit_row"]:
            raise ValueError("здесь нет перехода дальше")
        # строка Submit стоит сразу после поля своего текста, до «Chat about this»
        k = next((i for i, o in enumerate(d["options"]) if o.get("other")), len(nums) - 1)
        move_to(k + 1)
        key("Enter", 0.35)
    else:
        raise ValueError(f"неизвестное действие {act!r}")
    return op_dialog({"pane": pane})


UPLOAD_DIR = HOME / ".agentdeck" / "uploads"
UPLOAD_MAX = 15 * 1024 * 1024
VIDEO_MAX = 64 * 1024 * 1024   # отдача видео в ленту (op image); на загрузки не влияет, MAX_BODY касается только запросов
VIDEO_TYPES = {"mp4": "video/mp4", "webm": "video/webm"}
UPLOAD_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp", "text/plain": "txt"}   # txt — большая вставка текста из деки


def op_upload(req):
    """Картинка/большой текст из панели (base64) -> файл на машине агента; агенту уходит путь, Claude читает его сам."""
    import base64
    import secrets
    ext = UPLOAD_TYPES.get(req.get("mime"))
    # любой другой файл: имя оригинала (очищенное) сохраняется как есть, чтобы агент видел расширение
    safe = re.sub(r"[^\w.-]", "_", os.path.basename(req.get("name") or ""))[:80].lstrip(".") if not ext else ""
    if not ext and not safe:
        raise ValueError(f"тип не поддерживается: {req.get('mime')!r}")
    data = base64.b64decode(req.get("data") or "", validate=True)
    if not data or len(data) > UPLOAD_MAX:
        raise ValueError(f"размер {len(data)} байт (лимит {UPLOAD_MAX})")
    UPLOAD_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    p = UPLOAD_DIR / (f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}" + (f".{ext}" if ext else f"-{safe}"))
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return {"path": str(p), "bytes": len(data)}


FILE_B64_MAX = 96 * 1024 * 1024   # отдача произвольного файла через op file (base64, для удалённых машин); локальные — стримом GET /api/file


def upload_file_path(path):
    """Файл для скачивания из деки — ТОЛЬКО прямо из UPLOAD_DIR (иначе это чтение любого файла машины). Агент кладёт файл туда сам (cp)."""
    p = Path(os.path.realpath(path or ""))
    if p.parent != Path(os.path.realpath(UPLOAD_DIR)) or not p.is_file():
        raise ValueError("не файл из ~/.agentdeck/uploads/ (скопируй файл туда и дай путь оттуда)")
    return p


def op_file(req):
    """[файл: …] в ленте -> скачать любой файл из uploads (для удалённых машин, base64; локальные идут стримом GET /api/file)."""
    import base64
    p = upload_file_path(req.get("path"))
    n = p.stat().st_size
    if n > FILE_B64_MAX:
        raise ValueError(f"файл {n >> 20} МБ больше {FILE_B64_MAX >> 20} МБ для удалённой машины")
    return {"name": p.name, "size": n, "data": base64.b64encode(p.read_bytes()).decode()}


def op_image(req):
    """Отдать загруженную картинку для ленты — ТОЛЬКО из UPLOAD_DIR (иначе это чтение любого файла машины)."""
    import base64
    p = Path(os.path.realpath(req.get("path") or ""))
    if p.parent != Path(os.path.realpath(UPLOAD_DIR)) or not p.is_file():
        raise ValueError("не файл из uploads")
    mime = {v: k for k, v in UPLOAD_TYPES.items()}.get(p.suffix[1:])
    if not mime and p.suffix[1:] in VIDEO_TYPES:   # [видео: …] в ленте
        mime = VIDEO_TYPES[p.suffix[1:]]
        if p.stat().st_size > VIDEO_MAX:
            raise ValueError(f"видео больше {VIDEO_MAX >> 20} МБ")
    elif not mime or p.stat().st_size > UPLOAD_MAX:
        raise ValueError("не картинка")
    return {"mime": mime, "data": base64.b64encode(p.read_bytes()).decode()}


def op_key(req):
    pane = _check_pane(req.get("pane"))
    key = req.get("key")
    if key not in ALLOWED_KEYS:
        raise ValueError(f"key not allowed: {key}")
    _tmux("send-keys", "-t", pane, key)
    return {"ok": True}


def _claude_bin():
    return shutil.which("claude") or str(HOME / ".local" / "bin" / "claude")


def _ensure_onboarded(acc_dir):
    """Новая папка аккаунта без пройденного онбординга вешает интерактивный claude на выборе темы.
    Ставим только онбординг/тему; доверие к папке — отдельно, `_trust_if_ours` (только папки под ~/claude-work);
    чужая папка — вопрос отвечает человек через «Экран» (сессия видна в списке как starting)."""
    if account_info(acc_dir)["default"]:
        return
    p = Path(acc_dir) / ".claude.json"
    d = _read_json(p)
    if d is None or d.get("hasCompletedOnboarding"):
        return
    d["hasCompletedOnboarding"] = True
    d.setdefault("theme", "dark")
    tmp = str(p) + ".agentdeck.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh, indent=2)
    os.replace(tmp, p)


def _trust_if_ours(cwd, acc_dir):
    """Доверие папке (слово пользователя 2026-10-28: ставить автоматом) — только для папок под ~/claude-work (цепочка/проекты,
    user_decisions 2026-09-29). Чужая папка — вопрос остаётся человеку через «Экран»."""
    try:
        try:
            Path(cwd).resolve().relative_to((HOME / "claude-work").resolve())   # py3.6: без is_relative_to
        except ValueError:
            return
        here = Path(__file__).resolve().parent
        sys.path[:0] = [str(here), str(here.parent / "infra" / "chain")]   # копия trust_dir.py лежит рядом с деком (серверы без claude-system)
        from trust_dir import trust
        trust(cwd, None if account_info(acc_dir)["default"] else acc_dir)
    except Exception as e:
        print(f"_trust_if_ours: {e!r}", file=sys.stderr)


def _is_claude(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            argv = fh.read().split(b"\0")
    except OSError:
        return False
    return bool(argv) and os.path.basename(argv[0].decode(errors="replace")) == "claude"


_TRUST_DONE = {}


def _autopass_trust(pane, path):
    """Страховка к _trust_if_ours: если claude всё же встал на «Is this a project you created or one you trust?» в папке под ~/claude-work —
    выбрать «Yes, I trust this folder» (курсор стоит на «No, exit»: Down, Enter). Не чаще раза в 20 с на pane; чужие папки не трогаем."""
    try:
        Path(path).resolve().relative_to((HOME / "claude-work").resolve())
    except ValueError:
        return False
    if time.time() - _TRUST_DONE.get(pane, 0) < 20:
        return False
    try:
        txt = _tmux("capture-pane", "-p", "-t", pane)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False
    if "Yes, I trust this folder" not in txt or "No, exit" not in txt:
        return False
    _TRUST_DONE[pane] = time.time()
    _tmux("send-keys", "-t", pane, "Down"); time.sleep(0.5); _tmux("send-keys", "-t", pane, "Enter")
    return True


def _pending_tmux(known_panes):
    """tmux-сессии deck-*, в которых claude ещё не зарегистрировался (висит на trust/онбординге/логине)."""
    try:
        out = _tmux("list-panes", "-a", "-F", "#{session_name}\t#{pane_id}\t#{pane_current_path}\t#{session_created}\t#{pane_pid}")
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return []
    res = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 5:
            continue
        sess, pane, path, created, ppid = parts
        if not sess.startswith(("deck-", "hop-")) or pane in known_panes or not _is_claude(ppid):
            continue
        if _autopass_trust(pane, path):          # вопрос доверия папке нашего проекта прошли сами (слово пользователя 16.11)
            continue
        if not sess.startswith("deck-"):
            continue
        res.append({"sid": "tmux-" + pane.lstrip("%"), "live": True, "name": sess[5:], "cwd": path,
                    "status": "starting", "pane": pane, "tmux_session": sess, "pending": True,
                    "updated_at": float(created or 0), "account": "?", "account_dir": None,
                    "last_prompt": "", "preview": "ещё не запустился — открой «Экран»", "transcript": None})
    return res


def op_spawn(req):
    """Новый агент в отдельной tmux-сессии. CLAUDE_CONFIG_DIR — ВНУТРИ команды сессии (урок ARCHITECTURE_CURRENT)."""
    name = req.get("name") or ""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", name):
        raise ValueError("name: латиница/цифры/._- до 40")
    acc_dir = req.get("account_dir")
    dirs = {str(d): d for d in account_dirs()}
    if acc_dir not in dirs:
        raise ValueError("unknown account_dir")
    created = False
    if req.get("project_rel"):             # папки проекта на этой машине может не быть — создаём по образцу хаба
        pd = _project_dir(req["project_rel"]); created = not pd.is_dir(); pd.mkdir(parents=True, exist_ok=True); cwd = str(pd)
    else:
        cwd = os.path.expanduser(req.get("cwd") or _local_conf().get("default_cwd") or "~")
    if not os.path.isdir(cwd):
        raise ValueError(f"no such dir: {cwd}")
    cwd = os.path.realpath(cwd)            # доверие папке хранится по точному пути: симлинк (/root/claude-work → /mnt/c/...) = недоверенный путь, statusLine молчит
    _ensure_onboarded(acc_dir)
    _trust_if_ours(cwd, acc_dir)
    tsess = req.get("tmux_session") or f"deck-{name}"
    env = (["env", "-u", "CLAUDE_CONFIG_DIR"] if account_info(acc_dir)["default"]
           else ["env", f"CLAUDE_CONFIG_DIR={acc_dir}"])
    env.append(f"HOME={Path.home()}")   # после опций (-u): `env HOME=… -u X cmd` пытается запустить «-u» (код 127). Без HOME у claude нет statusLine и git-credentials (ноут/WSL, дека без HOME в окружении)
    cmd = [*env, _claude_bin(), "-n", name]
    if req.get("permission_mode"):
        cmd += ["--permission-mode", req["permission_mode"]]
    if req.get("model"):
        cmd += ["--model", req["model"]]
    if req.get("remote_control"):
        cmd += ["--remote-control", name]
    if (req.get("prompt") or "").strip():
        cmd.append(req["prompt"])
    _tmux("new-session", "-d", "-s", tsess, "-x", "200", "-y", "50", "-c", cwd, *cmd)
    # «запущен» без проверки врал: claude мог упасть сразу (доверие папке, вход, обновление) — сессия исчезала молча.
    # Держим панель после выхода, ждём 4 с; упала — забираем её последний вывод в журнал и в ответ, сессию убираем.
    try:
        _tmux("set-option", "-t", tsess, "remain-on-exit", "on")
        time.sleep(4)
        st = _tmux("list-panes", "-t", tsess, "-F", "#{pane_dead} #{pane_dead_status}").split()
        if st and st[0] == "1":
            tail = _screen_tail(_tmux("list-panes", "-t", tsess, "-F", "#{pane_id}").split()[0], 14)
            LOG.error("spawn %s: claude завершился сразу (код %s), cwd=%s account=%s\n%s", name, st[1] if len(st) > 1 else "?", cwd, acc_dir, tail)
            try:
                _tmux("kill-session", "-t", tsess)
            except RuntimeError:
                pass
            raise RuntimeError(f"claude завершился сразу (код {st[1] if len(st) > 1 else '?'}): {tail[-400:]}")
        _tmux("set-option", "-t", tsess, "remain-on-exit", "off")
    except RuntimeError as e:
        if "завершился сразу" in str(e):
            raise
        LOG.error("spawn %s: сессия %s пропала после старта: %s (cwd=%s account=%s)", name, tsess, e, cwd, acc_dir)
        raise RuntimeError(f"сессия {tsess} пропала сразу после старта ({e}); см. ~/.agentdeck/logs/ops.log")
    LOG.info("spawn %s: сессия %s жива, cwd=%s account=%s", name, tsess, cwd, acc_dir)
    return {"ok": True, "tmux_session": tsess, "created_dir": cwd if created else None}


CHAIN_ROLES = ("worker", "research", "fixer", "dispatcher", "meta", "watcher", "searcher", "explainer", "mechanic", "senior", "tracer")
ROUTINE_FILE = {"watcher": "DISPATCHER"}


def op_projects(_req):
    """Папки проектов для окна «Новый агент»: где есть `.llm/chain/TASK.md` (проект цепочки) под ~/claude-work/projects; плюс default_cwd."""
    root = HOME / "claude-work" / "projects"
    if not root.is_dir():
        return {"projects": [], "default": "", "default_rel": None}   # новая машина без проектов
    found = []
    for dp, dn, fn in os.walk(root):          # глубина проекта в дереве разная (proj/proj2/myproject) — обходим до 5 уровней
        depth = Path(dp).relative_to(root).parts
        if (Path(dp) / ".llm" / "chain" / "TASK.md").exists():
            found.append(Path(dp)); dn[:] = []; continue
        dn[:] = [d for d in dn if not d.startswith(".") and d not in ("node_modules", "__pycache__", "journals", "reports")] if len(depth) < 5 else []
    found += [d for d in sorted(root.iterdir()) if d.is_dir() and not d.name.startswith(".") and d not in found]   # и корни проектов (proj) — для свободных агентов
    found.sort()
    out = [{"path": str(p), "label": str(p.relative_to(root)), "rel": p.relative_to(root).as_posix()} for p in found]
    dflt = os.path.expanduser(_local_conf().get("default_cwd") or "")
    if dflt and dflt not in {o["path"] for o in out}:
        out.insert(0, {"path": dflt, "label": dflt.replace(str(HOME), "~"), "rel": None})
    rel = next((o["rel"] for o in out if o["path"] == dflt), None)
    return {"projects": out, "default": dflt, "default_rel": rel}


def op_catalog(req):
    """Привязка проектов к машинам (слово пользователя 16.11: впн «обычно» на софии/хельсинки; запрета нет — на хабе тоже можно, просто внизу списка с пометкой).
    Файл ~/.agentdeck/projects_catalog.json на ХАБЕ: {проект: [машины]}. Это мягкая привязка (порядок/пометка), не запрет.
    {add: {rel, machine}} — добавить машину проекту (создаёт запись); без аргументов — вернуть весь каталог."""
    f = Path.home() / ".agentdeck" / "projects_catalog.json"
    cat = _read_json(f) or {}
    add = req.get("add")
    if add:
        rel, m = add.get("rel") or "", add.get("machine") or ""
        if not re.fullmatch(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*", rel) or ".." in rel.split("/") or not re.fullmatch(r"[A-Za-z0-9._-]+", m):
            raise ValueError("catalog add")
        ms = cat.setdefault(rel, [])
        if m not in ms:
            ms.append(m)
            f.parent.mkdir(parents=True, exist_ok=True); tmp = f.with_name(f.name + ".tmp"); tmp.write_text(json.dumps(cat, ensure_ascii=False, indent=1)); os.replace(tmp, f)
    return {"catalog": cat}


def _project_dir(rel):
    """Папка проекта на ЭТОЙ машине по относительному пути от ~/claude-work/projects (список проектов берётся с хаба)."""
    parts = Path(rel).parts
    if not parts or Path(rel).is_absolute() or ".." in parts or not all(re.fullmatch(r"[A-Za-z0-9._-]+", x) for x in parts):
        raise ValueError(f"project_rel: {rel!r}")
    return HOME / "claude-work" / "projects" / Path(*parts)


def _intro_prompt(role, name, cwd, routine, machine=""):
    """Вводное сообщение новому агенту: что читать про фреймворк цепочки, про его роль и про проект (слово пользователя 16.11).
    Включаются только существующие на этой машине файлы; нет рутины роли (машина без ~/claude-work/system) — пусто, как раньше."""
    if not routine.exists():
        return ""
    sysd = HOME / "claude-work" / "system" / "llm"
    cwd = Path(cwd)
    def have(p):
        return Path(p).exists()
    lines = [f"Ты {role} цепочки, номер {name}. Проект: {cwd.name} ({cwd}).", "Прочитай по порядку:"]
    fw = [x for x in (sysd / "START_HERE.md",) if have(x)]
    if fw:
        lines.append("1) Общая вводная (что это, где что лежит, где грабли; ARCHITECTURE_CURRENT.md целиком не читай — только разделы по ссылкам рутины): " + ", ".join(str(x) for x in fw) + ".")
    lines.append(f"2) Твоя роль — {role}: {routine}; выполни её §Старт.")
    mreadme = HOME / "claude-work" / "system" / "infra" / "machines" / machine / "README.md" if machine else None
    proj = [x for x in (cwd / ".llm" / "context" / "pitfalls.md", mreadme, cwd / ".llm" / "chain" / "TASK.md", cwd / ".llm" / "chain" / "STATUS.md", cwd / ".llm" / "context", cwd / "knowledge" / "INDEX.md") if have(x)]
    if proj:
        lines.append("3) Что за проект и где грабли (pitfalls.md — грабли проекта, README машины — грабли этой машины; читай углублённо): " + ", ".join(str(x) for x in proj) + ".")
    else:
        lines.append("3) Проект новый: описания (.llm/chain/TASK.md) пока нет — спроси пользователя, какая цель проекта, и не начинай работу без неё.")
    return " ".join(lines)   # одна строка: многострочный paste в tmux не отправляется Enter-ом (infra.md)


def op_next_name(req):
    """Имя нового агента цепочки `<маш>-<проект>-<роль>-N`: N — следующий после занятых (живые tmux-сессии, журналы роли,
    finished_-метки в папке проекта). Заодно — tmux-сессия `hop-<имя>` и стартовое сообщение по рутине роли."""
    machine, role = req.get("mname") or "", req.get("role") or ""   # «machine» сервер забирает на маршрутизацию, поэтому mname
    if not re.fullmatch(r"[a-z0-9]+", machine) or role not in CHAIN_ROLES:
        raise ValueError("machine/role")
    cwd = _project_dir(req["project_rel"]) if req.get("project_rel") else Path(os.path.expanduser(req.get("cwd") or _local_conf().get("default_cwd") or "~"))
    proj = re.sub(r"[^a-z0-9]", "", cwd.name.lower())
    line = req.get("line") or ""   # буква линии ЛЮБОЙ роли («b» → worker-b1, research-b1); пусто/«a» — линия A (worker-N); линий не больше трёх (a–c)
    line = "" if line == "a" else line
    if line and not re.fullmatch(r"[bc]", line):
        raise ValueError("line: a, b или c")
    rx = re.compile(rf"^{machine}-(?:{re.escape(proj)}-)?{role}-{line}(\d+)$")
    names = _tmux("list-sessions", "-F", "#{session_name}").splitlines()
    names = [re.sub(r"^(?:hop-|deck-)+", "", n, count=1) for n in names]   # py3.6: без removeprefix
    names += [p.stem for p in (cwd / "journals" / role).glob("*.log")]
    names += [p.name[len("finished_"):] for p in (cwd / "journals" / "_sentinel").glob("finished_*")]
    nums = [int(m.group(1)) for m in map(rx.match, names) if m]   # без := — на hel-first python 3.6
    name = f"{machine}-{proj}-{role}-{line}{max(nums, default=0) + 1}" if proj else f"{machine}-{role}-{line}{max(nums, default=0) + 1}"
    routine = HOME / "claude-work" / "system" / "llm" / "routines" / f"{ROUTINE_FILE.get(role, role.upper())}_ROUTINE.md"
    prompt = _intro_prompt(role, name, cwd, routine, machine)
    return {"name": name, "tmux_session": "hop-" + name, "prompt": prompt, "cwd": str(cwd), "exists": cwd.is_dir()}


_WHISPER = {}
_WHISPER_LOCK = threading.Lock()


def op_transcribe(req):
    """Распознавание речи Whisper (faster-whisper, CPU int8) — параллельный вариант диктовке браузера. Вход: data — base64 аудио
    (webm/opus из MediaRecorder и пр., декодирует av), model — small|medium|large-v3, lang. Модель грузится при первом вызове."""
    import base64, tempfile
    size = req.get("model") or _local_conf().get("whisper_model") or "medium"
    if size not in ("tiny", "base", "small", "medium", "large-v3"):
        raise ValueError("model")
    raw = base64.b64decode(req.get("data") or "")
    if len(raw) < 1000:
        return {"text": "", "sec": 0, "model": size}
    with _WHISPER_LOCK:                    # один распознаватель за раз: 4 ядра хаба
        if size not in _WHISPER:
            from faster_whisper import WhisperModel
            _WHISPER[size] = WhisperModel(size, device="cpu", compute_type="int8", cpu_threads=4)
        t0 = time.time()
        with tempfile.NamedTemporaryFile(suffix=".webm") as fh:
            fh.write(raw); fh.flush()
            segs, info = _WHISPER[size].transcribe(fh.name, language=req.get("lang") or "ru", vad_filter=True, beam_size=1,
                                                   condition_on_previous_text=False)
            text = " ".join(s.text.strip() for s in segs).strip()
    return {"text": text, "sec": round(time.time() - t0, 1), "audio_sec": round(info.duration, 1), "model": size}


def op_ping(_req):
    import socket
    return {"host": socket.gethostname(), "user": os.environ.get("USER"), "home": str(HOME),
            "claude": _claude_bin() if os.path.exists(_claude_bin()) else None,
            "tmux": shutil.which("tmux"), "accounts": len(account_dirs())}


OPS = {"projects": op_projects, "catalog": op_catalog, "transcribe": op_transcribe, "next_name": op_next_name, "ping": op_ping, "accounts": op_accounts, "sessions": op_sessions, "read": op_read,
       "screen": op_screen, "send": op_send, "key": op_key, "spawn": op_spawn,
       "upload": op_upload, "image": op_image, "file": op_file, "dialog": op_dialog, "dialog_act": op_dialog_act}


def dispatch(req):
    name = req.get("op")
    op = OPS.get(name)
    if not op:
        LOG.error("unknown op %r", name)
        return {"error": f"unknown op {name!r}"}
    t0 = time.time()
    try:
        res = op(req)
        if name in _LOGGED_OPS:
            LOG.info("op=%s ok %.2fs %s", name, time.time() - t0, _req_brief(req))
        return res
    except Exception as e:  # ошибка одной операции не должна ронять relay/сервер
        LOG.exception("op=%s FAILED %.2fs %s", name, time.time() - t0, _req_brief(req))
        return {"error": f"{type(e).__name__}: {e}"}
