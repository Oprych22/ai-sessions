"""The workspace sidebar: board rows grouped by project, with the sessions that need an answer pulled out on top.
Pure functions over what board.board() returns; nothing here reads a file or talks to tmux."""

import datetime
import os
from pathlib import Path

import board

ORDER = {"needs": 0, "starting": 1, "busy": 2, "shell": 3, "open": 4, "idle": 5, "ended": 6}
ATTENTION = ("needs", "starting")
OLD_AFTER_MS = 2 * 24 * 3600 * 1000  # ended sessions in a ~/code project older than this are left out of the sidebar


def epoch_ms(value) -> int:
    """Epoch milliseconds from the registry's number or a transcript's ISO string; 0 when missing or malformed."""
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def project_of(cwd: str | None, code_root: Path) -> tuple[str, str]:
    """(key, label): the first folder under ~/code. The two catch-all keys start with ~, which no project folder does."""
    path = Path(cwd or "/")
    if path == code_root:
        return "~code", "code (no project)"
    if path.is_relative_to(code_root):
        name = path.relative_to(code_root).parts[0]
        return name, name
    return "~other", "Home and other"


def state_of(row: dict) -> str:
    status = row.get("status")
    if row.get("needs") or status == "waiting":
        return "needs"
    if status in ORDER:
        return status
    return "idle" if row.get("live") else "ended"


def _item(row: dict, project: str) -> dict:
    since = epoch_ms(row.get("status_since"))
    return {"id": row["id"], "title": row["title"], "state": state_of(row), "word": row.get("status_word") or "",
            "since": since, "last_active": max(since, epoch_ms(row.get("last_active"))), "window": row.get("tmux"),
            "project": project, "provider": None}


def _other_item(w: dict, project: str, session: dict | None = None) -> dict:
    """A Gemini or Local window: titled by the OpenCode session it shows, else by its folder."""
    return {"id": f"other:{w['name']}", "title": session["title"] if session else project, "state": "open",
            "word": "open", "since": w["created"] * 1000, "last_active": w["activity"] * 1000, "window": w["name"],
            "project": project, "provider": w["provider"], "session": session["id"] if session else None}


def _ended_item(provider: str, s: dict, project: str) -> dict:
    """An OpenCode session with no window open."""
    return {"id": f"other:{provider}:{s['id']}", "title": s["title"], "state": "ended", "word": "ended",
            "since": s["updated"], "last_active": s["updated"], "window": None, "project": project,
            "provider": provider, "session": s["id"], "cwd": s["directory"], "cwd_short": board.short_path(s["directory"])}


def _bot_item(b: dict, project: str) -> dict:
    """A task of the bot (bot_runs.py). It has no window: it opens as a read-only log."""
    return {"id": f"bot:{b['task']}", "title": b["title"], "state": b["state"], "word": b["word"], "since": b["since"],
            "last_active": b["last_active"], "window": None, "project": project, "provider": "bot"}


def _order(item: dict) -> tuple:
    return ORDER[item["state"]], -item["last_active"]


def build(data: dict, code_root: Path, other_sessions: dict | None = None, cutoff_ms: int = 0, bots: list[dict] = ()) -> dict:
    """other_sessions is others.cached() (empty without the optional others.py): {(provider, folder): sessions}, empty when nothing is known.
    Ended sessions of a ~/code project last active before cutoff_ms get old=True: still listed (an address can open
    one), but the sidebar leaves them out. Live ones and the two catch-all groups are never old.
    bots is bot_runs.rows(): while a task runs, its row stands in for its headless session's."""
    projects: dict[str, dict] = {}
    running = {b["session"] for b in bots if b["state"] != "ended"}
    rows = [(r.get("cwd"), bool(r.get("live")), lambda label, r=r: _item(r, label)) for r in data["live"] + data["ended"]
            if r["id"] not in running or r.get("tmux")]
    rows += [(b["cwd"], b["state"] != "ended", lambda label, b=b: _bot_item(b, label)) for b in bots]
    cache = {(prov, os.path.realpath(folder)): found for (prov, folder), found in (other_sessions or {}).items()}
    windows = [(w, os.path.realpath(w["path"]) if w.get("path") else None) for w in data.get("other", [])]
    taken: set[str] = set()
    for w, folder in windows:
        found = cache.get((w["provider"], folder), [])
        alone = sum(1 for o, f in windows if o["provider"] == w["provider"] and f == folder)
        others = board.others()
        session = others.match(w, found, alone) if found and others else None
        if session:
            taken.add(session["id"])
        rows.append((w.get("path"), True, lambda label, w=w, session=session: _other_item(w, label, session)))
    for (provider, _folder), found in cache.items():
        for ses in found:
            if ses["id"] not in taken:
                taken.add(ses["id"])  # one row per id, whatever keys list it
                rows.append((ses["directory"], False, lambda label, p=provider, s=ses: _ended_item(p, s, label)))
    for cwd, live, make in rows:
        key, label = project_of(cwd, code_root)
        p = projects.setdefault(key, {"key": key, "label": label, "last_used": 0, "live": 0, "sessions": [],
                                      "path": None if key.startswith("~") else str(code_root / key)})
        item = make(label)
        item["old"] = item["state"] == "ended" and not key.startswith("~") and item["last_active"] < cutoff_ms
        p["sessions"].append(item)
        p["live"] += live
        p["last_used"] = max(p["last_used"], item["last_active"])
    for p in projects.values():
        p["sessions"].sort(key=_order)
    ordered = sorted(projects.values(), key=lambda p: (not p["live"], -p["last_used"], p["label"]))
    needs = sorted((s for p in ordered for s in p["sessions"] if s["state"] in ATTENTION), key=_order)
    return {"needs": needs, "projects": ordered}
