"""What a session handled, for the side panel: the images, documents and pages it wrote, edited, read or sent, and the
artifacts it published, read from its transcript and its subagents'. The only code that decides whether a file may be
served: it must be recorded there, be of a known type, and sit inside ROOTS with no dot-folder on the way.

A file a shell command made (a screenshot script, say) counts when its path is in the command or its output and the file
changed while the call ran. After /clear the conversation before it is read too (its `derived-from` record).

Transcripts only grow, so each is read once and then only from where the last read stopped. Nothing is written."""

import html
import json
import os
import re
import stat
import threading
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from markdown_it import MarkdownIt

import board
import settings

KINDS = {".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image", ".webp": "image", ".svg": "image",
         ".md": "markdown", ".markdown": "markdown", ".html": "html", ".htm": "html", ".pdf": "pdf"}
ROOTS = [settings.projects_dir(), Path.home() / "uploads" / "claude", Path(f"/tmp/claude-{os.getuid()}")]
MAX_BYTES = 20 * 1024 * 1024
MARKDOWN_MAX = 500_000  # characters; formatting takes about 2.6 s a megabyte, in the process that carries the terminal
SESSIONS_KEPT = 8
RANK = ("read", "changed", "edited", "wrote", "sent")  # a file keeps the strongest thing done to it
ARTIFACTS = "mcp__claude-artifacts__"
SINGLE = {"Write": "wrote", "Edit": "edited", "Read": "read"}
PUBLISHERS = {ARTIFACTS + n for n in ("publish_files", "publish_version", "edit_version", "create_from_type")}
DOCS_BATCH = "mcp__claude_ai_Claude_Docs__batch"  # a Claude Doc is born by this call with container.create
SHELL = "Bash"
SHELL_PATH = re.compile(r"(?<![\w/.~@%+-])((?:~|\.{1,2})?/?[\w.+@%-]+(?:/[\w.+@%-]+)*\.(?:"
                        + "|".join(k[1:] for k in KINDS) + r"))(?![\w/-])", re.IGNORECASE)
SHELL_SCAN = 64 * 1024  # bytes of a command's output looked through
SHELL_MOST = 40  # paths taken from one call
SLACK = 2.0  # seconds: a file's time against the transcript's
BEFORE_MOST = 5  # conversations followed back through /clear

_sessions: OrderedDict[str, dict] = OrderedDict()  # session id -> {transcript path: its state}
_lock = threading.Lock()


def forget() -> None:
    with _lock:
        _sessions.clear()


# ---- reading transcripts ----


def _paths(tool: str, given: dict) -> list[tuple[str, str]]:
    """(path as given, what was done) for one tool call."""
    if tool in SINGLE:
        found, how = [given.get("file_path")], SINGLE[tool]
    else:
        files = given.get("files")
        files = files if isinstance(files, list) else []
        how = "sent"
        if tool == "SendUserFile":
            found = files
        elif tool == ARTIFACTS + "publish_files":
            found = [f.get("path") for f in files if isinstance(f, dict)]
        else:
            found = []
    return [(p, how) for p in found if isinstance(p, str) and p and "\0" not in p]


def _doc_title(tool: str, given: dict) -> str | None:
    """The name a Claude Doc is born with, or None when the call does not make one (an edit or read is no card)."""
    container = given.get("container") if tool == DOCS_BATCH else None
    made = container.get("create") if isinstance(container, dict) else None
    return str(made.get("name") or "Doc") if isinstance(made, dict) else None


def _artifacts(content, title: str | None = None) -> list[tuple[str, str]]:
    """(link, title) from a publish result. A Docs result is JSON then prose, its link under frame, its name in the call."""
    out = []
    for block in content if isinstance(content, list) else [{"type": "text", "text": content}]:
        if not isinstance(block, dict) or not isinstance(block.get("text"), str):
            continue
        try:
            got = json.JSONDecoder().raw_decode(block["text"].lstrip())[0]
        except ValueError:
            continue
        if not isinstance(got, dict):
            continue
        frame = got.get("frame") if isinstance(got.get("frame"), dict) else {}
        url = got.get("url") or frame.get("url")
        if isinstance(url, str) and url.startswith("https://claude.ai/"):
            out.append((url, title or str(got.get("title") or "Artifact")))
    return out


