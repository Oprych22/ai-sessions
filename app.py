"""Claude sessions board: every Claude Code session on this server, live or ended, with resume / open / end / hide.

Routes: GET / (the workspace: sidebar and terminal) with GET /api/workspace[/<id>], GET /board (every session as a
list), GET /api/workspace/<id>/shown and /s/<id>/file?p= (the side panel: files a session handled, sandboxed; shown.py),
GET /s/<id>/diff (its changes), GET /api/bot/<task> (a bot run's log; bot_runs.py), GET /api/sessions (the list as JSON), GET /api/projects /api/running /api/app
/api/app.apk and POST /api/start (the phone launcher, token or Basic), POST /resume /new /end /close-window /hide /unhide,
GET /status and /api/status (every ~/code project by its README Status: line; project_status.py),
GET /paste, POST /api/paste and GET /paste/img/<name> (paste an image, get a path for Claude; paste.py), GET /health.
Everything but /health needs HTTP Basic auth (BOARD_USER / BOARD_PASS from ~/.config/claude-sessions/keys.env, written
by setup.sh); the same pair protects the ttyd terminal, so the browser asks once.
"""

import base64
import datetime
import json
import functools
import getpass
import os
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from svc import auth, config, db, web  # noqa: E402

config.load_env("claude-sessions", __file__)

import board  # noqa: E402
import diffview  # noqa: E402
import limits  # noqa: E402
import paste  # noqa: E402
import preview  # noqa: E402
import project_status  # noqa: E402
import settings  # noqa: E402
import shown  # noqa: E402
import terminal_proxy  # noqa: E402
import usage  # noqa: E402
import waiting  # noqa: E402
import workspace  # noqa: E402

DB_PATH = Path(config.get("DB_PATH") or HERE / "data" / "board.db")
TERMINAL_URL = settings.terminal_target()  # an http:// URL or unix:<socket>
IDLE_CLOSE_MINUTES = int(config.get("IDLE_CLOSE_MINUTES", 60))
IDLE_CLOSE_ATTACHED = config.flag("IDLE_CLOSE_ATTACHED")
USAGE_SCAN_SECONDS = int(config.get("USAGE_SCAN_SECONDS", 60))
LIMITS_FILE = Path(config.get("LIMITS_FILE") or Path.home() / ".cache" / "claude-limits" / "limits.json").expanduser()
BOARD_USER = settings.board_user()
BOARD_PASS = config.get("BOARD_PASS")
PHONE_TOKEN = config.get("PHONE_TOKEN")
KONSOLE = (HERE / "laptop").is_dir()  # the laptop's cs:// handler (optional, out of the public copy)
NTFY_SESSIONS_URL = config.get("NTFY_SESSIONS_URL")  # a topic of its own, kept apart from other ntfy alerts
NOTIFY_PUSH = config.get("NOTIFY_PUSH", "1").strip().lower() not in ("0", "false", "no", "off")
ACTIVE_CLIENT_MINUTES = int(config.get("ACTIVE_CLIENT_MINUTES", 10))
PASTE_DIR = Path(config.get("PASTE_DIR") or Path.home() / "uploads" / "claude").expanduser()
_ntfy_warned = False

conn = db.connect(DB_PATH)
db.migrate(conn, HERE / "migrations")
app = web.App("claude-sessions", db=conn, data_dir=HERE / "data", templates_dir=HERE / "templates")
app.allowed_hosts = settings.allowed_hosts()
app.check("claude-dir", critical=True)(lambda: "ok" if (board.CLAUDE_DIR / "projects").is_dir() else "no ~/.claude/projects")


@app.check("registry", critical=True)
def _registry_check():
    state, problems = board.check_registry()
    return "changed: " + "; ".join(problems) if state == "changed" else "ok"


@app.check("registry_status", critical=False)
def _registry_status_check():
    state, problems = board.check_registry()
    return "warn: " + "; ".join(problems) if state == "warn" else "ok"


app.check("tmux", critical=False)(lambda: "ok" if board.tmux("list-sessions").returncode in (0, 1) else "tmux not answering")


# ---- auth: HTTP Basic, one fixed user ----


