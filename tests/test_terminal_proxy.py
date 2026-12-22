"""The terminal pass-through, against a fake ttyd: a thread that checks the login, answers 101 and echoes bytes."""

import base64
import os
import shutil
import tempfile
import socket
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from svc import web  # noqa: E402
import terminal_proxy  # noqa: E402

LOGIN = "Basic " + base64.b64encode(b"u:pw").decode()


class FakeTtyd:
    """On loopback with a login, as the old unit ran ttyd; or on a Unix socket with none (path given), as it runs now."""

    def __init__(self, path=None):
        self.unix = path is not None
        if self.unix:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.bind(path)
            self.sock.listen()
            self.url = f"unix:{path}"
        else:
            self.sock = socket.create_server(("127.0.0.1", 0))
            self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.heads, self.conns, self.closed = [], [], threading.Event()
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()

    def serve(self, c):
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = c.recv(4096)
            if not chunk:
                return
            head += chunk
        self.heads.append(head.decode())
        if not self.unix and f"Authorization: {LOGIN}" not in head.decode():
            c.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return c.close()
        if b"upgrade: websocket" not in head.lower():
            body = b"\x1f\x8bzipped"
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Encoding: gzip\r\nConnection: close\r\n"
                      b"Content-Length: %d\r\n\r\n" % len(body) + body)
            return c.close()
        self.conns.append(c)
        c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: WebSocket\r\nConnection: Upgrade\r\n\r\nhello")
        while True:
            try:
                data = c.recv(65536)
            except OSError:
                break
            if not data:
                break
            c.sendall(data)
        self.closed.set()

    def stop(self):
        self.sock.close()


class TerminalProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.update({"SITES_YAML": "/nonexistent/sites.yaml", "SERVICES_MD": "/nonexistent/SERVICES.md",
                           "BOARD_PASS": "pw", "BOARD_USER": "u", "DB_PATH": ":memory:", "BIND_ADDR": "127.0.0.1",
                           "PHONE_TOKEN": "ptok", "RATE_LIMIT_BURST": "1000", "NTFY_SESSIONS_URL": ""})
        import app as application

        cls.app = application
        cls.server = web.serve_in_thread(application.app)
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.ttyd = FakeTtyd()
        self.addCleanup(self.ttyd.stop)
        self.swap(self.app, "TERMINAL_URL", self.ttyd.url)
        self.swap(self.app.board, "tmux_sessions", lambda: {"win": {"name": "win"}})

    def swap(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, old)

    def open(self, path, login=LOGIN, origin="self", upgrade=False):
        s = socket.create_connection(("127.0.0.1", self.port), 5)
        self.addCleanup(s.close)
        host = f"127.0.0.1:{self.port}"
        head = [f"GET {path} HTTP/1.1", f"Host: {host}"]
        if login:
            head.append(f"Authorization: {login}")
        if origin:
            head.append("Origin: " + (f"http://{host}" if origin == "self" else origin))
        if upgrade:
            head += ["Upgrade: websocket", "Connection: Upgrade", "Sec-WebSocket-Key: a2V5a2V5a2V5a2V5a2V5aw==",
                     "Sec-WebSocket-Version: 13", "Sec-WebSocket-Protocol: tty"]
        else:
            head.append("Connection: close")
        s.sendall(("\r\n".join(head) + "\r\n\r\n").encode())
        return s

    def read(self, s, until):
        out = b""
        while until not in out:
            chunk = s.recv(65536)
            if not chunk:
                break
            out += chunk
        return out

    def ws(self, path="/term/ws?arg=win", **kw):
        s = self.open(path, upgrade=True, **kw)
        return s, self.read(s, b"hello")

    def test_page_and_token_pass_through(self):
        for path, upstream in (("/term/?arg=win", "GET /?arg=win "), ("/term/token", "GET /token ")):
            s = self.open(path)
            got = self.read(s, b"zipped")
            self.assertTrue(got.startswith(b"HTTP/1.1 200"), got)
            self.assertIn(b"Content-Type: text/html", got)
            self.assertIn(b"Content-Encoding: gzip", got)
            self.assertIn(b"X-Frame-Options: SAMEORIGIN", got)  # no other site may frame a shell
            self.assertTrue(got.endswith(b"\x1f\x8bzipped"))
            self.assertTrue(self.ttyd.heads[-1].startswith(upstream), self.ttyd.heads[-1])

    def test_page_needs_login(self):
        self.assertIn(b" 401 ", self.read(self.open("/term/?arg=win", login=None), b"\r\n\r\n"))
        self.assertEqual(self.ttyd.heads, [])

    def test_ws_needs_login(self):
        for login in (None, "Bearer ptok", "Basic eDp4"):
            _, got = self.ws(login=login)
            self.assertTrue(got.startswith(b"HTTP/1.1 401"), got)
        self.assertEqual(self.ttyd.heads, [])

    def test_ws_needs_matching_origin(self):
        for origin in (None, "http://evil.example"):
            _, got = self.ws(origin=origin)
            self.assertTrue(got.startswith(b"HTTP/1.1 403"), got)
        self.assertEqual(self.ttyd.heads, [])

    def test_ws_refuses_window_that_is_gone(self):
        self.swap(self.app.board, "tmux_sessions", lambda: {})
        for path in ("/term/ws?arg=win", "/term/ws"):
            _, got = self.ws(path)
            self.assertTrue(got.startswith(b"HTTP/1.1 409"), got)
        self.assertEqual(self.ttyd.heads, [])

    def test_ws_refuses_extra_arguments(self):
        """ttyd turns every arg= into a command-line argument; only the one that was checked may go through."""
        self.ws("/term/ws?arg=win&arg=other&x=1")
        self.assertTrue(self.ttyd.heads[-1].startswith("GET /ws?arg=win HTTP/1.1\r\n"), self.ttyd.heads[-1])

    def test_ws_bytes_both_ways(self):
        s, got = self.ws()
        self.assertTrue(got.startswith(b"HTTP/1.1 101"), got)
        payload = os.urandom(200_000)
        threading.Thread(target=s.sendall, args=(payload,), daemon=True).start()
        back = b""
        while len(back) < len(payload):
            back += s.recv(65536)
        self.assertEqual(back, payload)

    def test_ws_sends_ttyd_its_own_host_and_origin(self):
        self.ws()
        head = self.ttyd.heads[-1]
        self.assertIn("Sec-WebSocket-Protocol: tty", head)
        self.assertIn(f"Host: {self.ttyd.url[7:]}", head)
        self.assertIn(f"Origin: {self.ttyd.url}", head)

    def test_ws_client_close_ends_ttyd_side(self):
        s, _ = self.ws()
        s.close()
        self.assertTrue(self.ttyd.closed.wait(2))

    def test_ws_ttyd_close_ends_client_side(self):
        s, _ = self.ws()
        self.ttyd.conns[0].shutdown(socket.SHUT_RDWR)
        s.settimeout(2)
        self.assertEqual(s.recv(10), b"")

    def test_ttyd_down(self):
        self.ttyd.stop()
        self.swap(self.app, "TERMINAL_URL", "http://127.0.0.1:1")
        for got in (self.read(self.open("/term/?arg=win"), b"answering"), self.read(self.open("/term/ws?arg=win", upgrade=True), b"answering")):
            self.assertTrue(got.startswith(b"HTTP/1.1 502"), got)
            self.assertIn(b"terminal not answering", got)


class UnixSocketTerminalTests(TerminalProxyTests):
    """The same pass-through when ttyd listens on a Unix socket in a private folder: the board is the only way in, and
    ttyd is never sent the board's password."""

    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.ttyd = FakeTtyd(os.path.join(folder, "ttyd.sock"))
        self.addCleanup(self.ttyd.stop)
        self.swap(self.app, "TERMINAL_URL", self.ttyd.url)
        self.swap(self.app.board, "tmux_sessions", lambda: {"win": {"name": "win"}})

    def test_ws_sends_ttyd_its_own_host_and_origin(self):
        self.ws()
        head = self.ttyd.heads[-1]
        self.assertIn("Sec-WebSocket-Protocol: tty", head)
        self.assertIn("Host: localhost", head)
        self.assertIn("Origin: http://localhost", head)

    def test_no_password_goes_to_ttyd(self):
        self.read(self.open("/term/token"), b"zipped")
        s, _ = self.ws()
        s.sendall(b"x")
        self.read(s, b"x")
        self.assertEqual(len(self.ttyd.heads), 2)
        for head in self.ttyd.heads:
            self.assertNotIn("Authorization", head)
            self.assertNotIn("pw", head)


if __name__ == "__main__":
    unittest.main()
