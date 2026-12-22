"""Plan usage limits (5-hour session and weekly), as last seen by a Claude Code status line on this server.

Claude Code hands its status line command `rate_limits` on every refresh; ~/.claude/hooks/statusline.py (in the
claude-config repo) saves them to LIMITS_FILE. This module only reads that file. There is no per-model (Fable)
figure in that feed; that one is only in Claude Code's own /usage.
"""

import datetime
import json
import time
from pathlib import Path

WINDOWS = (("five_hour", "Current session", "5-hour window"), ("seven_day", "This week", "all models"))


def _reset_label(epoch: float, now: float) -> str:
    dt = datetime.datetime.fromtimestamp(epoch).astimezone()
    today = datetime.datetime.fromtimestamp(now).astimezone().date()
    if dt.date() == today:
        return dt.strftime("today %H:%M")
    return dt.strftime("%A %H:%M")


def read(path: Path, now: float | None = None) -> dict | None:
    """{'at', 'host', 'windows': [{key, label, sub, pct, resets, reset_passed}]} or None when there is no file yet."""
    now = time.time() if now is None else now
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    limits = raw.get("rate_limits") or {}
    windows = []
    for key, label, sub in WINDOWS:
        w = limits.get(key)
        if not isinstance(w, dict) or not isinstance(w.get("used_percentage"), (int, float)):
            continue
        resets_at = w.get("resets_at")
        passed = isinstance(resets_at, (int, float)) and resets_at <= now
        windows.append({
            "key": key,
            "label": label,
            "sub": sub,
            # After its reset the saved figure is stale; nobody has used it since (or the status line would have
            # written a newer one), so 0% is the honest reading.
            "pct": 0.0 if passed else float(w["used_percentage"]),
            "resets": _reset_label(resets_at, now) if isinstance(resets_at, (int, float)) and not passed else None,
            "reset_passed": passed,
        })
    if not windows:
        return None
    return {"at": raw.get("at"), "host": raw.get("host"), "windows": windows}
