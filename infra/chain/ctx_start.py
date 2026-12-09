#!/usr/bin/env python3
"""ctx_start — софт сессии «от старта»: софт = c_start + W (fixer-17, 2026-12-07, слово пользователя через meta-4).
c_start — ctx% сессии через START_DELAY_S (10 мин) после её первой записи в usage_log (старт = первая запись; это и есть конец
стартового чтения: рутина, HANDOFF, STATUS). Кэш: <проект>/journals/_sentinel/ctx_start_<имя> (одно число).
W — рабочий запас роли: <проект>/.llm/chain/corridors.json {"<роль>": {"work": W}} ("worker-s" для старшего worker'а).
Есть W и c_start — софт = min(c_start + W, хард − 1); иначе вызывающий берёт прежний фиксированный софт (проектный/класс)."""
import json, re, time
from pathlib import Path

START_DELAY_S = 600
LOOKBACK_H = 6          # окно для первого расчёта: тик каждые 5–10 мин, поэтому старт ещё в окне; старше — c_start неизвестен, фиксированный софт


def corridor_key(role: str, name: str) -> str:
    return role + "-s" if re.fullmatch(r"s\d+", (name or "").rsplit("-", 1)[-1]) else role


def _cache(proj, name) -> Path:
    return Path(proj) / "journals" / "_sentinel" / f"ctx_start_{name}"


def c_start_from_pts(pts, now=None):
    """pts [(ts, ctx%)] по возрастанию ts → ctx% на START_DELAY_S после первой записи; рано (< 10 мин) или нет данных — None."""
    now = now or time.time()
    pts = [p for p in pts if p[1] is not None]
    if not pts or now - pts[0][0] < START_DELAY_S:
        return None
    t = pts[0][0] + START_DELAY_S
    for ts, c in pts:
        if ts >= t:
            return float(c)
    return float(pts[-1][1])


def get_c_start(proj, name, pts, now=None):
    f = _cache(proj, name)
    try:
        return float(f.read_text().strip())
    except (OSError, ValueError):
        pass
    if pts and (now or time.time()) - pts[0][0] > LOOKBACK_H * 3600 - 1800:
        return None     # начало окна не совпадает со стартом сессии
    c = c_start_from_pts(pts, now)
    if c is not None:
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f"{c:g}\n")
        except OSError:
            pass
    return c


def work_of(proj, key):
    try:
        v = float(json.loads((Path(proj) / ".llm" / "chain" / "corridors.json").read_text(encoding="utf-8"))[key]["work"])
        return v if v > 0 else None
    except Exception:
        return None


def start_soft(proj, role, name, pts, hard, now=None):
    """-> (софт, c_start, W) или None (нет W или c_start — вызывающий использует фиксированный софт)."""
    W = work_of(proj, corridor_key(role, name))
    if W is None:
        return None
    c0 = get_c_start(proj, name, pts, now)
    if c0 is None:
        return None
    return int(round(min(c0 + W, hard - 1))), c0, W


def pending(proj, role, name) -> bool:
    """W задан, а c_start ещё не измерен (первые 10 мин): фиксированный софт тут ложный, вызывающий берёт хард − 1."""
    return work_of(proj, corridor_key(role, name)) is not None and not _cache(proj, name).exists()


def text(c0, W, soft) -> str:
    return f"старт {c0:.0f}% + запас {W:g} = софт {soft}%"
