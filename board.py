"""Reads what Claude Code leaves on disk and merges it into one list.

Sources, all under ~/.claude:
- sessions/<pid>.json   the live registry: pid, sessionId, cwd, tmux pane, status (idle / busy / shell). An entry is
                        trusted only when the pid is still alive AND its kernel start time matches, so a reused pid
                        never shows a dead session as running.
- projects/<slug>/<id>.jsonl   the transcripts. Only the head and tail are read (titles, last prompt and cost live
                        near the end; cwd and the first prompt at the start), and the result is cached in SQLite by
                        (size, mtime), so a page load is a stat() per file.
- tmux list-sessions    which windows exist and whether a terminal is attached.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import settings
from svc import db
import waiting

CLAUDE_DIR = Path(os.environ.get("CLAUDE_DIR") or Path.home() / ".claude").expanduser()
HEAD_BYTES = 64 * 1024
TAIL_BYTES = 256 * 1024
WHOLE_FILE_MAX = HEAD_BYTES + TAIL_BYTES
PARSER_VERSION = 4  # bump when read_transcript or _interactive change, so cached rows are re-read
SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TMUX_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$")
NEEDS_WORDS = {"permission": "needs you: permission"}
STATUS_WORDS = {"busy": "working", "idle": "waiting for you", "shell": "in a shell command", "waiting": "needs you"}
TMUX = ["tmux"]


# ---- the live registry ----


def proc_start(pid: int) -> str | None:
    """Kernel start time of a pid (field 22 of /proc/<pid>/stat), or None when the process is gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return stat.rsplit(")", 1)[1].split()[19]


def live_sessions() -> dict[str, dict]:
    """sessionId -> registry entry, only for processes that are still the ones the entry describes."""
    out: dict[str, dict] = {}
    for path in sorted((CLAUDE_DIR / "sessions").glob("*.json")):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        pid, sid = entry.get("pid"), entry.get("sessionId")
        if not pid or not sid or proc_start(pid) != str(entry.get("procStart")):
            continue
        pane = entry.get("tmux") or ""
        entry["tmux_session"] = pane.split(":", 1)[0] if pane else None
        if sid in out and (out[sid].get("startedAt") or 0) > (entry.get("startedAt") or 0):
            continue  # the same conversation resumed twice: the newest process is the one to show
        out[sid] = entry
    return out


REQUIRED_REGISTRY = {"pid": int, "sessionId": str, "cwd": str, "procStart": str, "status": str, "updatedAt": int}
KNOWN_STATUS = {"busy", "idle", "shell", "waiting"}


def check_registry(sessions_dir: Path | None = None) -> tuple[str, list[str]]:
    """Does the registry still look the way live_sessions() expects? ("ok"|"warn"|"changed", problems).
    Only interactive entries are checked (an entry with no `kind` counts); a missing tmux key is normal."""
    sessions_dir = sessions_dir or CLAUDE_DIR / "sessions"
    state, problems = "ok", []
    for path in sorted(sessions_dir.glob("*.json")):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # a partial write, or a file removed mid-scan
            if state == "ok":
                state = "warn"
            problems.append(f"unreadable JSON in {path.name}")
            continue
        if not isinstance(entry, dict):
            state = "changed"
            problems.append(f"not an object in {path.name}")
            continue
        if entry.get("kind", "interactive") != "interactive":
            continue
        if isinstance(entry.get("pid"), int) and isinstance(entry.get("procStart"), str) and proc_start(entry["pid"]) != entry["procStart"]:
            continue  # a dead process: live_sessions() skips it too
        for key, typ in REQUIRED_REGISTRY.items():
            if key not in entry:
                state = "changed"
                problems.append(f"{key} missing in {path.name}")
            elif not isinstance(entry[key], typ) or isinstance(entry[key], bool):
                state = "changed"
                problems.append(f"{key} is {type(entry[key]).__name__}, expected {typ.__name__} in {path.name}")
        status = entry.get("status")
        if isinstance(status, str) and status not in KNOWN_STATUS:
            if state == "ok":
                state = "warn"
            problems.append(f"unknown status {status!r} in {path.name}")
    return state, problems


# ---- tmux ----


def tmux(*args: str, timeout: float = 5.0, own_scope: bool = False, stdin: str | None = None) -> subprocess.CompletedProcess:
    """`own_scope` runs tmux in a transient systemd scope of its own. Use it for anything that may start the tmux
    server: a server started from inside the board's (or ttyd's) service would sit in that service's cgroup, and
    restarting the service would kill it and every Claude session with it (incident 2026-11-08)."""
    scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect"] if own_scope and shutil.which("systemd-run") else []
    return subprocess.run([*scope, *TMUX, *args], capture_output=True, text=True, timeout=timeout, check=False, input=stdin)


def active_clients(window: str, now: float | None = None, minutes: int = 10) -> int:
    """tmux clients attached to a session whose last keystroke is within `minutes`; any failure counts as none."""
    now = time.time() if now is None else now
    try:
        res = tmux("list-clients", "-t", window, "-F", "#{client_activity}")
    except (OSError, subprocess.TimeoutExpired):
        return 0
    if res.returncode:
        return 0
    return sum(1 for ln in res.stdout.split() if ln.isdigit() and now - int(ln) <= minutes * 60)