def basic_subject(req: web.Request) -> str | None:
    header = req.header("Authorization") or ""
    if not header.startswith("Basic ") or not BOARD_PASS:
        return None
    try:
        user, _, password = base64.b64decode(header[6:]).decode("utf-8").partition(":")
    except (ValueError, UnicodeDecodeError):
        return None
    if auth.constant_time_equal(user, BOARD_USER) and auth.constant_time_equal(password, BOARD_PASS):
        return user
    return None


def protected(fn):
    @functools.wraps(fn)
    def wrapper(req: web.Request, **params):
        subject = basic_subject(req)
        if not subject:
            return web.text("sign in", 401, [("WWW-Authenticate", 'Basic realm="Claude sessions"')])
        req.subject = subject
        return fn(req, **params)

    return wrapper


def strict_same_origin(req: web.Request) -> bool:
    """Browsers attach stored Basic credentials to cross-site form posts too, so the Origin check must not have the
    Authorization exemption that web.App.same_origin gives API calls."""
    source = req.header("Origin") or req.header("Referer") or ""
    return bool(source) and urlsplit(source).netloc.lower() == (req.header("Host") or "").lower()


def action(fn):
    """POST handler: auth, strict origin, then redirect back to the board with a one-line notice."""

    @protected
    @functools.wraps(fn)
    def wrapper(req: web.Request, **params):
        if not strict_same_origin(req):
            return web.text("cross-site request rejected", 403)
        try:
            notice = fn(req, **params)
        except (ValueError, LookupError, RuntimeError) as e:
            notice = f"Could not do that: {e}"
        back = req.form.get("back") or "/"
        if not back.startswith("/") or back.startswith("//"):
            back = "/"
        sep = "&" if "?" in back else "?"
        return web.redirect(f"{back}{sep}{urlencode({'notice': notice})}")

    return wrapper


def phone_api(fn):
    """JSON endpoint for the Android launcher. Takes the start-only bearer token (PHONE_TOKEN; unset = nobody) or
    the board's Basic pair. Only the routes wrapped with this accept the token. POSTs also need a strict Origin."""

    @functools.wraps(fn)
    def wrapper(req: web.Request, **params):
        header = req.header("Authorization") or ""
        token_ok = bool(PHONE_TOKEN) and header.startswith("Bearer ") and auth.constant_time_equal(header[7:].strip(), PHONE_TOKEN)
        if not (token_ok or basic_subject(req)):
            return web.as_json({"error": "unauthorised"}, 401)
        if req.method == "POST" and not strict_same_origin(req):
            return web.as_json({"error": "cross-site request rejected"}, 403)
        try:
            return fn(req, **params)
        except (ValueError, LookupError, RuntimeError) as e:
            return web.as_json({"error": str(e)}, 400)

    return wrapper


# ---- view helpers ----


def when(value) -> str:
    """'2 min ago', 'yesterday 14:05', '14 Oct'; accepts ISO strings or epoch milliseconds."""
    if not value:
        return ""
    if isinstance(value, (int, float)):
        dt = datetime.datetime.fromtimestamp(value / 1000 if value > 1e11 else value, datetime.UTC)
    else:
        dt = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    now = datetime.datetime.now(datetime.UTC)
    delta = now - dt
    local = dt.astimezone()
    if delta < datetime.timedelta(minutes=1):
        return "just now"
    if delta < datetime.timedelta(hours=1):
        return f"{int(delta.total_seconds() // 60)} min ago"
    if delta < datetime.timedelta(hours=12):
        return f"{int(delta.total_seconds() // 3600)} h ago"
    if local.date() == now.astimezone().date():
        return local.strftime("today %H:%M")
    if local.date() == (now.astimezone() - datetime.timedelta(days=1)).date():
        return local.strftime("yesterday %H:%M")
    return local.strftime("%-d %b %H:%M")


def terminal_link(name: str | None) -> str | None:
    """ttyd attached to the window; the tab title is the tmux session name (set-titles in ~/.tmux.conf)."""
    return f"{settings.terminal_link_base()}/?arg={quote(name)}" if name else None


def compact(n) -> str:
    """1,284 -> 1.3K, 23,366,479 -> 23.4M; tokens and counts."""
    if n is None:
        return ""
    n = float(n)
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= size:
            v = n / size
            return f"{v:.0f}{unit}" if v >= 100 else f"{v:.1f}{unit}"
    return f"{int(n):,}"


