"""The stdlib dashboard, done once with the parts that were missing: /health that touches the database, an Origin
check on every state-changing request, a per-IP rate limit, optional auth, and one structured log line per request.

Health is ok / degraded / unhealthy, HTTP 503 only when unhealthy.
"""

import functools
import json
import re
import shutil
import sqlite3
import threading
import time
import traceback
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import jinja2

from . import auth, config, db

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


# ---- request / response ----


@dataclass
class Request:
    method: str
    path: str
    query: dict
    headers: object
    body: bytes
    ip: str
    params: dict = field(default_factory=dict)
    subject: str | None = None  # set by require_auth

    def header(self, name: str, default=None):
        return self.headers.get(name, default)

    @functools.cached_property
    def form(self) -> dict:
        return {k: v[0] for k, v in parse_qs(self.body.decode("utf-8", "replace"), keep_blank_values=True).items()}

    @functools.cached_property
    def json(self):
        return json.loads(self.body or b"{}")

    def cookie(self, name: str) -> str | None:
        return auth.read_cookie(self.headers, name)


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    headers: list = field(default_factory=list)


def text(body: str, status: int = 200, headers=None) -> Response:
    return Response(status, body.encode(), [("Content-Type", "text/plain; charset=utf-8"), *(headers or [])])


def html(body: str, status: int = 200, headers=None) -> Response:
    return Response(status, body.encode(), [("Content-Type", "text/html; charset=utf-8"), *(headers or [])])


def as_json(obj, status: int = 200, headers=None) -> Response:
    return Response(status, json.dumps(obj).encode(), [("Content-Type", "application/json"), *(headers or [])])


def redirect(location: str, status: int = 303, headers=None) -> Response:
    return Response(status, b"", [("Location", location), *(headers or [])])


# ---- rate limit: token bucket per key ----


class RateLimiter:
    def __init__(self, rate: float = 5.0, burst: int = 50):
        self.rate, self.burst = rate, burst
        self._buckets: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.burst), now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if len(self._buckets) > 10_000:  # forget idle clients rather than grow forever
                self._buckets = {k: v for k, v in self._buckets.items() if now - v[1] < 60}
            if tokens < 1:
                self._buckets[key] = [tokens, now]
                return False
            self._buckets[key] = [tokens - 1, now]
            return True


# ---- auth decorators ----


def require_auth(check):
    """check(req) -> subject or None. On failure: 401 JSON. Combine checks with any_of()."""

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(req: Request, **params):
            subject = check(req)
            if not subject:
                return as_json({"error": "unauthorised"}, 401, [("WWW-Authenticate", "Bearer")])
            req.subject = subject
            return fn(req, **params)

        return wrapper

    return decorator


def bearer(env_name: str = "API_TOKEN"):
    """Authorization: Bearer <token> compared in constant time with the env var. Unset env var = nobody gets in."""

    def check(req: Request):
        header = req.header("Authorization") or ""
        given = header[7:] if header.startswith("Bearer ") else None
        return "api" if auth.constant_time_equal(given, config.get(env_name)) else None

    return check


def cookie_session(conn_or_factory, name: str = "session"):
    """Session cookie issued by auth.start_session(); returns the subject."""

    def check(req: Request):
        conn = conn_or_factory() if callable(conn_or_factory) else conn_or_factory
        return auth.session_subject(conn, req.cookie(name))

    return check


def any_of(*checks):
    return lambda req: next((s for s in (c(req) for c in checks) if s), None)


# ---- app ----


