"""Safe by default: no start without a real password, loopback unless told otherwise, and only our own Host."""

import http.client
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import settings  # noqa: E402
from svc import web  # noqa: E402

GOOD = "a-long-random-pass"


def env(**values):
    names = ("BOARD_PASS", "BIND_ADDR", "ALLOW_NETWORK", "PUBLIC_URL", "ALLOWED_HOSTS")
    clean = {k: v for k, v in os.environ.items() if k not in names}
    return mock.patch.dict(os.environ, {**clean, **values}, clear=True)


class StartupProblems(unittest.TestCase):
    def test_fine_on_loopback_with_a_long_password(self):
        for addr in ("127.0.0.1", "127.0.0.2", "::1", "localhost"):
            with env(BOARD_PASS=GOOD, BIND_ADDR=addr):
                self.assertEqual(settings.startup_problems(), [], addr)

    def test_no_password(self):
        with env(BIND_ADDR="127.0.0.1"):
            [problem] = settings.startup_problems()
        self.assertIn("BOARD_PASS is not set", problem)

    def test_short_password(self):
        with env(BOARD_PASS="x" * 11, BIND_ADDR="127.0.0.1"):
            [problem] = settings.startup_problems()
        self.assertIn("12 characters", problem)
        with env(BOARD_PASS="x" * 12, BIND_ADDR="127.0.0.1"):
            self.assertEqual(settings.startup_problems(), [])

    def test_network_needs_allow_network(self):
        for addr in ("0.0.0.0", "192.0.2.80", "::"):
            with env(BOARD_PASS=GOOD, BIND_ADDR=addr):
                [problem] = settings.startup_problems()
            self.assertIn("ALLOW_NETWORK=1", problem)
            self.assertIn("shell", problem)  # says what is at risk
        with env(BOARD_PASS=GOOD, BIND_ADDR="192.0.2.80", ALLOW_NETWORK="1"):
            self.assertEqual(settings.startup_problems(), [])


class LoopbackCheck(unittest.TestCase):
    def test_only_real_loopback_addresses_count(self):
        for addr in ("127.0.0.1", "127.0.0.2", "::1", "localhost", " 127.0.0.1 "):
            self.assertTrue(settings.is_loopback(addr), addr)
        for addr in ("127.attacker.example", "0", "0.0.0.0", "192.0.2.80", "::ffff:192.0.2.1", "localhost.evil.test", ""):
            self.assertFalse(settings.is_loopback(addr), addr)

    def test_a_name_that_only_looks_loopback_needs_allow_network(self):
        with env(BOARD_PASS=GOOD, BIND_ADDR="127.attacker.example"):
            [problem] = settings.startup_problems()
        self.assertIn("ALLOW_NETWORK=1", problem)


class WildcardNeedsPublicUrl(unittest.TestCase):
    def test_all_interfaces_without_public_url_is_refused(self):
        with env(BOARD_PASS=GOOD, BIND_ADDR="0.0.0.0", ALLOW_NETWORK="1"):
            [problem] = settings.startup_problems()
        self.assertIn("PUBLIC_URL", problem)
        with env(BOARD_PASS=GOOD, BIND_ADDR="0.0.0.0", ALLOW_NETWORK="1", PUBLIC_URL="http://192.0.2.80:8101"):
            self.assertEqual(settings.startup_problems(), [])


class AppRefusesToStart(unittest.TestCase):
    """app.py itself: exits with the reason, before it listens."""

    def start(self, **values):
        clean = {k: v for k, v in os.environ.items() if k not in ("BOARD_PASS", "BIND_ADDR", "ALLOW_NETWORK")}
        # Empty values beat a developer's .env next to app.py (load_env only fills names that are not set).
        run_env = {**clean, "DB_PATH": ":memory:", "PORT": "0", "XDG_CONFIG_HOME": "/nonexistent", "ALLOW_NETWORK": "",
                   "PUBLIC_URL": "", **values}
        return subprocess.run([sys.executable, str(ROOT / "app.py")], env=run_env, capture_output=True, text=True,
                              timeout=30, cwd="/")

    def test_no_password(self):
        out = self.start(BIND_ADDR="127.0.0.1", BOARD_PASS="")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("BOARD_PASS is not set", out.stdout + out.stderr)

    def test_network_without_allow(self):
        out = self.start(BIND_ADDR="0.0.0.0", BOARD_PASS=GOOD)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("ALLOW_NETWORK=1", out.stdout + out.stderr)


class AllowedHosts(unittest.TestCase):
    def test_loopback_public_url_allows_the_loopback_names(self):
        with env(BIND_ADDR="127.0.0.1"):
            self.assertEqual(settings.allowed_hosts(), {"127.0.0.1", "localhost", "::1"})

    def test_public_host_and_extras(self):
        with env(PUBLIC_URL="https://board.example.test", ALLOWED_HOSTS="Box.Lan, 192.0.2.80"):
            self.assertEqual(settings.allowed_hosts(), {"board.example.test", "box.lan", "192.0.2.80"})