def minutes(ms) -> str:
    if not ms:
        return ""
    m = ms / 60000
    if m >= 90:
        return f"{m / 60:.1f} h"
    return f"{m:.0f} min"


def pct(x) -> str:
    return f"{x * 100:.0f}%" if isinstance(x, (int, float)) else ""


app.jinja.filters["when"] = when


def safe_when(value) -> str:
    """`when`, but a malformed timestamp shows as-is instead of failing the page."""
    try:
        return when(value)
    except (ValueError, TypeError, OverflowError, OSError):
        return str(value or "")


app.jinja.filters["safe_when"] = safe_when


def day(epoch_s) -> str:
    """'9 Dec' for an epoch second this year, '9 Dec 2025' otherwise; '' when missing."""
    if not epoch_s:
        return ""
    dt = datetime.datetime.fromtimestamp(epoch_s).astimezone()
    return dt.strftime("%-d %b" if dt.year == datetime.datetime.now().year else "%-d %b %Y")


app.jinja.filters["day"] = day
app.jinja.filters["compact"] = compact
app.jinja.filters["minutes"] = minutes
app.jinja.filters["pct"] = pct
app.jinja.filters["short_model"] = usage._short_model
app.jinja.filters["money"] = lambda v: f"${v:,.2f}" if isinstance(v, (int, float)) else ""


# ---- routes ----


def with_usage(data: dict) -> dict:
    states = usage.load(conn)
    for group in ("live", "ended", "hidden"):
        for r in data[group]:
            r["usage"] = usage.summarise(r, states.get(r["id"]))
    return data


def workspace_data() -> dict:
    data = board.board(conn, IDLE_CLOSE_MINUTES)
    bots = BOT_RUNS.rows({r["id"] for r in data["live"] if not r.get("tmux")}) if BOT_RUNS else []
    out = workspace.build(data, board.CODE_ROOT, OTHERS.cached() if OTHERS else {},
                          cutoff_ms=int(time.time() * 1000) - workspace.OLD_AFTER_MS, bots=bots)
    return {**out, "limits": limits.read(LIMITS_FILE)}


@app.get("/")
@protected
def workspace_page(req: web.Request):
    if "view" in req.query:  # bookmarks from when the board was the front page
        return web.redirect("/board?" + urlencode({"view": req.query["view"]}))
    return app.render("workspace.html", hostname=board.hostname(), notice=req.query.get("notice"), others=bool(OTHERS),
                      konsole=KONSOLE, bots=bool(BOT_RUNS))


@app.get("/api/workspace")
@protected
def api_workspace(req: web.Request):
    return web.as_json(workspace_data())


@app.get("/api/workspace/<session_id>")
@protected
def api_workspace_session(req: web.Request, session_id: str):
    data = board.board(conn, IDLE_CLOSE_MINUTES)
    row = next((r for group in ("live", "ended", "hidden") for r in data[group] if r["id"] == session_id), None)
    if row is None:
        return web.as_json({"error": "unknown session"}, 404)
    row["usage"] = usage.summarise(row, usage.load(conn).get(session_id))
    row["state"] = workspace.state_of(row)
    return web.as_json(row)


STATIC = {"workspace.js": "text/javascript; charset=utf-8", "input-line.js": "text/javascript; charset=utf-8",
          "workspace.css": "text/css; charset=utf-8", "panel.js": "text/javascript; charset=utf-8", "panel.css": "text/css; charset=utf-8",
          "term-links.js": "text/javascript; charset=utf-8"}
if (HERE / "static" / "bot-log.js").is_file():  # optional, with bot_runs.py
    STATIC["bot-log.js"] = "text/javascript; charset=utf-8"


@app.get("/static/<name>")
@protected
def static_file(req: web.Request, name: str):
    if name not in STATIC:
        return web.text("not found", 404)
    return web.Response(200, (HERE / "static" / name).read_bytes(), [("Content-Type", STATIC[name]), ("Cache-Control", "no-cache")])


def terminal_login() -> str:
    return "Basic " + base64.b64encode(f"{BOARD_USER}:{BOARD_PASS}".encode()).decode()


