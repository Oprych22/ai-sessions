"""Passes the ttyd web terminal through the board, so the workspace page can frame it: browsers refuse Basic-auth
prompts inside a cross-origin frame, and only a same-origin frame lets the page type into the terminal.

The callers in app.py check the login, and for the websocket the Origin and the window too; nothing here does. ttyd gets
the login the caller passes, never the browser's own header.

Where ttyd is: an http:// URL (ttyd on a network port with its own login), or unix:<path> (ttyd on a Unix socket in a
folder only this user can open, with no login of its own: nothing but the board can reach it, so it is sent none)."""

import http.client
import socket
import threading
from urllib.parse import quote, urlsplit

from svc import web

WS_HEADERS = ("Sec-WebSocket-Key", "Sec-WebSocket-Version", "Sec-WebSocket-Protocol", "Sec-WebSocket-Extensions")
PASS_BACK = ("Content-Type", "Content-Encoding")
CONNECT_SECONDS = 5


def _unix_path(base_url: str) -> str | None:
    return base_url[5:] if base_url.startswith("unix:") else None


def _address(base_url: str) -> tuple[str, int]:
    parts = urlsplit(base_url)
    return parts.hostname or "127.0.0.1", parts.port or 80


def _connect(base_url: str) -> socket.socket:
    path = _unix_path(base_url)
    if path is None:
        s = socket.create_connection(_address(base_url), CONNECT_SECONDS)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return s
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(CONNECT_SECONDS)
    try:
        s.connect(path)
    except OSError:
        s.close()
        raise
    return s


def _upstream_headers(base_url: str, auth_header: str) -> list[tuple[str, str]]:
    """ttyd on a socket has no login: the board's password stays here."""
    return [] if _unix_path(base_url) is not None else [("Authorization", auth_header)]


def _host(base_url: str) -> str:
    return "localhost" if _unix_path(base_url) is not None else urlsplit(base_url).netloc


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = _connect("unix:" + self._path)


def not_answering() -> web.Response:
    return web.text("terminal not answering", 502)


def fetch(base_url: str, path: str, auth_header: str) -> web.Response:
    """ttyd's page or token, body untouched (the page is gzipped)."""
    unix = _unix_path(base_url)
    conn = (_UnixHTTPConnection(unix, CONNECT_SECONDS) if unix is not None
            else http.client.HTTPConnection(*_address(base_url), timeout=CONNECT_SECONDS))
    try:
        conn.request("GET", path, headers={**dict(_upstream_headers(base_url, auth_header)), "Accept-Encoding": "gzip"})
        res = conn.getresponse()
        headers = [(h, res.getheader(h)) for h in PASS_BACK if res.getheader(h)]
        return web.Response(res.status, res.read(), [*headers, ("Cache-Control", "no-store"), ("X-Frame-Options", "SAMEORIGIN")])
    except (OSError, http.client.HTTPException):
        return not_answering()
    finally:
        conn.close()


def _copy(read, send, end) -> None:
    try:
        while data := read(65536):
            send(data)
    except (OSError, ValueError):  # ValueError: the file object was closed under us
        pass
    finally:
        end()


def tunnel(handler, base_url: str, window: str, auth_header: str) -> web.Response | None:
    """Join the browser's socket to ttyd's and copy bytes until either end closes. None once it has run."""
    try:
        up = _connect(base_url)
    except OSError:
        return not_answering()
    down = handler.connection

    def end():
        for s in (up, down):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    with up:
        for s in (up, down):
            s.settimeout(None)
        down.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        host = _host(base_url)
        head = [f"GET /ws?arg={quote(window)} HTTP/1.1", f"Host: {host}", f"Origin: http://{host}",
                "Upgrade: websocket", "Connection: Upgrade"]
        head += [f"{h}: {v}" for h, v in _upstream_headers(base_url, auth_header)]
        head += [f"{h}: {handler.headers[h]}" for h in WS_HEADERS if handler.headers.get(h)]
        try:
            up.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
        except OSError:
            return not_answering()
        back = threading.Thread(target=_copy, args=(up.recv, down.sendall, end), daemon=True)
        back.start()
        _copy(handler.rfile.read1, up.sendall, end)  # rfile, not the socket: it may hold bytes already read
        back.join()
    return None