class HostCheck(unittest.TestCase):
    """Against DNS rebinding: a page on evil.test that makes its name point at this server still sends Host: evil.test."""

    @classmethod
    def setUpClass(cls):
        cls.app = web.App("t")
        cls.app.allowed_hosts = {"127.0.0.1", "localhost", "::1"}
        cls.app.get("/x")(lambda req: web.text("ok"))
        cls.app.upgrade("/ws")(lambda handler, req: web.text("would upgrade", 200))
        cls.server = web.serve_in_thread(cls.app)
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path, host, upgrade=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        headers = {"Host": host}
        if upgrade:
            headers.update({"Upgrade": "websocket", "Connection": "Upgrade"})
        conn.request("GET", path, headers=headers)
        return conn.getresponse().status

    def test_own_host_passes(self):
        self.assertEqual(self.get("/x", f"127.0.0.1:{self.port}"), 200)
        self.assertEqual(self.get("/x", f"localhost:{self.port}"), 200)
        self.assertEqual(self.get("/x", f"[::1]:{self.port}"), 200)

    def test_other_host_refused_everywhere(self):
        for path in ("/x", "/health", "/nothing"):
            self.assertEqual(self.get(path, f"evil.test:{self.port}"), 403, path)
        self.assertEqual(self.get("/ws", "evil.test", upgrade=True), 403)
        self.assertEqual(self.get("/x", ""), 403)

    def test_no_list_means_no_check(self):
        app = web.App("open")
        app.get("/x")(lambda req: web.text("ok"))
        self.assertEqual(app.dispatch(web.Request("GET", "/x", {}, {"Host": "evil.test"}, b"", "127.0.0.1")).status, 200)


if __name__ == "__main__":
    unittest.main()


class BodyAndFraming(unittest.TestCase):
    """Security review 2026-12-20: request bodies are bounded before anything reads them, and no other site may frame a page."""

    @classmethod
    def setUpClass(cls):
        cls.app = web.App("t")
        cls.app.allowed_hosts = {"127.0.0.1"}
        cls.app.route("POST", "/x")(lambda req: web.text("ok"))
        cls.app.get("/x")(lambda req: web.text("ok"))
        cls.app.get("/own")(lambda req: web.text("ok", 200, [("Content-Security-Policy", "sandbox; frame-ancestors 'none'")]))
        cls.server = web.serve_in_thread(cls.app)
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def raw(self, head: bytes) -> bytes:
        import socket
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(s.close)
        s.sendall(head)
        return s.recv(200)

    def post_with_length(self, length: str) -> bytes:
        return self.raw(f"POST /x HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {length}\r\n\r\n".encode())

    def test_negative_or_bad_length_is_400_without_reading(self):
        for bad in ("-1", "abc", "1e3"):
            self.assertTrue(self.post_with_length(bad).startswith(b"HTTP/1.1 400"), bad)

    def test_length_over_the_limit_is_413_without_reading(self):
        self.assertTrue(self.post_with_length(str(11 * 1024 * 1024)).startswith(b"HTTP/1.1 413"))

    def test_a_silent_client_is_dropped(self):
        self.assertLessEqual(web.BaseHandler.timeout or 0, 60)
        self.assertGreater(web.BaseHandler.timeout or 0, 0)

    def headers(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", path, headers={"Host": "127.0.0.1"})
        r = conn.getresponse()
        r.read()
        return r

    def test_pages_refuse_other_sites_frames(self):
        r = self.headers("/x")
        self.assertEqual(r.getheader("X-Frame-Options"), "SAMEORIGIN")
        self.assertIn("frame-ancestors 'self'", r.getheader("Content-Security-Policy") or "")

    def test_a_route_with_its_own_policy_keeps_it(self):
        r = self.headers("/own")
        self.assertEqual(r.getheader("Content-Security-Policy"), "sandbox; frame-ancestors 'none'")


class FilesStayOffline(unittest.TestCase):
    """Security review 2026-12-20: a served file or Markdown page cannot tell another host that it was opened."""

    def test_no_remote_sources_in_file_policies(self):
        src = (ROOT / "app.py").read_text()
        block = src.split("FILE_CSP = {", 1)[1].split("}", 1)[0]
        self.assertNotIn("https:", block)

    def test_markdown_page_loads_nothing_remote(self):
        self.assertNotIn("https://", (ROOT / "templates" / "markdown.html").read_text().split("<style>", 1)[0])


class PrivateFiles(unittest.TestCase):
    """Security review 2026-12-20: the database holds every session's prompts; other users of the computer must not read it."""

    def test_new_db_folder_and_file_are_private_whatever_the_umask(self):
        import tempfile
        from svc import db
        with tempfile.TemporaryDirectory() as tmp:
            old = os.umask(0o022)
            try:
                path = Path(tmp) / "data" / "board.db"
                conn = db.connect(path)
                conn.execute("CREATE TABLE t (x)")
                conn.commit()
                conn.close()
            finally:
                os.umask(old)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_side_files_left_by_an_older_board_are_made_private(self):
        """2026-12-21: SQLite reuses an existing -wal with its old mode, and it holds the latest prompts."""
        import tempfile
        from svc import db
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "board.db"
            first = db.connect(path)
            first.execute("CREATE TABLE t (x)")
            first.commit()
            sides = [Path(f"{path}-wal"), Path(f"{path}-shm")]
            for side in sides:
                side.chmod(0o644)
            second = db.connect(path)
            modes = [side.stat().st_mode & 0o777 for side in sides]
            second.close()
            first.close()
            self.assertEqual(modes, [0o600, 0o600])

    def test_board_unit_sets_a_private_umask(self):
        self.assertIn("UMask=0077", (ROOT / "deploy" / "claude-sessions.service").read_text())