@app.get("/term/")
@protected
def term_page(req: web.Request):
    """ttyd's page. It opens /term/ws with the same ?arg=<window> itself."""
    return terminal_proxy.fetch(TERMINAL_URL, "/?" + urlencode({"arg": req.query.get("arg", "")}), terminal_login())


@app.get("/term/token")
@protected
def term_token(req: web.Request):
    return terminal_proxy.fetch(TERMINAL_URL, "/token", terminal_login())


@app.upgrade("/term/ws")
def term_ws(handler, req: web.Request):
    """The terminal's websocket: a writable shell, so it needs what a POST needs. The window must exist already:
    open_window.py resumes a closed session, and a page reconnecting by itself must never start Claude."""
    if not basic_subject(req):
        return web.text("sign in", 401, [("WWW-Authenticate", 'Basic realm="Claude sessions"')])
    if not strict_same_origin(req):
        return web.text("cross-site request rejected", 403)
    window = req.query.get("arg", "")
    if window not in board.tmux_sessions():
        return web.text("that window is closed", 409)
    return terminal_proxy.tunnel(handler, TERMINAL_URL, window, terminal_login())


@app.post("/api/workspace/<session_id>/prompt")
@protected
def api_workspace_prompt(req: web.Request, session_id: str):
    if not strict_same_origin(req):
        return web.as_json({"error": "cross-site request rejected"}, 403)
    try:
        text = req.json.get("text")
        if not isinstance(text, str):
            raise ValueError
    except (ValueError, AttributeError):
        return web.as_json({"error": "body must be a JSON object with a text"}, 400)
    try:
        board.send_prompt(conn, session_id, text)
    except ValueError as e:
        return web.as_json({"error": str(e)}, 400)
    return web.as_json({"ok": True})


@app.get("/board")
@protected
def index(req: web.Request):
    data = with_usage(board.board(conn, IDLE_CLOSE_MINUTES))
    return app.render(
        "index.html",
        data=data,
        notice=req.query.get("notice"),
        view=req.query.get("view", "all"),
        terminal_link=terminal_link,
        code_dirs=board.code_dirs(),
        idle_close_minutes=IDLE_CLOSE_MINUTES,
        home=str(Path.home()),
        code_root=str(board.CODE_ROOT),
        ssh_target=f"{getpass.getuser()}@{settings.public_host()}",
        konsole=KONSOLE,
        hostname=board.hostname(),
        limits=limits.read(LIMITS_FILE),
    )


@app.post("/api/hook")
@protected
def api_hook(req: web.Request):
    """Claude Code hook events (Notification, UserPromptSubmit). Basic auth only: the phone token does not apply."""
    if not strict_same_origin(req):
        return web.as_json({"error": "cross-site request rejected"}, 403)
    try:
        body = req.json
    except ValueError:
        return web.as_json({"error": "body must be JSON"}, 400)
    if not isinstance(body, dict):
        return web.as_json({"error": "body must be a JSON object"}, 400)
    sid, event = body.get("session_id"), body.get("event")
    if not isinstance(sid, str) or not sid or not isinstance(event, str) or not event:
        return web.as_json({"error": "session_id and event are required"}, 400)
    kind, message = body.get("kind"), body.get("message") or ""
    if (kind is not None and not isinstance(kind, str)) or not isinstance(message, str):
        return web.as_json({"error": "kind and message must be strings"}, 400)
    reg = board.live_sessions().get(sid)
    if reg is None:
        return web.as_json({"ok": True, "ignored": "unknown session"})
    row = waiting.record(conn, sid, event, kind, message, int(time.time() * 1000), reg=reg)
    if row and row.get("kind") in waiting.KINDS and not row.get("pushed"):
        threading.Thread(target=maybe_push, args=(row, reg), daemon=True).start()
    return web.as_json({"ok": True})