def _text(content) -> str:
    if isinstance(content, str):
        return content[:SHELL_SCAN]
    blocks = content if isinstance(content, list) else []
    return "\n".join(b["text"] for b in blocks if isinstance(b, dict) and isinstance(b.get("text"), str))[:SHELL_SCAN]


def _shell_made(cwd: str, at: str, command: str, done: str, output) -> list[str]:
    """Paths of shown kinds named in a command or its output whose file changed while it ran. Files it only read, or
    that change later, are left out; one remade later by another command is recorded from that command."""
    try:
        since, until = (datetime.fromisoformat(t).timestamp() for t in (at, done))
    except ValueError:
        return []
    out = []
    for found in SHELL_PATH.findall(command[:SHELL_SCAN] + "\n" + _text(output)):
        path = os.path.normpath(os.path.join(cwd, os.path.expanduser(found)))
        if path in out:
            continue
        try:
            if since - SLACK <= os.stat(path).st_mtime <= until + SLACK:
                out.append(path)
        except (OSError, ValueError):
            continue
        if len(out) >= SHELL_MOST:
            break
    return out


def _note_file(files: dict, path: str, how: str, at: str) -> None:
    seen = files.get(path)
    if seen:
        how, at = max(how, seen["how"], key=RANK.index), max(at, seen["at"])
    files[path] = {"how": how, "at": at}


def _note_artifact(artifacts: dict, url: str, title: str, at: str) -> None:
    if url not in artifacts or at >= artifacts[url]["at"]:
        artifacts[url] = {"title": title, "at": at}


