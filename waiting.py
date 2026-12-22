"""Waiting state from Claude Code hooks: a Notification of kind permission_prompt lights the red lamp until the registry
shows any status update after the event (plus a grace) or a UserPromptSubmit arrives.
Registry status "busy" means not at a prompt (a prompt shows "waiting"), so busy always clears it. Stores only the latest event per session."""

EVENTS = ("Notification", "UserPromptSubmit")
GRACE_MS = 2000  # absorbs a registry write made at the moment the prompt appears
KINDS = ("permission_prompt", "idle_prompt")


def record(conn, session_id: str, event: str, kind: str | None, message: str, now_ms: int, reg: dict | None = None) -> dict | None:
    if event not in EVENTS:
        return None
    if event == "UserPromptSubmit":
        conn.execute("DELETE FROM hook_events WHERE session_id=?", (session_id,))
        conn.commit()
        return {"session_id": session_id, "event": event, "kind": kind, "message": message or "", "at": now_ms, "pushed": 0}
    if kind not in KINDS:
        return None
    if kind != "permission_prompt":  # an idle_prompt must not erase an unanswered permission prompt
        old = conn.execute("SELECT * FROM hook_events WHERE session_id=? AND kind='permission_prompt'", (session_id,)).fetchone()
        if old and not (reg is not None and spell_over(dict(old), reg)):
            return dict(old)
    prev = conn.execute("SELECT * FROM hook_events WHERE session_id=?", (session_id,)).fetchone()
    # a new event in the same spell keeps `pushed`; only a spell that is over (or no row) starts again at 0
    keep = 1 if prev and prev["pushed"] and not (reg is not None and spell_over(dict(prev), reg)) else 0
    conn.execute(
        "INSERT INTO hook_events(session_id, event, kind, message, at, pushed) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(session_id) DO UPDATE SET event=excluded.event, kind=excluded.kind, message=excluded.message, "
        "at=excluded.at, pushed=?",
        (session_id, event, kind, (message or "")[:500], now_ms, keep, keep),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM hook_events WHERE session_id=?", (session_id,)).fetchone())


def rows(conn) -> dict[str, dict]:
    return {r["session_id"]: dict(r) for r in conn.execute("SELECT * FROM hook_events")}


def spell_over(row: dict, reg: dict) -> bool:
    """The registry was updated (any status) later than the event plus the grace: the prompt has been answered."""
    return (reg.get("statusUpdatedAt") or reg.get("updatedAt") or 0) > row["at"] + GRACE_MS


def state(row: dict | None, reg: dict) -> str | None:
    if not row or row.get("kind") != "permission_prompt" or reg.get("status") == "busy" or spell_over(row, reg):
        return None
    return "permission"


def should_push(row: dict, active: int, enabled: bool) -> bool:
    return bool(enabled and row.get("kind") in KINDS and not row.get("pushed") and active == 0)


def push(url: str, title: str, body: str, click: str | None) -> bool:
    """POST to an ntfy topic. Any error is False; the caller leaves `pushed` at 0."""
    import base64
    import urllib.request

    if not title.isascii():  # RFC 2047, which ntfy decodes
        title = "=?UTF-8?B?" + base64.b64encode(title.encode("utf-8")).decode() + "?="
    headers = {"Title": title, "Tags": "claude"}
    if click:
        headers["Click"] = click
    try:
        req = urllib.request.Request(url, data=(body or "waiting").encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def mark_pushed(conn, session_id: str, at: int) -> None:
    conn.execute("UPDATE hook_events SET pushed=1 WHERE session_id=? AND at=?", (session_id, at))
    conn.commit()