def maybe_push(row: dict, reg: dict) -> None:
    """Phone push through ntfy when a session waits and nobody has a recently active terminal on it."""
    global _ntfy_warned
    try:
        if not NOTIFY_PUSH:
            return
        if not NTFY_SESSIONS_URL:
            if not _ntfy_warned:
                _ntfy_warned = True
                print(json.dumps({"event": "ntfy-off", "detail": "NTFY_SESSIONS_URL is not set: no phone pushes"}), flush=True)
            return
        fresh = board.live_sessions().get(row["session_id"])
        if fresh is not None and fresh.get("status") == "busy":  # answered while the thread started
            return
        window = board.window_of(reg, board.tmux_sessions())
        active = board.active_clients(window, minutes=ACTIVE_CLIENT_MINUTES) if window else 0
        if not waiting.should_push(row, active, True):
            return
        sid = row["session_id"]
        title = window or Path(reg.get("cwd") or "").name or "Claude"
        body = row.get("message") or reg.get("name") or reg.get("title") or "waiting for you"
        click = board.claude_url(reg) or f"{settings.public_url()}/?s={sid}"
        if waiting.push(NTFY_SESSIONS_URL, title, body, click):
            waiting.mark_pushed(conn, sid, row["at"])
    except Exception as e:  # a push must never break the hook
        print(json.dumps({"event": "ntfy-error", "detail": repr(e)}), flush=True)


@app.get("/api/waiting")
@protected
def api_waiting(req: web.Request):
    events = waiting.rows(conn)
    out = {}
    for sid, reg in board.live_sessions().items():
        out[sid] = waiting.state(events.get(sid), reg) or reg.get("status") or "idle"
    return web.as_json(out)


@app.get("/api/sessions")
@protected
def api_sessions(req: web.Request):
    return web.as_json(with_usage(board.board(conn, IDLE_CLOSE_MINUTES)))


def usage_report(days: int | None) -> dict:
    data = with_usage(board.board(conn, IDLE_CLOSE_MINUTES))
    sessions = data["live"] + data["ended"] + data["hidden"]
    return usage.aggregate(sessions, days)


@app.get("/usage")
@protected
def usage_page(req: web.Request):
    rng = req.query.get("range", "30")
    days = None if rng == "all" else int(rng) if rng in ("7", "30", "90") else 30
    report = usage_report(days)
    return app.render(
        "usage.html",
        report=report,
        rng="all" if days is None else str(days),
        last_scan=usage.last_scan,
        terminal_link=terminal_link,
        hostname=board.hostname(),
        limits=limits.read(LIMITS_FILE),
    )


STATUS_TTL = 60  # seconds the ~/code git facts are kept
STATUS_IGNORE = HERE / "status-ignore.txt"
status_clock = time.time
_status_cache: dict = {}
_status_lock = threading.Lock()


def status_data() -> dict:
    """Every ~/code project grouped by its README status line, with its newest session. The folder and git reading is
    cached for STATUS_TTL; the session join is redone on every call."""
    with _status_lock:
        now = status_clock()
        if not _status_cache or now - _status_cache["read_at"] >= STATUS_TTL:
            rows = project_status.collect(board.CODE_ROOT, project_status.read_ignore(STATUS_IGNORE))
            _status_cache.update(read_at=int(now), rows=rows)
        read_at, rows = _status_cache["read_at"], _status_cache["rows"]
    newest = {}
    for p in workspace_data()["projects"]:
        if p["sessions"]:
            s = max(p["sessions"], key=lambda s: s["last_active"])
            newest[p["key"]] = {"id": s["id"], "title": s["title"], "last_active": s["last_active"]}
    joined = [{**r, "last_session": newest.get(r["name"])} for r in rows]
    return {"read_at": read_at, "groups": project_status.group(joined)}


@app.get("/api/status")
@protected
def api_status(req: web.Request):
    return web.as_json(status_data(), headers=[("Cache-Control", "no-store")])


@app.get("/status")
@protected
def status_page(req: web.Request):
    return app.render("status.html", data=status_data(), hostname=board.hostname())


@app.get("/s/<session_id>/diff")
@protected
def diff_page(req: web.Request, session_id: str):
    info = board.session_info(conn, session_id)
    if not info:
        return web.text("not found", 404)
    embed = req.query.get("embed") == "1"
    result = diffview.changes(info["cwd"], info["started"], info["last_active"], info["live"])
    return app.render(
        "diff.html",
        s=info,
        c=result,
        overlap=board.overlapping(conn, session_id),
        folder=board.short_path(info["cwd"]) if info["cwd"] else None,
        hostname=board.hostname(),
        embed=embed,
        theme=theme_of(req) if embed else "light",
    )