def _cmdline(pid: int) -> list[str]:
    """The pane process's command line (opencode_sessions.match reads `--session` from it); empty when unreadable."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [w.decode("utf-8", "replace") for w in raw.split(b"\0") if w]


def tmux_sessions() -> dict[str, dict]:
    """name -> {attached, activity, created, command, path} for every tmux session on the default server."""
    try:
        res = tmux(
            "list-panes",
            "-a",
            "-F",
            "#{session_name}\t#{session_attached}\t#{session_activity}\t#{session_created}"
            "\t#{pane_current_command}\t#{pane_current_path}\t#{pane_pid}\t#{pane_id}",
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out: dict[str, dict] = {}
    if res.returncode:
        return out
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 8 or parts[0] in out:
            continue
        name, attached, activity, created, command, path, pane_pid, pane_id = parts[:8]
        provider = provider_of_window(name)
        if provider and not others().running(int(pane_pid or 0)):
            provider = None
        claude = None if provider else claude_under(int(pane_pid or 0))  # OpenCode may run a claude command itself
        out[name] = {
            "name": name,
            "attached": attached not in ("", "0"),
            "activity": int(activity or 0),
            "created": int(created or 0),
            "command": command,
            "path": path,
            "claude_pid": claude[0] if claude else None,
            "resume_id": claude[1] if claude else None,
            "pane_id": pane_id,
            "pane_pid": int(pane_pid or 0),
            "provider": provider,
            "cmdline": _cmdline(int(pane_pid or 0)) if provider else [],
        }
    return out


def window_of(reg: dict, windows: dict) -> str | None:
    """The tmux window a registered Claude process is in now. The registry's "session:@win.%pane" is written at
    start-up and goes stale when the window is renamed, so match the pid first, then the pane id, then the name."""
    pid = reg.get("pid")
    # a claude run by an approved OpenCode command inherits its pane and window: it never owns a Gemini or Local window
    windows = {n: w for n, w in windows.items() if not w.get("provider")}
    for name, w in windows.items():
        if pid and w.get("claude_pid") == pid:
            return name
    pane = (reg.get("tmux") or "").rsplit(".", 1)[-1]
    if pane.startswith("%"):
        for name, w in windows.items():
            if w.get("pane_id") == pane:
                return name
    name = reg.get("tmux_session")
    return name if name in windows else None


def starting_windows(windows: dict, live: dict) -> dict[str, str]:
    """session id -> window for `claude --resume <id>` processes that have not registered yet. A window whose Claude
    has registered is not starting, even if its command line names another id: /clear moves the same process to a new
    session id, and the --resume id it was started with is then an ended conversation, not this window."""
    claimed = {window_of(reg, windows) for reg in live.values()}
    out: dict[str, str] = {}
    for n, w in sorted(windows.items(), key=lambda kv: kv[1].get("created") or 0):
        sid = w.get("resume_id")
        if sid and sid not in live and n not in claimed:
            out.setdefault(sid, n)  # two windows resuming the same id: the older one is the one the board acts on
    return out


def _children(pid: int) -> list[int]:
    try:
        return [int(c) for c in Path(f"/proc/{pid}/task/{pid}/children").read_text().split()]
    except (OSError, ValueError):
        return []


def claude_under(pane_pid: int, depth: int = 3) -> tuple[int, str | None] | None:
    """(pid, resumed session id or None) of a `claude` process running in this pane, looking a few levels down
    (tmux -> bash -> claude), or the pane process itself after `exec claude`. Covers the moment before Claude has written its registry entry (the folder-trust
    prompt, startup) and old versions that never do."""
    if not pane_pid or depth < 0:
        return None
    for child in [pane_pid] + _children(pane_pid):
        try:
            argv = Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        name = Path(argv[0].decode("utf-8", "replace")).name if argv and argv[0] else ""
        if name == "claude" or (name in ("node", "bun") and len(argv) > 1 and b"claude" in argv[1]):
            words = [a.decode("utf-8", "replace") for a in argv[1:]]
            resume = None
            for flag in ("--resume", "-r"):
                if flag in words and words.index(flag) + 1 < len(words):
                    resume = words[words.index(flag) + 1]
            return child, (resume if resume and SESSION_ID.match(resume) else None)
        if child != pane_pid:
            found = claude_under(child, depth - 1)
            if found:
                return found
    return None


# ---- transcripts ----


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _is_prompt(line: dict) -> bool:
    """A user line that was typed by a person (not a tool result, a slash command's expansion or an injected note)."""
    if line.get("type") != "user" or line.get("isMeta") or line.get("isSidechain"):
        return False
    text = _text_of((line.get("message") or {}).get("content")).lstrip()
    return bool(text) and not text.startswith("<") and not text.startswith("[Request interrupted")


def _parse_lines(raw: bytes):
    for chunk in raw.split(b"\n"):
        if not chunk.strip():
            continue
        try:
            yield json.loads(chunk)
        except ValueError:
            continue


def read_transcript(path: Path) -> dict:
    """What the board needs from one transcript, reading at most the head and tail of the file."""
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size <= WHOLE_FILE_MAX:
            head, tail = fh.read(), b""
        else:
            head = fh.read(HEAD_BYTES)
            fh.seek(size - TAIL_BYTES)
            tail = fh.read()
            tail = tail.split(b"\n", 1)[1] if b"\n" in tail else b""
    out = {
        "title": None,
        "first_prompt": None,
        "last_prompt": None,
        "cwd": None,
        "entrypoint": None,
        "started": None,
        "last_active": None,
        "cost_usd": None,
        "lines_added": None,
        "lines_removed": None,
        "api_ms": None,
        "tool_ms": None,
        "model_usage": None,
        "prompts": 0,
    }
    for line in _parse_lines(head + tail):
        kind = line.get("type")
        if kind in ("user", "assistant"):
            ts = line.get("timestamp")
            if ts:
                out["started"] = out["started"] or ts
                out["last_active"] = ts
            out["cwd"] = out["cwd"] or line.get("cwd")
            out["entrypoint"] = out["entrypoint"] or line.get("entrypoint")
            if _is_prompt(line):
                out["prompts"] += 1
                text = _text_of(line["message"]["content"]).strip()
                out["first_prompt"] = out["first_prompt"] or text[:300]
                out["last_prompt"] = text[:300]
        elif kind == "ai-title" and line.get("aiTitle"):
            out["title"] = line["aiTitle"]
        elif kind == "last-prompt" and line.get("lastPrompt"):
            out["last_prompt"] = line["lastPrompt"][:300]
        elif kind == "cost-state":
            out["cost_usd"] = line.get("totalCostUSD")
            out["lines_added"] = line.get("totalLinesAdded")
            out["lines_removed"] = line.get("totalLinesRemoved")
            out["api_ms"] = line.get("totalAPIDuration")
            out["tool_ms"] = line.get("totalToolDuration")
            out["model_usage"] = line.get("modelUsage")
    if not out["cwd"]:
        out["cwd"] = "/" + path.parent.name.strip("-").replace("-", "/")
    if size > WHOLE_FILE_MAX:
        out["prompts"] = None  # unknown: the middle of the file was skipped
    return out


def _interactive(meta: dict) -> bool:
    """Sessions a person typed into. `claude -p` runs (entrypoint sdk-cli) and hook-only files are left out."""
    has_words = bool(meta.get("first_prompt") or meta.get("last_prompt") or meta.get("title"))
    if meta.get("entrypoint") == "cli":
        return has_words
    return meta.get("entrypoint") is None and bool(meta.get("first_prompt"))


def scan_transcripts(conn) -> list[dict]:
    """Every interactive transcript, from the cache where (size, mtime) still match, re-read otherwise."""
    cached = {
        r["session_id"]: r
        for r in conn.execute("SELECT session_id, path, size, mtime, interactive, data FROM transcripts")
    }
    seen, rows, dirty = set(), [], []
    projects = CLAUDE_DIR / "projects"  # missing until Claude Code has run once on this computer
    for project_dir in sorted(projects.iterdir()) if projects.is_dir() else []:
        if not project_dir.is_dir():
            continue
        for path in project_dir.glob("*.jsonl"):
            sid = path.stem
            if not SESSION_ID.match(sid):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            seen.add(sid)
            hit = cached.get(sid)
            if hit and hit["size"] == st.st_size and abs(hit["mtime"] - st.st_mtime) < 1e-6:
                data = json.loads(hit["data"])
                if data.get("v") == PARSER_VERSION:
                    if hit["interactive"]:
                        rows.append({"id": sid, "path": hit["path"], **data})
                    continue
            try:
                meta = read_transcript(path)
            except OSError:
                continue
            interactive = _interactive(meta)
            meta["v"] = PARSER_VERSION
            dirty.append((sid, str(path), st.st_size, st.st_mtime, int(interactive), json.dumps(meta)))
            if interactive:
                rows.append({"id": sid, "path": str(path), **meta})
    if dirty:
        conn.executemany(
            "INSERT INTO transcripts (session_id, path, size, mtime, interactive, data) VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(session_id) DO UPDATE SET path=excluded.path, size=excluded.size, mtime=excluded.mtime,"
            " interactive=excluded.interactive, data=excluded.data",
            dirty,
        )
    gone = set(cached) - seen
    if gone:
        conn.executemany("DELETE FROM transcripts WHERE session_id = ?", [(g,) for g in gone])
    if dirty or gone:
        conn.commit()
    return rows


# ---- the merged board ----


def short_path(path: str | None) -> str:
    home = str(Path.home())
    if not path:
        return "~"
    return "~" + path[len(home) :] if path == home or path.startswith(home + "/") else path


def board(conn, idle_close_after: int = 0) -> dict:
    live = live_sessions()
    windows = tmux_sessions()
    hidden = {r[0] for r in conn.execute("SELECT session_id FROM hidden")}
    kept = {r[0] for r in conn.execute("SELECT session_id FROM kept")}
    auto_closed = {r[0]: dict(r) for r in conn.execute("SELECT session_id, closed_at, window FROM auto_closed")}
    names = {r[0]: r[1] for r in conn.execute("SELECT session_id, name FROM tmux_names")}
    rows = scan_transcripts(conn)
    known = {r["id"] for r in rows}
    for sid, reg in live.items():  # running, but the transcript is not on disk yet (or not readable)
        if sid not in known and reg.get("kind", "interactive") == "interactive":
            rows.append({"id": sid, "title": reg.get("name"), "first_prompt": None, "last_prompt": None, "cwd": reg.get("cwd"),
                         "started": None, "last_active": None, "cost_usd": None, "lines_added": None, "prompts": None})
    now = db.now_iso()
    events = waiting.rows(conn)
    remembered = []
    claimed_windows = set()
    starting = starting_windows(windows, live)
    for row in rows:
        reg = live.get(row["id"])
        row["hidden"] = row["id"] in hidden
        row["kept"] = row["id"] in kept
        row["auto_closed"] = None
        row["idle_minutes"] = None
        row["closes_in"] = None
        row["cwd_short"] = short_path(row.get("cwd"))
        row["title"] = row.get("title") or (row.get("first_prompt") or row.get("last_prompt") or "Untitled session")[:90]
        row["live"] = bool(reg)
        row["needs"] = None
        row["tmux"] = None
        row["attached"] = False
        if reg:
            raw = reg.get("status") or "idle"
            row["status"] = raw
            row["status_word"] = STATUS_WORDS.get(raw, raw)
            row["status_since"] = reg.get("statusUpdatedAt")
            row["needs"] = waiting.state(events.get(row["id"]), reg)
            if row["needs"]:
                row["status_word"] = NEEDS_WORDS[row["needs"]]
            row["pid"] = reg["pid"]
            row["cwd_short"] = short_path(reg.get("cwd") or row.get("cwd"))
            row["idle_minutes"] = idle_minutes(reg)
            row["claude_url"] = claude_url(reg)
            name = window_of(reg, windows)
            if name:
                row["tmux"] = name
                row["attached"] = windows.get(name, {}).get("attached", False)
                claimed_windows.add(name)
                if names.get(row["id"]) != name:
                    remembered.append((row["id"], name, now))
                if idle_close_after and row["idle_minutes"] is not None and not row["kept"] and not row["attached"]:
                    row["closes_in"] = max(0, round(idle_close_after - row["idle_minutes"]))
        elif row["id"] in starting:
            name = starting[row["id"]]
            row["live"] = True
            row["status"] = "starting"
            row["status_word"] = "starting: answer Claude's prompt in the terminal"
            row["status_since"] = windows[name]["created"] * 1000
            row["pid"] = windows[name]["claude_pid"]
            row["tmux"] = name
            row["attached"] = windows[name]["attached"]
            claimed_windows.add(name)
            if names.get(row["id"]) != name:
                remembered.append((row["id"], name, now))
        else:
            row["status"] = "ended"
            row["status_word"] = "ended"
            row["last_tmux"] = names.get(row["id"])
            row["auto_closed"] = auto_closed.get(row["id"])
    remember_windows(conn, remembered)
    import preview  # here, not at the top: preview imports board

    ss_text = None
    for row in rows:
        row["previews"] = []
        w = windows.get(row["tmux"]) if row["live"] and row.get("tmux") else None
        if w and row.get("cwd"):
            if ss_text is None:
                ss_text = preview.ss_output() or ""
            row["previews"] = preview.for_row(row["cwd"], w.get("pane_pid"), ss_text)
    order = {"waiting": 0, "starting": 0, "busy": 1, "shell": 2, "idle": 3}
    live_rows = sorted(
        (r for r in rows if r["live"]), key=lambda r: (order.get(r["status"], 3), -(r.get("status_since") or 0))
    )
    ended_rows = sorted((r for r in rows if not r["live"]), key=lambda r: r.get("last_active") or "", reverse=True)
    idle_windows = sorted(
        (w for n, w in windows.items() if n not in claimed_windows and not w.get("provider")), key=lambda w: w["activity"], reverse=True
    )
    for w in idle_windows:  # a claude process the registry does not know (an older instance of a resumed session)
        w["stray_claude"] = bool(w.get("claude_pid"))
    return {
        "live": live_rows,
        "ended": [r for r in ended_rows if not r["hidden"]],
        "hidden": [r for r in ended_rows if r["hidden"]],
        "windows": idle_windows,
        "other": sorted((w for w in windows.values() if w.get("provider")), key=lambda w: w["activity"], reverse=True),
        "counts": {
            "working": sum(1 for r in live_rows if r["status"] == "busy"),
            "waiting": sum(1 for r in live_rows if r["status"] != "busy"),
            "starting": sum(1 for r in live_rows if r["status"] == "starting"),
            "ended": sum(1 for r in ended_rows if not r["hidden"]),
            "windows": sum(1 for w in idle_windows if not w["stray_claude"]),
            "stray": sum(1 for w in idle_windows if w["stray_claude"]),
        },
    }


def claude_url(reg: dict | None) -> str | None:
    """The claude.ai link to a session's Remote Control bridge, or None when it has not connected."""
    bridge = (reg or {}).get("bridgeSessionId")
    return f"https://claude.ai/code/{bridge}" if bridge else None


def running_sessions(conn) -> list[dict]:
    """What the phone's Running tab lists: each registered Claude process that sits in a tmux window, newest activity
    first. Built from board() so titles and activity match the board."""
    rows = [r for r in board(conn)["live"] if r.get("tmux") and r.get("status") != "starting"]
    rows.sort(key=lambda r: r.get("last_active") or "", reverse=True)
    seen: set[str] = set()
    out = []
    for r in rows:  # window_of can map two registry entries to one window (the name fallback): keep the newest
        if r["tmux"] in seen:
            continue
        seen.add(r["tmux"])
        out.append({"window": r["tmux"], "title": r["title"], "project": Path(r.get("cwd") or "").name or None,
                    "last_active": r.get("last_active"), "claude_url": r.get("claude_url")})
    return out


# ---- actions ----


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (s[:24].rstrip("-") or "claude")


def window_name_for(cwd: str | None) -> str:
    """tmux name from a folder: its basename, or "home" for the home directory itself."""
    if not cwd or Path(cwd) == Path.home():
        return "home"
    return slug(Path(cwd).name) or "home"


def free_name(wanted: str, windows: dict) -> str:
    name = wanted if TMUX_NAME.match(wanted) else slug(wanted)
    if name not in windows:
        return name
    for n in range(2, 100):
        if f"{name}-{n}" not in windows:
            return f"{name}-{n}"
    return f"{name}-{int(time.time())}"


def start_window(name: str, cwd: str, command: str) -> None:
    """A detached tmux session that *is* `command` (a login shell for PATH, then exec), so the window closes the
    moment Claude exits. No shell is left behind: a window on the board always means a Claude session, and the
    name is remembered in `tmux_names` so opening it again resumes the same session."""
    if not TMUX_NAME.match(name):
        raise ValueError("bad tmux name")
    if not Path(cwd).is_dir():
        cwd = str(Path.home())
    res = tmux("new-session", "-d", "-s", name, "-c", cwd, f"bash -lc {shlex.quote('exec ' + command)}", own_scope=True)
    if res.returncode:
        raise RuntimeError(res.stderr.strip() or "tmux refused to start the session")


def claude_command(window: str, *args: str) -> str:
    """The claude command for a board start: always named after the tmux window so the Remote Control session
    shows up under the same name in the Claude app."""
    return " ".join(["claude", "--remote-control", window, *(shlex.quote(a) for a in args)])


def resume(conn, session_id: str, name: str | None = None) -> str:
    """Start (or find) a tmux session running `claude --resume <id>`; returns the tmux name. `name` (the board's
    "called" box) overrides the remembered window name; without it the session goes back where it last ran."""
    if not SESSION_ID.match(session_id):
        raise ValueError("bad session id")
    name = (name or "").strip()
    if name and not TMUX_NAME.match(name):
        raise ValueError("window names use letters, numbers, - and _ only")
    _not_reserved(name)
    live, windows = live_sessions(), tmux_sessions()
    reg = live.get(session_id)
    if reg:
        current = window_of(reg, windows)
        if current:
            return current
    row = conn.execute("SELECT data FROM transcripts WHERE session_id = ?", (session_id,)).fetchone()
    if not row:
        raise LookupError("unknown session")
    meta = json.loads(row["data"])
    if session_id in (starting := starting_windows(windows, live)):
        return starting[session_id]
    remembered = conn.execute("SELECT name FROM tmux_names WHERE session_id = ?", (session_id,)).fetchone()
    wanted = name or (remembered[0] if remembered else window_name_for(meta.get("cwd")))
    name = free_name(wanted, windows)
    start_window(name, meta.get("cwd") or str(Path.home()), claude_command(name, "--resume", session_id))
    conn.execute(
        "INSERT INTO tmux_names (session_id, name, seen_at) VALUES (?, ?, ?)"
        " ON CONFLICT(session_id) DO UPDATE SET name=excluded.name, seen_at=excluded.seen_at",
        (session_id, name, db.now_iso()),
    )
    conn.execute("DELETE FROM hidden WHERE session_id = ?", (session_id,))
    conn.commit()
    return name


def start_new(cwd: str, name: str | None = None, message: str = "") -> str:
    cwd = os.path.expanduser(cwd or "~")
    if not Path(cwd).is_dir():
        raise LookupError("that folder does not exist")
    name = (name or "").strip()
    if name and not TMUX_NAME.match(name):
        raise ValueError("window names use letters, numbers, - and _ only")
    _not_reserved(name)
    name = free_name(name or window_name_for(cwd), tmux_sessions())
    if message.startswith("-"):
        message = " " + message  # or claude reads it as a flag
    start_window(name, cwd, claude_command(name, *([message] if message else [])))
    return name


def _not_reserved(name: str) -> None:
    if provider_of_window(name):
        raise ValueError("names starting gemini-- and local-- are reserved for those sessions")


def end(session_id: str) -> str:
    """Close the tmux session the Claude session runs in (Claude gets SIGHUP and exits); without tmux, SIGTERM."""
    if not SESSION_ID.match(session_id):
        raise ValueError("bad session id")
    live, windows = live_sessions(), tmux_sessions()
    reg = live.get(session_id)
    if not reg:
        name = starting_windows(windows, live).get(session_id)
        if name:
            res = tmux("kill-session", "-t", f"={name}")
            if res.returncode:
                raise RuntimeError(res.stderr.strip() or "tmux could not close the session")
            return f"closed {name} (it was still starting)"
        return "already ended"
    name = window_of(reg, windows)
    if name:
        res = tmux("kill-session", "-t", f"={name}")
        if res.returncode:
            raise RuntimeError(res.stderr.strip() or "tmux could not close the session")
        return f"closed {name}"
    import signal

    os.kill(int(reg["pid"]), signal.SIGTERM)
    return "sent SIGTERM"


def close_window(name: str) -> str:
    if not TMUX_NAME.match(name):
        raise ValueError("bad tmux name")
    windows = tmux_sessions()
    if any(window_of(r, windows) == name for r in live_sessions().values()):
        raise RuntimeError("a Claude session is still running there; end it from its row")
    res = tmux("kill-session", "-t", f"={name}")
    if res.returncode:
        raise RuntimeError(res.stderr.strip() or "tmux could not close the window")
    return f"closed {name}"


def set_hidden(conn, session_id: str, hidden: bool) -> None:
    if not SESSION_ID.match(session_id):
        raise ValueError("bad session id")
    if hidden:
        conn.execute(
            "INSERT OR REPLACE INTO hidden (session_id, hidden_at) VALUES (?, ?)", (session_id, db.now_iso())
        )
    else:
        conn.execute("DELETE FROM hidden WHERE session_id = ?", (session_id,))
    conn.commit()


CODE_ROOT = settings.projects_dir()  # PROJECTS_DIR, default ~/code


def code_dirs() -> list[str]:
    """The project folders under ~/code (each has a CLAUDE.md). A session starts where its project context is."""
    if not CODE_ROOT.is_dir():
        return []
    return [str(p) for p in sorted(CODE_ROOT.iterdir()) if p.is_dir() and not p.name.startswith((".", "_"))]


def _tilde(path: Path) -> str:
    """The path with the home folder written as ~, as a person would type it."""
    home = str(Path.home())
    p = str(path)
    return "~" + p[len(home):] if p == home or p.startswith(home + "/") else p


def new_project_prompt(name: str, about: str = "") -> str:
    slug_ = slug(name) or "project"
    lines = [f"New project: {name}."]
    if about.strip():
        lines.append(about.strip())
    root = _tilde(CODE_ROOT)
    template = settings.new_project_template()
    claude_md = f" with a CLAUDE.md from {template}" if template else ""
    lines.append(
        f"There is no folder for it yet. We are in {root}, the projects root, which is scratch space: do not create "
        f"files here. As soon as there is something worth keeping, create {root}/{slug_}{claude_md}, git init, put "
        f"the work there, and tell me to end this session and start the next one in that folder."
    )
    return "\n".join(lines)


def start_project(name: str, about: str = "") -> str:
    """A session for a project that has no folder yet: runs in ~/code (never ~) with an opening message that says
    when and how to create the folder. The window is named after the project so `cs NAME` finds it later."""
    name = (name or "").strip()
    if not name:
        raise ValueError("give the project a name")
    if len(name) > 60:
        raise ValueError("project names are 60 characters or fewer")
    if not CODE_ROOT.is_dir():
        raise LookupError(f"{_tilde(CODE_ROOT)} does not exist: make it, or set PROJECTS_DIR")
    window = free_name(slug(name) or "project", tmux_sessions())
    start_window(window, str(CODE_ROOT), claude_command(window, new_project_prompt(name, about)))
    return window


def recent_projects(conn) -> list[dict]:
    """One entry per ~/code project, most recently used first (never-used last, ties by name). last_used is the newest
    transcript activity whose cwd is the folder or inside it."""
    latest: dict[str, str] = {}
    for (raw,) in conn.execute("SELECT data FROM transcripts"):
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        cwd, ts = d.get("cwd"), d.get("last_active")
        if cwd and ts:
            latest[cwd.rstrip("/")] = max(ts, latest.get(cwd.rstrip("/"), ""))
    out = []
    for path in code_dirs():
        used = [ts for cwd, ts in latest.items() if cwd == path or cwd.startswith(path + "/")]
        out.append({"name": Path(path).name, "path": path, "last_used": max(used) if used else None})
    out.sort(key=lambda p: p["name"])
    out.sort(key=lambda p: p["last_used"] or "", reverse=True)
    return out


def pane_tail(pane_id: str, lines: int = 12) -> str:
    """The last lines on a tmux pane's screen (what a stuck start is waiting on), or "" when it cannot be read."""
    try:
        res = tmux("capture-pane", "-p", "-t", pane_id, "-S", f"-{lines}")
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if res.returncode:
        return ""
    return "\n".join(res.stdout.rstrip().splitlines()[-lines:])


TRUST_KEY_PAUSE = 0.2
TRUST_YES = "Yes, I trust this folder"
TRUST_YES_SELECTED = re.compile(r"❯\s*" + re.escape(TRUST_YES))
# The question is open only while its menu is drawn with a selected line, not when the words merely appear on screen.
TRUST_MENU = re.compile(r"❯\s*(No, exit|" + re.escape(TRUST_YES) + ")")


def trustable(folder: str) -> bool:
    """Only a project folder under ~/code (the ones the phone can start in) may be trusted from the board."""
    return bool(folder) and os.path.realpath(folder) in {os.path.realpath(d) for d in code_dirs()}


def trust(window: str) -> None:
    """Answer Claude's folder-trust question with "Yes" for a window started in a ~/code project. Claude saves the
    answer itself; the board writes nothing. Enter is only sent once "Yes" is the selected line, since the default
    is "No, exit"."""
    if not TMUX_NAME.match(window or ""):
        raise ValueError("not a window name")
    win = tmux_sessions().get(window)
    if win is None:
        raise LookupError("that window is gone")
    if not trustable(win.get("path") or ""):
        raise ValueError(f"only project folders under {_tilde(CODE_ROOT)} can be trusted from here; use the terminal")
    if any(window_of(r, {window: win}) == window for r in live_sessions().values()):
        raise RuntimeError("Claude has already started in that window")  # keys now would land in its prompt
    pane = win.get("pane_id") or ""
    if not TRUST_MENU.search(pane_tail(pane, 30)):
        raise RuntimeError("Claude isn't asking about trust in that window")
    for presses in range(4):
        if TRUST_YES_SELECTED.search(pane_tail(pane, 30)):
            tmux("send-keys", "-t", pane, "Enter")
            return
        if presses < 3:
            tmux("send-keys", "-t", pane, "Down")
            time.sleep(TRUST_KEY_PAUSE)
    raise RuntimeError("couldn't select \"Yes\" on the trust question; answer it in the terminal")


def start_status(window: str, now: float | None = None, stuck_after: int = 60) -> dict:
    """Where a board start has got to: starting, ready (Remote Control has a bridge session, so the phone can open
    it), stuck (past stuck_after seconds without that) or gone (the window is not there)."""
    if not TMUX_NAME.match(window or ""):
        raise ValueError("not a window name")
    now = time.time() if now is None else now
    windows = tmux_sessions()
    win = windows.get(window)
    other = provider_of_window(window)
    if other:
        return others().other_status(window, other, win, now)
    if win is None:
        return {"state": "gone", "window": window, "age_seconds": None,
                "reason": "The window is gone: Claude exited before it started."}
    age = int(now - (win.get("created") or now))
    out = {"window": window, "age_seconds": age}
    reg = next((r for r in live_sessions().values() if window_of(r, windows) == window), None)
    if not reg:
        # Claude asks about trust before it registers. Say so at once: waiting out stuck_after helps nobody.
        pane = pane_tail(win.get("pane_id") or "", 30)
        if TRUST_MENU.search(pane):
            folder = win.get("path") or ""
            out = {**out, "state": "stuck", "reason": f"Claude is asking whether to trust this folder:\n{folder}"}
            return {**out, "trust_folder": folder} if trustable(folder) else out
    if reg and reg.get("bridgeSessionId"):
        return {**out, "state": "ready", "session_id": reg.get("sessionId"), "name": reg.get("name"),
                "claude_url": claude_url(reg)}
    if age <= stuck_after:
        return {**out, "state": "starting"}
    if reg:
        reason = "Remote Control hasn't connected yet. Open the window on the board to see why."
    else:
        reason = pane_tail(win.get("pane_id") or "") or "Claude has not started yet. Open the window on the board to see why."
    return {**out, "state": "stuck", "reason": reason}


def hostname() -> str:
    """The name in each page's header: BOARD_HOSTNAME, else the computer's own name."""
    if os.environ.get("BOARD_HOSTNAME"):
        return os.environ["BOARD_HOSTNAME"]
    try:
        return Path("/etc/hostname").read_text().strip() or os.uname().nodename
    except OSError:
        return os.uname().nodename


# ---- the workspace's prompt box ----

PROMPT_MAX = 100_000
CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # all but tab and newline


def _asking(conn, session_id: str, reg: dict) -> bool:
    return reg.get("status") == "waiting" or bool(waiting.state(waiting.rows(conn).get(session_id), reg))


def send_prompt(conn, session_id: str, text: str) -> None:
    """Paste text into a session's window and press Enter. Refused (ValueError, with the reason) when Claude is asking
    something, since the text or the Enter could answer it. Control characters are dropped: an escape sequence could end
    the bracketed paste early and the rest would arrive as key presses."""
    text = CONTROLS.sub("", text).strip()
    if not text:
        raise ValueError("there is nothing to send")
    if len(text) > PROMPT_MAX:
        raise ValueError(f"too long to send ({PROMPT_MAX:,} characters at most)")
    windows = tmux_sessions()
    reg = live_sessions().get(session_id)  # read last, so the state is as fresh as it can be
    if not reg:
        raise ValueError("this session is not running, or is still starting")
    if _asking(conn, session_id, reg):
        raise ValueError("Claude is asking you something: answer it in the terminal first")
    window = window_of(reg, windows)
    if not window:
        raise ValueError("this session has no window to send to")
    if windows[window].get("claude_pid") != reg.get("pid"):  # a split window: the pane we know of may be a shell
        raise ValueError("this window has more than one pane, so use the terminal")
    pane, buffer = windows[window]["pane_id"], f"board-{uuid.uuid4().hex}"
    if tmux("display-message", "-p", "-t", pane, "#{pane_in_mode}").stdout.strip() not in ("", "0"):
        tmux("send-keys", "-t", pane, "-X", "cancel")  # scrolled back: Enter would go to tmux, not to Claude
    for args, stdin in ((("load-buffer", "-b", buffer, "-"), text), (("paste-buffer", "-p", "-d", "-b", buffer, "-t", pane), None)):
        if tmux(*args, stdin=stdin).returncode:
            raise ValueError("the window did not take the text")
    time.sleep(TRUST_KEY_PAUSE)
    reg = live_sessions().get(session_id)  # a question may have opened since: Enter would accept its first answer
    if not reg or _asking(conn, session_id, reg):
        raise ValueError("Claude asked something just then. The text may be in the window, but Enter was not sent")
    if tmux("send-keys", "-t", pane, "Enter").returncode:
        raise ValueError("the text is in the window, but Enter did not go through")


# ---- idle closer ----


def set_kept(conn, session_id: str, kept: bool) -> None:
    if not SESSION_ID.match(session_id):
        raise ValueError("bad session id")
    if kept:
        conn.execute("INSERT OR REPLACE INTO kept (session_id, kept_at) VALUES (?, ?)", (session_id, db.now_iso()))
    else:
        conn.execute("DELETE FROM kept WHERE session_id = ?", (session_id,))
    conn.commit()


def idle_minutes(reg: dict, now_ms: float | None = None) -> float | None:
    """How long a registered session has been in its current non-working state, or None while it is working or at a
    permission prompt (status "waiting": someone must answer it, so the idle closer leaves it alone)."""
    if (reg.get("status") or "idle") in ("busy", "waiting"):
        return None
    since = reg.get("statusUpdatedAt") or reg.get("startedAt")
    if not since:
        return None
    return ((now_ms or time.time() * 1000) - since) / 60000


def remember_windows(conn, pairs: list[tuple]) -> None:
    """Record (session_id, window, seen_at) so opening the window later resumes that session. /clear gives the same
    window a new session id, so this must also run when nobody has the board open (the idle closer does it)."""
    if not pairs:
        return
    conn.executemany(
        "INSERT INTO tmux_names (session_id, name, seen_at) VALUES (?, ?, ?)"
        " ON CONFLICT(session_id) DO UPDATE SET name=excluded.name, seen_at=excluded.seen_at",
        pairs,
    )
    conn.commit()


def reap(conn, after_minutes: int, *, include_attached: bool = False) -> list[dict]:
    """Close the tmux window of every registered session that has been waiting longer than after_minutes with no
    terminal attached (unless kept, or include_attached). Returns what was closed; the ended row shows it."""
    if after_minutes <= 0:
        return []
    kept = {r[0] for r in conn.execute("SELECT session_id FROM kept")}
    windows = tmux_sessions()
    live = live_sessions()
    names = {r[0]: r[1] for r in conn.execute("SELECT session_id, name FROM tmux_names")}
    now = db.now_iso()
    remember_windows(conn, [(sid, n, now) for sid, reg in live.items() if (n := window_of(reg, windows)) and names.get(sid) != n])
    closed = []
    for sid, reg in live.items():
        if sid in kept:
            continue
        minutes = idle_minutes(reg)
        if minutes is None or minutes < after_minutes:
            continue
        name = window_of(reg, windows)
        if not name or (windows[name]["attached"] and not include_attached):
            continue
        res = tmux("kill-session", "-t", f"={name}")
        if res.returncode:
            print(json.dumps({"event": "idle-close-failed", "window": name, "detail": res.stderr.strip()}), flush=True)
            continue
        conn.execute(
            "INSERT OR REPLACE INTO auto_closed (session_id, closed_at, window, idle_minutes) VALUES (?, ?, ?, ?)",
            (sid, db.now_iso(), name, int(minutes)),
        )
        conn.commit()
        closed.append({"id": sid, "window": name, "idle_minutes": int(minutes)})
        print(json.dumps({"event": "idle-close", "window": name, "session": sid, "idle_minutes": int(minutes)}), flush=True)
    return closed


# ---- opening a window by name (ttyd and the laptop's cs helper) ----


def plan_open(conn, name: str) -> tuple:
    """What `open NAME` should do: ("attach", window) when the window exists or the session that last ran there is
    live elsewhere; ("resume", session_id, cwd, title, window) when the window was closed (End, the idle closer, a
    reboot) but a session is remembered for it; ("missing", name) otherwise. Never a bare shell: that is what
    `tmux new-session -A` gave and it looked like being dropped into ssh instead of Claude."""
    if not TMUX_NAME.match(name):
        raise ValueError("bad tmux name")
    windows = tmux_sessions()
    if name in windows:
        return ("attach", name)
    if provider_of_window(name):  # ended; never resume a Claude session under that name
        return ("missing", name)
    live = live_sessions()
    rows = conn.execute(
        "SELECT session_id FROM tmux_names WHERE name = ? ORDER BY seen_at DESC", (name,)
    ).fetchall()
    for (sid,) in rows:
        reg = live.get(sid)
        if reg:
            current = window_of(reg, windows)
            if current:
                return ("attach", current)
            continue
        if sid in (starting := starting_windows(windows, live)):
            return ("attach", starting[sid])
        t = conn.execute("SELECT data FROM transcripts WHERE session_id = ?", (sid,)).fetchone()
        meta = json.loads(t["data"]) if t else {}
        title = meta.get("title") or meta.get("first_prompt") or meta.get("last_prompt") or sid[:8]
        return ("resume", sid, meta.get("cwd") or str(Path.home()), title[:80], name)
    return ("missing", name)


def session_info(conn, session_id: str) -> dict | None:
    """What the Changes page needs about one session: id, title, cwd, started, last_active, live. The folder comes
    only from the session's own recorded data. None when the id is malformed or unknown."""
    if not SESSION_ID.match(session_id):
        return None
    live = live_sessions()
    for r in scan_transcripts(conn):
        if r["id"] == session_id:
            title = r.get("title") or (r.get("first_prompt") or r.get("last_prompt") or "Untitled session")[:90]
            cwd = r.get("cwd") or (live.get(session_id) or {}).get("cwd")
            return {"id": session_id, "title": title, "cwd": cwd, "started": r.get("started"),
                    "last_active": r.get("last_active"), "live": session_id in live}
    reg = live.get(session_id)
    if reg and reg.get("kind", "interactive") == "interactive":
        return {"id": session_id, "title": "Untitled session", "cwd": reg.get("cwd"), "started": None,
                "last_active": None, "live": True}
    return None


def overlapping(conn, session_id: str) -> list[str]:
    """Titles of other sessions in the same folder whose [started, last_active] overlaps this one's (a live session
    counts as active until now). Their edits can show up in this session's Changes page."""
    me = session_info(conn, session_id)
    if not me or not me["cwd"]:
        return []
    now = db.now_iso()
    my_end = now if me["live"] else me["last_active"]
    out = []
    live = live_sessions()
    for r in scan_transcripts(conn):
        if r["id"] == session_id or r.get("cwd") != me["cwd"] or not r.get("started"):
            continue
        end = now if r["id"] in live else r.get("last_active")
        if not (me["started"] and my_end and end):
            continue
        if r["started"] <= my_end and me["started"] <= end:
            out.append(r.get("title") or (r.get("first_prompt") or r.get("last_prompt") or "Untitled session")[:90])
    return out


# ---- optional parts ----
# Gemini and Local sessions live in others.py (with providers.py, opencode_sessions.py, continue_note.py and
# open_other.py; optional-files.txt lists them). Without those files every window is a Claude or plain window.
_OPTIONAL = {"others", "providers", "opencode_sessions", "continue_note", "open_other"}
_others_module: object = ...


def others():
    """The others module, or None when its files are not here. Imported on first use: it imports this module."""
    global _others_module
    if _others_module is ...:
        try:
            import others as module
        except ModuleNotFoundError as e:
            if e.name not in _OPTIONAL:
                raise
            module = None
        _others_module = module
    return _others_module


def provider_of_window(name: str) -> str | None:
    """"gemini" or "local" for a window those sessions own (its name is reserved for them), else None."""
    module = others()
    return module.provider_of_window(name) if module else None