def _take(state: dict, raw: bytes) -> None:
    """One transcript line. A call counts once its result arrives and is not an error."""
    try:
        line = json.loads(raw)
    except ValueError:
        return
    message = line.get("message") if isinstance(line, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return
    at = str(line.get("timestamp") or "")
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            tool, given = block.get("name"), block.get("input")
            if not isinstance(tool, str) or not isinstance(given, dict):
                continue
            cwd = str(line.get("cwd") or "/")
            if tool == SHELL:
                if isinstance(given.get("command"), str):
                    state["waiting"][str(block.get("id"))] = ("shell", cwd, at, given["command"])
                continue
            files = [(os.path.normpath(os.path.join(cwd, p)), how) for p, how in _paths(tool, given)]
            doc = _doc_title(tool, given)
            if files or tool in PUBLISHERS or doc:
                state["waiting"][str(block.get("id"))] = (files, tool in PUBLISHERS or bool(doc), doc)
        elif block.get("type") == "tool_result":
            call = state["waiting"].pop(str(block.get("tool_use_id")), None)
            if call is None or block.get("is_error"):
                continue
            if call[0] == "shell":
                for path in _shell_made(*call[1:], at, block.get("content")):
                    _note_file(state["files"], path, "changed", at)
                continue
            for path, how in call[0]:
                _note_file(state["files"], path, how, at)
            for url, title in _artifacts(block.get("content"), call[2]) if call[1] else []:
                _note_artifact(state["artifacts"], url, title, at)


def _catch_up(path: Path, state: dict | None) -> dict | None:
    """Read what was added since the last time, up to the last whole line; from the start if the file was replaced."""
    try:
        with path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            if state is None or st.st_ino != state["inode"] or st.st_size < state["offset"]:
                state = {"inode": st.st_ino, "offset": 0, "waiting": {}, "files": {}, "artifacts": {}}
            if st.st_size == state["offset"]:
                return state
            fh.seek(state["offset"])
            added = fh.read()
    except OSError:
        return None
    end = added.rfind(b"\n") + 1
    for raw in added[:end].split(b"\n"):
        if b'"tool_use"' in raw or b'"tool_result"' in raw:
            _take(state, raw)
    state["offset"] += end
    return state


def _cleared_from(path: Path) -> str | None:
    """The session this one was started from by /clear, from the `derived-from` record near its start."""
    try:
        with path.open("rb") as fh:
            head = fh.read(SHELL_SCAN)
    except OSError:
        return None
    for raw in head.split(b"\n"):
        if b'"derived-from"' not in raw:
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        for s in line.get("sessions") or [] if isinstance(line, dict) else []:
            if isinstance(s, dict) and s.get("via") == "clear" and board.SESSION_ID.match(str(s.get("id") or "")):
                return s["id"]
    return None


def _transcripts(session_id: str) -> list[Path]:
    """The session's transcripts and its subagents', then those of the conversations before it in the same window."""
    projects, out, seen = board.CLAUDE_DIR / "projects", [], set()
    while session_id and session_id not in seen and len(seen) <= BEFORE_MOST:
        seen.add(session_id)
        main = sorted(projects.glob(f"*/{session_id}.jsonl"))
        out += main + sorted(projects.glob(f"*/{session_id}/subagents/**/*.jsonl"))
        session_id = _cleared_from(main[0]) if main else None
    return out


def recorded(session_id: str) -> dict:
    out = {"files": {}, "artifacts": {}}
    if not board.SESSION_ID.match(session_id or ""):
        return out
    transcripts = _transcripts(session_id)
    with _lock:
        before = _sessions.pop(session_id, {})
        states = {}
        for path in transcripts:
            state = _catch_up(path, before.get(str(path)))
            if state is not None:
                states[str(path)] = state
        if states:
            _sessions[session_id] = states
            while len(_sessions) > SESSIONS_KEPT:
                _sessions.popitem(last=False)
        for state in states.values():
            for path, f in state["files"].items():
                _note_file(out["files"], path, f["how"], f["at"])
            for url, a in state["artifacts"].items():
                _note_artifact(out["artifacts"], url, a["title"], a["at"])
    return out


# ---- which files may be shown ----


def kind_of(path) -> str | None:
    return KINDS.get(os.path.splitext(str(path))[1].lower())


def allowed(path: str) -> Path | None:
    """The real path when it may be served, symlinks followed, whether or not the file is still there."""
    if not kind_of(path):
        return None
    try:
        real = Path(path).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if not kind_of(real):
        return None
    for root in ROOTS:
        root = root.resolve()
        if real.is_relative_to(root):
            return None if any(part.startswith(".") for part in real.relative_to(root).parts) else real
    return None


def _file_item(path: str, real: Path, f: dict) -> dict:
    try:
        v = real.stat().st_mtime_ns if real.is_file() else 0
    except OSError:
        v = 0
    return {"type": "file", "path": path, "name": os.path.basename(path), "folder": board.short_path(os.path.dirname(path)),
            "kind": kind_of(real), "how": f["how"], "at": f["at"], "gone": not v, "v": v}


def listing(session_id: str, limit: int = 60) -> dict:
    got = recorded(session_id)
    rows = [(f["at"], path, real) for path, f in got["files"].items() if (real := allowed(path))]
    rows += [(a["at"], url, None) for url, a in got["artifacts"].items()]
    rows.sort(key=lambda r: r[:2], reverse=True)
    items = [_file_item(key, real, got["files"][key]) if real
             else {"type": "artifact", "url": key, "title": got["artifacts"][key]["title"], "at": at} for at, key, real in rows[:limit]]
    return {"items": items, "more": max(0, len(rows) - limit)}


def read(session_id: str, path: str) -> tuple[str, bytes]:
    """(kind, contents) of a file this session handled. LookupError when it did not, or the file may not be shown."""
    real = allowed(path) if path in recorded(session_id)["files"] else None
    if real is None:
        raise LookupError(path)
    try:
        # the links were followed and judged above, so none is followed now; a pipe must not hang the request
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as e:
        raise FileNotFoundError(path) from e
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES:
        os.close(fd)
        raise ValueError("too big") if stat.S_ISREG(st.st_mode) else FileNotFoundError(path)
    with open(fd, "rb") as fh:
        data = fh.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:  # it grew meanwhile
        raise ValueError("too big")
    kind = kind_of(real)
    if kind == "pdf" and b"%PDF-" not in data[:1024]:
        raise ValueError("not a PDF")
    return kind, data


# ---- Markdown ----


def _link_open(self, tokens, i, options, env):
    """Links open in a new tab. Relative ones point at files on disk, not at pages here, so they stay plain text."""
    href = str(tokens[i].attrGet("href") or "")
    if href.lower().startswith(("http://", "https://", "mailto:")):
        tokens[i].attrSet("target", "_blank")
        tokens[i].attrSet("rel", "noopener noreferrer")
    else:
        tokens[i].attrs.pop("href", None)
    return self.renderToken(tokens, i, options, env)


_md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
_md.add_render_rule("link_open", _link_open)


def markdown(text: str) -> str:
    return _md.render(text) if len(text) <= MARKDOWN_MAX else f"<pre>{html.escape(text)}</pre>"