class App:
    def __init__(self, name: str, *, db: sqlite3.Connection | None = None, data_dir=None, templates_dir=None):
        self.name = name
        self.db = db
        self.data_dir = data_dir or config.app_dir()
        self.routes: list[tuple[str, re.Pattern, object]] = []
        self.upgrades: dict[str, object] = {}
        self.checks: dict[str, tuple[object, bool]] = {}
        self.limiter = RateLimiter(float(config.get("RATE_LIMIT_PER_SEC", 5)), int(config.get("RATE_LIMIT_BURST", 50)))
        self.allowed_origins = {
            h.strip().lower() for h in (config.get("ALLOWED_ORIGINS") or "").split(",") if h.strip()
        }
        self.trust_proxy = config.flag("TRUST_PROXY")
        self.allowed_hosts: set[str] | None = None  # set it to refuse any other Host header (DNS rebinding)
        self.jinja = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(templates_dir or config.app_dir() / "templates")), autoescape=True
        )
        if db is not None:
            self.check("database", critical=True)(lambda: db.execute("SELECT 1").fetchone() and "ok")
        self.check("disk", critical=False)(self._disk_check)

    # routing: "/notes/<id>" -> named group; handlers are fn(req, **params) -> Response
    def route(self, method: str, pattern: str):
        regex = re.compile("^" + re.sub(r"<(\w+)>", r"(?P<\1>[^/]+)", pattern) + "$")

        def decorator(fn):
            self.routes.append((method.upper(), regex, fn))
            return fn

        return decorator

    def get(self, pattern):
        return self.route("GET", pattern)

    def post(self, pattern):
        return self.route("POST", pattern)

    def upgrade(self, path: str):
        """Register a websocket path: fn(handler, req) -> Response to refuse, or None once it has used the socket up.
        The function does its own login and Origin checks."""

        def decorator(fn):
            self.upgrades[path] = fn
            return fn

        return decorator

    def check(self, name: str, critical: bool = True):
        """Register a health check fn() -> "ok" or a short problem string (exceptions count as "down")."""

        def decorator(fn):
            self.checks[name] = (fn, critical)
            return fn

        return decorator

    def _disk_check(self):
        free_mb = shutil.disk_usage(self.data_dir).free // (1024 * 1024)
        return "ok" if free_mb >= int(config.get("DISK_MIN_MB", 500)) else f"low ({free_mb} MB free)"

    def health(self) -> tuple[int, dict]:
        results, healthy, degraded = {}, True, False
        for name, (fn, critical) in self.checks.items():
            try:
                results[name] = fn() or "ok"
            except Exception as e:  # noqa: BLE001 - a failing check is the point of this endpoint
                results[name] = f"down ({type(e).__name__})"
            if results[name] != "ok":
                healthy, degraded = healthy and not critical, True
        status = "unhealthy" if not healthy else "degraded" if degraded else "ok"
        return (200 if healthy else 503), {"status": status, "checks": results}

    def render(self, template: str, status: int = 200, **ctx) -> Response:
        return html(self.jinja.get_template(template).render(app=self.name, **ctx), status)

    def same_origin(self, req: Request) -> bool:
        """Browser form posts must come from this host (Origin, else Referer). Requests that carry an Authorization
        header are API calls without ambient cookie credentials, so CSRF does not apply to them."""
        if req.header("Authorization"):
            return True
        source = req.header("Origin") or req.header("Referer") or ""
        host = urlsplit(source).netloc.lower()
        return bool(host) and (host == (req.header("Host") or "").lower() or host in self.allowed_origins)

    def host_allowed(self, req: Request) -> bool:
        if self.allowed_hosts is None:
            return True
        host = urlsplit("//" + (req.header("Host") or "")).hostname
        return bool(host) and host.lower() in self.allowed_hosts

    def dispatch(self, req: Request) -> Response:
        if not self.host_allowed(req):
            return text("unknown host", 403)
        if req.path == "/health":
            code, body = self.health()
            return as_json(body, code, [("Cache-Control", "no-store")])
        if not self.limiter.allow(req.ip):
            return text("too many requests", 429, [("Retry-After", "5")])
        if req.method in UNSAFE_METHODS and not self.same_origin(req):
            return text("cross-site request rejected", 403)
        path_matched = False
        for method, regex, fn in self.routes:
            m = regex.match(req.path)
            if not m:
                continue
            path_matched = True
            if method == req.method or (method == "GET" and req.method == "HEAD"):
                req.params = m.groupdict()
                return fn(req, **req.params)
        return text("method not allowed" if path_matched else "not found", 405 if path_matched else 404)

    def dispatch_upgrade(self, handler, req: Request) -> Response | None:
        if not self.host_allowed(req):
            return text("unknown host", 403)
        if not self.limiter.allow(req.ip):
            return text("too many requests", 429, [("Retry-After", "5")])
        return self.upgrades[req.path](handler, req)

    def handler(self) -> type:
        app = self
        return type("Handler", (BaseHandler,), {"app": app})