# Everything a session made is served in a sandbox: this address can type into a shell. https: cannot reach the board,
# which is http:. Chrome shows no PDF in a frame with a sandbox attribute, so for those only this header applies.
FILE_CSP = {
    "image": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'",
    # Nothing remote: a fetched image, font or style sheet would tell its host when and from where the file was opened.
    "html": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; frame-ancestors 'self'",
    "markdown": "sandbox allow-popups allow-popups-to-escape-sandbox; default-src 'none'; style-src 'unsafe-inline'; "
                "img-src data:; frame-ancestors 'self'",
    "pdf": "sandbox; frame-ancestors 'self'",
}
IMAGE_TYPES = {".svg": "image/svg+xml", ".jpg": "image/jpeg"}  # the rest are image/<suffix>
FILE_ERRORS = {"too big": (413, "That file is too big to show (20 MB at most)."), "not a PDF": (415, "That file is not really a PDF.")}


def theme_of(req: web.Request) -> str:
    return "light" if req.query.get("theme") == "light" else "dark"


@app.get("/api/workspace/<session_id>/shown")
@protected
def api_workspace_shown(req: web.Request, session_id: str):
    if not board.SESSION_ID.match(session_id):
        return web.as_json({"error": "unknown session"}, 404)
    return web.as_json(shown.listing(session_id), headers=[("Cache-Control", "no-store")])


@app.get("/api/workspace/<session_id>/preview")
@protected
def api_workspace_preview(req: web.Request, session_id: str):
    """Can this page be shown in the panel? Asks only for the session's own links, so it fetches nothing else."""
    data, url = board.board(conn, IDLE_CLOSE_MINUTES), req.query.get("url", "")
    links = next((r.get("previews") or [] for group in ("live", "ended", "hidden") for r in data[group] if r["id"] == session_id), [])
    if not any(link["url"] == url and not link["loopback"] for link in links):
        return web.as_json({"error": "not one of this session's pages"}, 404)
    return web.as_json({"refused": preview.framing(url, "http://" + (req.header("Host") or ""))}, headers=[("Cache-Control", "no-store")])


@app.get("/s/<session_id>/file")
@protected
def session_file(req: web.Request, session_id: str):
    """One file the session handled. `v` (its mtime) makes the address new when the file changes, so it can be cached."""
    path = req.query.get("p", "")
    no_store = [("Cache-Control", "no-store")]
    try:
        kind, data = shown.read(session_id, path)
    except LookupError:
        return web.text("not found", 404, no_store)
    except FileNotFoundError:
        return web.text("That file is no longer on disk.", 410, no_store)
    except ValueError as e:
        status, message = FILE_ERRORS[str(e)]
        return web.text(message, status, no_store)
    headers = [("Content-Security-Policy", FILE_CSP[kind]), ("Referrer-Policy", "no-referrer"),
               ("Cache-Control", "private, max-age=86400" if "v" in req.query else "no-store")]
    if kind == "markdown":
        page = app.render("markdown.html", name=os.path.basename(path), theme=theme_of(req),
                          body=shown.markdown(data.decode("utf-8", "replace")))
        page.headers += headers
        return page
    suffix = os.path.splitext(shown.allowed(path) or path)[1].lower()
    ctype = {"html": "text/html; charset=utf-8", "pdf": "application/pdf"}.get(kind) or IMAGE_TYPES.get(suffix, "image/" + suffix[1:])
    return web.Response(200, data, [("Content-Type", ctype), *headers])


@app.get("/paste")
@protected
def paste_page(req: web.Request):
    return app.render(
        "paste.html",
        recent=[{"name": p.name, "path": str(p)} for p in paste.recent(PASTE_DIR)],
        folder=str(PASTE_DIR),
        hostname=board.hostname(),
    )


PASTE_ERRORS = {"empty": 400, "not an image": 415, "too big": 413}


