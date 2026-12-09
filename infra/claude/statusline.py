#!/usr/bin/env python3
"""Claude Code statusLine script — Python port of ~/claude-work/system/infra/claude/statusline.js.

Same behaviour, no Node dependency (the VPS hub has python3 but not node).
Reads the statusLine JSON payload on stdin, then:
  * writes the full payload to $CLAUDE_CONFIG_DIR/last_status.json, or
    ~/.claude/last_status.json if unset (inspectable later);
  * appends a compact record to <project_dir>/.claude/usage_log.jsonl
    (size-rotated) — the telemetry the token dashboard / night-agent chain read;
  * prints a one-line status to stdout.

Wire up per-machine (NOT project-scoped, does not travel with the repo) in
~/.claude/settings.json:
    {"statusLine": {"type": "command",
                    "command": "python3 ~/colab/infra/claude/statusline.py",
                    "refreshInterval": 60}}
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

MAX_BYTES = 5 * 1024 * 1024
KEEP_LINES = 10000


def _get(d, *path):
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _account_label(home):
    """Short label for the active CLAUDE_CONFIG_DIR — 'default' for ~/.claude,
    else the config dir's basename with a leading '.claude-' stripped (so
    '.claude-acct1' -> 'acct1'). Session 52: lets you tell which Anthropic
    account a terminal window is on at a glance, not just in the log."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")
    base = os.path.basename(os.path.normpath(config_dir))
    if base == ".claude":
        return "default"
    if base.startswith(".claude-"):
        return base[len(".claude-"):]
    return base


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        sys.stdout.write("statusline: bad json")
        return

    home = os.path.expanduser("~")
    account = _account_label(home)
    # Per-account path, not a fixed ~/.claude one — see statusline.js for why
    # (two accounts alternating on one machine would otherwise clobber
    # each other's last-known status).
    config_dir_for_status = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")
    try:
        with open(os.path.join(config_dir_for_status, "last_status.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except OSError:
        pass  # non-fatal

    project_dir = _get(data, "workspace", "project_dir") or data.get("cwd")
    if project_dir:
        try:
            log_dir = os.path.join(project_dir, ".claude")
            os.makedirs(log_dir, exist_ok=True)
            log_path = os.path.join(log_dir, "usage_log.jsonl")
            usage = _get(data, "context_window", "current_usage") or {}
            config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")
            record = {
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                "session_id": data.get("session_id"),
                "account": os.path.basename(os.path.normpath(config_dir)),
                "model": _get(data, "model", "display_name"),
                "cost_usd": _get(data, "cost", "total_cost_usd"),
                "ctx_pct": _get(data, "context_window", "used_percentage"),
                "five_hour_pct": _get(data, "rate_limits", "five_hour", "used_percentage"),
                "five_hour_resets_at": _get(data, "rate_limits", "five_hour", "resets_at"),
                "seven_day_pct": _get(data, "rate_limits", "seven_day", "used_percentage"),
                "seven_day_resets_at": _get(data, "rate_limits", "seven_day", "resets_at"),
                "input_tokens": usage.get("input_tokens"),
                "cache_read_tokens": usage.get("cache_read_input_tokens"),
                "cache_creation_tokens": usage.get("cache_creation_input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "cache_ttl": _get(data, "prompt_cache", "ttl"),
            }
            if data.get("session_name"):   # имя из `claude -n` — нужно графане для агентов другой машины (ноут), у которых на хабе нет sid-файла
                record["name"] = data["session_name"]
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
            if os.path.getsize(log_path) > MAX_BYTES:
                with open(log_path, "r", encoding="utf-8") as f:
                    lines = [ln for ln in f.read().split("\n") if ln]
                dropped = lines[:-KEEP_LINES]
                if dropped:  # отрезанное — в архив (длинные окна графиков: недельный лимит); раньше терялось
                    with open(log_path.replace(".jsonl", "_archive.jsonl"), "a", encoding="utf-8") as f:
                        f.write("\n".join(dropped) + "\n")
                with open(log_path, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines[-KEEP_LINES:]) + "\n")
        except OSError:
            pass  # non-fatal

    model = _get(data, "model", "display_name") or "unknown"
    cur_dir = _get(data, "workspace", "current_dir") or data.get("cwd") or ""
    parts = [model, account, os.path.basename(cur_dir)]
    cost = _get(data, "cost", "total_cost_usd")
    if isinstance(cost, (int, float)):
        parts.append(f"${cost:.2f}")
    ctx = _get(data, "context_window", "used_percentage")
    if isinstance(ctx, (int, float)):
        parts.append(f"ctx {ctx:.0f}%")
    p5h = _get(data, "rate_limits", "five_hour", "used_percentage")
    if isinstance(p5h, (int, float)):
        seg = f"5h {p5h:.0f}%"
        resets = _get(data, "rate_limits", "five_hour", "resets_at")
        if isinstance(resets, (int, float)):
            rem = int(resets - time.time())
            if rem > 0:
                seg += f" (reset {rem // 3600}h{rem % 3600 // 60}m)"
        parts.append(seg)
    p7d = _get(data, "rate_limits", "seven_day", "used_percentage")
    if isinstance(p7d, (int, float)):
        seg = f"7d {p7d:.0f}%"
        resets = _get(data, "rate_limits", "seven_day", "resets_at")
        if isinstance(resets, (int, float)):
            rem = int(resets - time.time())
            if rem > 0:
                seg += f" (reset {rem // 86400}d{rem % 86400 // 3600}h)"
        parts.append(seg)
    line = " | ".join(p for p in parts if p)
    try:
        sys.stdout.write(line)
    except UnicodeEncodeError:
        sys.stdout.buffer.write(line.encode("utf-8", "replace"))


if __name__ == "__main__":
    main()