# ---- handler ----


MAX_BODY = 10 * 1024 * 1024


class Refused(Exception):
    """A request refused before its body is read; the connection is closed after the reply."""

    def __init__(self, resp: "Response"):
        self.resp = resp


class BaseHandler(BaseHTTPRequestHandler):
    app: App
    server_version, sys_version = "py-service", ""
    protocol_version = "HTTP/1.1"
    timeout = 30  # a client silent this long is dropped (upgraded websockets clear it)

    def _request(self) -> Request:
        parts = urlsplit(self.path)
        raw = (self.headers.get("Content-Length") or "0").strip()
        if not raw.isdigit():  # also "-1": read(-1) would read until the client stops sending
            raise Refused(text("bad Content-Length", 400))
        length = int(raw)
        if length > MAX_BODY:
            raise Refused(text("request too large", 413))
        body = self.rfile.read(length) if length else b""
        ip = self.client_address[0]
        if self.app.trust_proxy and self.headers.get("X-Forwarded-For"):
            ip = self.headers["X-Forwarded-For"].split(",")[0].strip()
        return Request(
            self.command, parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}, self.headers, body, ip
        )

    def _handle(self):
        self._t0 = time.monotonic()
        req = None
        try:
            req = self._request()
            if (self.headers.get("Upgrade") or "").lower() == "websocket" and req.path in self.app.upgrades:
                self.close_connection = True  # whatever happens, this socket is not for another request
                resp = self.app.dispatch_upgrade(self, req)
                if resp is None:
                    self.log_message("websocket closed", status=101, ip=req.ip)
                    return
            else:
                resp = self.app.dispatch(req)
        except Refused as r:
            self.close_connection = True  # the unread body must not be taken for the next request
            resp = r.resp
        except Exception:  # noqa: BLE001 - never leak a traceback to the client
            traceback.print_exc()
            resp = text("internal error", 500)
        self.send_response(resp.status)
        for name, value in resp.headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(resp.body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        names = {n.lower() for n, _ in resp.headers}
        if "x-frame-options" not in names:
            self.send_header("X-Frame-Options", "SAMEORIGIN")
        if "content-security-policy" not in names:
            self.send_header("Content-Security-Policy", "frame-ancestors 'self'")  # no other site may frame a page
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(resp.body)
        self.log_message("request", status=resp.status, ip=req.ip if req else self.client_address[0])

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _handle

    def log_request(self, code="-", size="-"):
        pass  # one line per request, written by _handle via log_message

    def log_error(self, fmt, *args):
        self.log_message("error", detail=fmt % args)

    def log_message(self, fmt, *args, **extra):
        """One JSON line to stdout for journald: ts, method, path, status, ms, ip (no query string: tokens stay out)."""
        line = {
            "ts": db.now_iso(),
            "method": getattr(self, "command", None),
            "path": urlsplit(self.path).path,
            "status": extra.get("status"),
            "ms": round((time.monotonic() - getattr(self, "_t0", time.monotonic())) * 1000, 1),
            "ip": extra.get("ip") or self.client_address[0],
            "event": fmt % args if args else fmt,
        }
        if extra.get("detail"):
            line["detail"] = extra["detail"]
        print(json.dumps(line), flush=True)


# ---- serving ----


def make_server(app: App, bind: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    bind = bind or config.bind_addr()
    port = config.port(8000) if port is None else port
    server = ThreadingHTTPServer((bind, port), app.handler())
    server.daemon_threads = True
    return server


def serve(app: App, bind: str | None = None, port: int | None = None) -> None:
    server = make_server(app, bind, port)
    host, bound_port = server.server_address[:2]
    if host not in ("127.0.0.1", "::1", "localhost"):
        print(
            json.dumps(
                {
                    "event": "warning",
                    "detail": f"listening on {host}, beyond loopback: every state-changing"
                    " route must be behind require_auth (see README, exposure rules)",
                }
            ),
            flush=True,
        )
    print(json.dumps({"event": "listening", "url": f"http://{host}:{bound_port}", "app": app.name}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def serve_in_thread(app: App, bind: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """For tests: start on an ephemeral port in a daemon thread; call server.shutdown() when done."""
    server = make_server(app, bind, port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