@app.post("/api/paste")
@protected
def api_paste(req: web.Request):
    """Raw image bytes as the body. Content-Length is checked first: svc/web.py cuts a long body off at 10 MB rather
    than refusing it, so without this a big upload would be saved as a truncated image."""
    if not strict_same_origin(req):
        return web.as_json({"error": "cross-site request rejected"}, 403)
    try:
        length = int(req.header("Content-Length") or 0)
    except ValueError:
        return web.as_json({"error": "bad Content-Length"}, 400)
    if length > paste.MAX_BYTES or len(req.body) > paste.MAX_BYTES:
        # The rest of the body is still unread on the socket, so this connection cannot be reused.
        return web.as_json({"error": "too big (10 MB at most)"}, 413, [("Connection", "close")])
    try:
        path = paste.save(PASTE_DIR, req.body)
    except ValueError as e:
        msg = str(e)
        detail = {"not an image": "not an image (PNG, JPEG, GIF or WebP only)"}.get(msg, msg)
        return web.as_json({"error": detail}, PASTE_ERRORS.get(msg, 400))
    return web.as_json({"path": str(path), "name": path.name})


@app.get("/paste/img/<name>")
@protected
def paste_img(req: web.Request, name: str):
    if not paste.NAME_RE.match(name):
        return web.text("not found", 404)
    path = PASTE_DIR / name
    try:
        data = path.read_bytes()
    except (FileNotFoundError, IsADirectoryError):
        return web.text("not found", 404)
    ctype = paste.CONTENT_TYPES[name.rsplit(".", 1)[1]]
    return web.Response(200, data, [("Content-Type", ctype), ("Cache-Control", "private, max-age=86400"),
                                    ("X-Content-Type-Options", "nosniff")])


@app.get("/api/usage")
@protected
def api_usage(req: web.Request):
    rng = req.query.get("range", "all")
    days = None if rng == "all" else int(rng) if rng.isdigit() else None
    return web.as_json({**usage_report(days), "limits": limits.read(LIMITS_FILE)})


@app.post("/resume")
@action
def resume(req: web.Request):
    name = board.resume(conn, req.form.get("id", ""), req.form.get("window") or None)
    return f"Resumed in tmux window '{name}'. Open it from its row."


@app.post("/new")
@action
def new(req: web.Request):
    if req.form.get("mode") == "project":
        name = board.start_project(req.form.get("project", ""), req.form.get("about", ""))
        return (f"Started '{name}' in ~/code with no folder yet. Open it from its row once it appears; Claude will "
                f"create ~/code/{name} when there is something to keep.")
    name = board.start_new(req.form.get("dir", ""), req.form.get("window") or None)
    return f"Started a new Claude session in tmux window '{name}'. Open it from its row once it appears."


@app.get("/api/projects")
@phone_api
def api_projects(req: web.Request):
    return web.as_json({"projects": board.recent_projects(conn)})


@app.get("/api/running")
@phone_api
def api_running(req: web.Request):
    return web.as_json({"sessions": board.running_sessions(conn)})


@app.post("/api/start")
@phone_api
def api_start(req: web.Request):
    try:
        body = req.json
    except ValueError:
        raise ValueError("body is not JSON")
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    provider = str(body.get("provider") or "claude")
    if body.get("project"):
        real = os.path.realpath(str(body["project"]))
        if real not in [os.path.realpath(d) for d in board.code_dirs()]:
            raise ValueError("not a project under ~/code")
        if provider != "claude":
            if not OTHERS:
                raise ValueError("unknown provider")
            window = OTHERS.start(conn, provider, real, str(body.get("message") or ""))
        else:
            window = board.start_new(real, str(body.get("called") or "") or None, str(body.get("message") or ""))
    elif provider != "claude":
        raise ValueError("a new project starts with Claude")
    elif body.get("new_name"):
        window = board.start_project(str(body["new_name"]), str(body.get("about") or ""))
    else:
        raise ValueError("give a project or a new_name")
    return web.as_json({"window": window})


@app.get("/api/start/<window>")
@phone_api
def api_start_status(req: web.Request, window: str):
    status = board.start_status(window)
    if status.get("state") == "stuck":
        status["terminal_url"] = terminal_link(window)
    return web.as_json(status)


@app.post("/api/start/<window>/trust")
@phone_api
def api_start_trust(req: web.Request, window: str):
    """Answer "Yes" to Claude's folder-trust question; only for a window started in a ~/code project."""
    board.trust(window)
    return web.as_json({"window": window, "trusted": True})


@app.post("/end")
@action
def end(req: web.Request):
    return "Ended: " + board.end(req.form.get("id", ""))


@app.post("/close-window")
@action
def close_window(req: web.Request):
    return "Window " + board.close_window(req.form.get("name", ""))


@app.post("/keep")
@action
def keep(req: web.Request):
    board.set_kept(conn, req.form.get("id", ""), True)
    return "Kept: the idle closer will leave this session running."


@app.post("/unkeep")
@action
def unkeep(req: web.Request):
    board.set_kept(conn, req.form.get("id", ""), False)
    return f"No longer kept: it closes after {IDLE_CLOSE_MINUTES} min idle and detached."


@app.post("/hide")
@action
def hide(req: web.Request):
    board.set_hidden(conn, req.form.get("id", ""), True)
    return "Hidden. It is still on disk; find it under 'hidden'."


@app.post("/unhide")
@action
def unhide(req: web.Request):
    board.set_hidden(conn, req.form.get("id", ""), False)
    return "Back on the board."


def usage_scanner():
    """Keep the usage table current: a full pass at start-up, then every USAGE_SCAN_SECONDS only the files that grew."""
    while True:
        try:
            usage.refresh(conn, board.scan_transcripts(conn))
        except Exception as e:  # noqa: BLE001 - the loop must survive a bad file
            print(json.dumps({"event": "usage-scan-error", "detail": repr(e)}), flush=True)
        time.sleep(USAGE_SCAN_SECONDS)


# Optional parts: present only when their files are (optional-files.txt).
OTHERS = board.others()  # Gemini and Local sessions
if OTHERS:
    OTHERS.register(app, conn, protected=protected, phone_api=phone_api, strict_same_origin=strict_same_origin, web=web)
try:
    import phone as PHONE  # the Android app's download and setup page
except ModuleNotFoundError as e:
    if e.name != "phone":
        raise
    PHONE = None
try:
    import bot_runs as BOT_RUNS  # the bot's runs as read-only logs
except ModuleNotFoundError as e:
    if e.name != "bot_runs":
        raise
    BOT_RUNS = None


@app.get("/api/bot/<task>")
@protected
def api_bot(req: web.Request, task: str):
    """What a bot task's sessions wrote since the last answer's file and at."""
    try:
        at = int(req.query.get("at") or 0)
    except ValueError:
        at = -1
    part = BOT_RUNS.read(task, req.query.get("file") or None, at) if BOT_RUNS else None
    state = BOT_RUNS.task_state(task, {sid for sid, reg in board.live_sessions().items() if not reg["tmux_session"]}) if part else None
    if not part or not state:
        return web.as_json({"error": "no such bot run"}, 404)
    return web.as_json({**part, "task": {k: state[k] for k in ("state", "word", "last_result")}})


if PHONE:
    PHONE.register(app, protected=protected, phone_api=phone_api, web=web, data_dir=HERE / "data",
                   phone_token=PHONE_TOKEN, hostname=board.hostname)
app.jinja.globals["phone"] = bool(PHONE)  # the Phone link in every page's nav


def idle_closer():
    """Every minute: close windows whose Claude has been waiting, detached, longer than IDLE_CLOSE_MINUTES."""
    while True:
        time.sleep(60)
        try:
            board.reap(conn, IDLE_CLOSE_MINUTES, include_attached=IDLE_CLOSE_ATTACHED)
        except Exception as e:  # noqa: BLE001 - the loop must survive a bad minute
            print(json.dumps({"event": "idle-closer-error", "detail": repr(e)}), flush=True)


if __name__ == "__main__":
    if problems := settings.startup_problems():
        for problem in problems:
            print(problem, file=sys.stderr, flush=True)
        sys.exit(2)
    threading.Thread(target=usage_scanner, daemon=True, name="usage-scanner").start()
    if OTHERS:
        threading.Thread(target=OTHERS.refresher, args=(conn,), daemon=True, name="opencode-refresher").start()
    if IDLE_CLOSE_MINUTES > 0:
        threading.Thread(target=idle_closer, daemon=True, name="idle-closer").start()
        print(json.dumps({"event": "idle-closer", "after_minutes": IDLE_CLOSE_MINUTES, "attached_too": IDLE_CLOSE_ATTACHED}), flush=True)
    web.serve(app, port=config.port(8101))
