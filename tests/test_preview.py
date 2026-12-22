"""preview.py against fixture registers shaped like the real sites.yaml and SERVICES.md; no real files."""

import http.server
import importlib.util
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import board  # noqa: E402
import preview  # noqa: E402

HAS_YAML = importlib.util.find_spec("yaml") is not None  # optional: only for reading a sites.yaml

_ENV = mock.patch.dict(os.environ, {"PUBLIC_URL": "http://192.0.2.80:8101", "PORT": "8101"})  # the fixtures' host


def setUpModule():  # only while this module runs: the app other modules import must not see it
    _ENV.start()
    os.environ.pop("TERMINAL_URL", None)


def tearDownModule():
    _ENV.stop()

SITES = """sites:
  - name: Corner Bakery (preview)
    url: http://192.0.2.80:8092/
    expect: Bakery
  - name: Bakery public
    url: https://bakery.example.com/health
    link: https://bakery.example.com/
    repo: https://github.com/example-user/bakery-site
  - name: Other
    url: https://other.example.com/
    repo: https://github.com/example-user/other-site
"""

SERVICES = """# Ports

| Port | Project | What | Bind | How it runs |
|---|---|---|---|---|
| 8092 | bakery-site | nginx static preview | 0.0.0.0 | compose |
| 8125 | bakery-site | Mailpit | 127.0.0.1 | compose |
| 8096 | photo-tool (~/code/photo-tool) | review server | 0.0.0.0 | loose |
| 80, 8443 | music-shop | Caddy edge | 0.0.0.0 | compose |
"""

SS = """LISTEN 0 512 127.0.0.1:34021 0.0.0.0:* users:(("claude",pid=500,fd=21))
LISTEN 0 5 0.0.0.0:8094 0.0.0.0:* users:(("python",pid=501,fd=4))
LISTEN 0 5 127.0.0.1:5173 0.0.0.0:* users:(("node",pid=502,fd=4))
LISTEN 0 5 [::1]:6000 [::]:* users:(("node",pid=502,fd=5))
LISTEN 0 5 0.0.0.0:9999 0.0.0.0:* users:(("other",pid=900,fd=4))
LISTEN 0 5 *:8101 *:* users:(("python3",pid=501,fd=4))
LISTEN 0 5 0.0.0.0:7000 0.0.0.0:* users:(("claude",pid=501,fd=4),("node",pid=501,fd=5))
"""
TREE = {100: [500, 501], 501: [502]}


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sites = Path(self.tmp.name) / "sites.yaml"
        self.services = Path(self.tmp.name) / "SERVICES.md"
        self.sites.write_text(SITES)
        self.services.write_text(SERVICES)
        p = mock.patch.object(board, "_children", lambda pid: TREE.get(pid, []))
        p.start()
        self.addCleanup(p.stop)

    def known(self, folder):
        return preview.known(folder, self.sites, self.services)

    @unittest.skipUnless(HAS_YAML, "PyYAML is not installed")
    def test_known_from_sites_repo_match(self):
        links = [l for l in self.known("/srv/user/code/bakery-site") if l["source"] == "sites"]
        self.assertEqual([l["url"] for l in links], ["https://bakery.example.com/"])  # link beats url
        self.assertFalse(links[0]["loopback"])

    def test_known_from_services_table(self):
        urls = [l["url"] for l in self.known("/x/bakery-site") if l["source"] == "services"]
        self.assertIn("http://192.0.2.80:8092/", urls)
        # project cell with a path in brackets, and a multi-port cell
        self.assertEqual([l["url"] for l in self.known("/x/photo-tool")], ["http://192.0.2.80:8096/"])
        self.assertEqual(len(self.known("/x/music-shop")), 2)

    def test_services_loopback_marked(self):
        by = {l["url"]: l for l in self.known("/x/bakery-site")}
        self.assertTrue(by["http://192.0.2.80:8125/"]["loopback"])
        self.assertFalse(by["http://192.0.2.80:8092/"]["loopback"])

    def test_listening_keeps_descendants_only(self):
        ports = [l["url"] for l in preview.listening(100, SS)]
        self.assertIn("http://192.0.2.80:8094/", ports)
        self.assertIn("http://192.0.2.80:5173/", ports)  # grandchild
        self.assertNotIn("http://192.0.2.80:9999/", ports)

    def test_listening_drops_claude_and_board_ports(self):
        ports = [l["url"] for l in preview.listening(100, SS)]
        for bad in ("34021", "8101", "7000"):
            self.assertFalse(any(bad in u for u in ports), bad)

    def test_listening_loopback_flag(self):
        by = {l["url"]: l for l in preview.listening(100, SS)}
        self.assertTrue(by["http://192.0.2.80:5173/"]["loopback"])
        self.assertTrue(by["http://192.0.2.80:6000/"]["loopback"])
        self.assertFalse(by["http://192.0.2.80:8094/"]["loopback"])

    def test_for_row_dedupes_by_port(self):
        ss = 'LISTEN 0 5 0.0.0.0:8092 0.0.0.0:* users:(("nginx",pid=501,fd=4))\n'
        with mock.patch.dict(os.environ, {"SITES_YAML": str(self.sites), "SERVICES_MD": str(self.services)}):
            links = preview.for_row("/x/bakery-site", 100, ss)
        self.assertEqual(sum(1 for l in links if l["url"].endswith(":8092/")), 1)

    @mock.patch.dict(os.environ, {"TERMINAL_URL": "http://192.0.2.80:8102"})  # ttyd on a port of its own
    def test_known_never_links_board_ports(self):
        self.services.write_text(SERVICES + "| 8101 | claude-sessions | board | 192.0.2.80 | unit |\n"
                                 "| 8102 | claude-sessions | ttyd terminal | 192.0.2.80 | unit |\n"
                                 "| 8200 | claude-sessions | other | 192.0.2.80 | unit |\n")
        self.sites.write_text(SITES + "  - name: Board\n    url: http://127.0.0.1:8101/\n"
                              "    repo: https://github.com/example-user/claude-sessions\n"
                              "  - name: Term\n    url: http://192.0.2.80:8102/\n"
                              "    repo: https://github.com/example-user/claude-sessions\n")
        urls = [l["url"] for l in self.known("/x/claude-sessions")]
        self.assertEqual(urls, ["http://192.0.2.80:8200/"])

    @unittest.skipUnless(HAS_YAML, "PyYAML is not installed")
    def test_sites_loopback_url_rewritten_to_lan(self):
        self.sites.write_text(SITES + "  - name: Local\n    url: http://127.0.0.1:8093/\n"
                              "    repo: https://github.com/example-user/bakery-site\n")
        urls = [l["url"] for l in self.known("/x/bakery-site") if l["source"] == "sites"]
        self.assertIn("http://192.0.2.80:8093/", urls)

    def test_missing_files_give_empty(self):
        gone = Path(self.tmp.name) / "nope"
        self.assertEqual(preview.known("/x/bakery-site", gone, gone), [])

    def test_ss_failure_gives_empty(self):
        with mock.patch.object(preview, "ss_output", return_value=None):
            self.assertEqual(preview.listening(100), [])

    def test_parse_cache_follows_mtime(self):
        self.known("/x/bakery-site")
        self.services.write_text(SERVICES.replace("8092", "8192"))
        os.utime(self.services, (1, 1))
        urls = [l["url"] for l in self.known("/x/bakery-site")]
        self.assertIn("http://192.0.2.80:8192/", urls)

    def test_for_row_skips_unrelated_without_env_files(self):
        with mock.patch.dict(os.environ, {"SITES_YAML": "/nonexistent/a", "SERVICES_MD": "/nonexistent/b"}):
            self.assertEqual(preview.for_row("/x/bakery-site", 0, ""), [])


class FollowsSettingsTests(unittest.TestCase):
    def test_links_use_the_public_host(self):
        with mock.patch.dict(os.environ, {"PUBLIC_URL": "https://board.example.test"}):
            self.assertEqual(preview.lan_url(8092), "http://board.example.test:8092/")

    def test_own_ports_follow_port_and_terminal_url(self):
        with mock.patch.dict(os.environ, {"PORT": "9101", "TERMINAL_URL": "http://192.0.2.80:9102"}):
            self.assertEqual(preview.skip_ports(), {9101, 9102})

    def test_without_terminal_url_only_the_board_port_is_skipped(self):
        with mock.patch.dict(os.environ, {"PORT": "9101"}):
            os.environ.pop("TERMINAL_URL", None)
            self.assertEqual(preview.skip_ports(), {9101})


class FramingTests(unittest.TestCase):
    BOARD = "http://192.0.2.80:8101"
    REFUSED = "This page does not allow being shown here."

    def serve(self, pages):
        """pages: path -> (status, [(header, value)])"""

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                status, headers = pages[self.path]
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def check(self, *headers, status=200):
        return preview.framing(self.serve({"/": (status, headers)}) + "/", self.BOARD)

    def test_framing_headers(self):
        csp, xfo = "Content-Security-Policy", "X-Frame-Options"
        for headers, want in (
            ([], ""),
            ([(xfo, "DENY")], self.REFUSED),
            ([(xfo, "sameorigin")], self.REFUSED),
            ([(xfo, "nonsense")], ""),
            ([(csp, "default-src 'self'; frame-ancestors 'none'")], self.REFUSED),
            ([(csp, "Frame-Ancestors 'self'")], self.REFUSED),
            ([(csp, "frame-ancestors")], self.REFUSED),
            ([(csp, "default-src 'none'")], ""),
            ([(csp, "frame-ancestors *")], ""),
            ([(csp, "frame-ancestors 'self' http://192.0.2.80:8101")], ""),
            ([(csp, "frame-ancestors http://192.0.2.80:*")], ""),
            ([(csp, "frame-ancestors 192.0.2.80:8101")], ""),
            ([(csp, "frame-ancestors http:")], ""),
            ([(csp, "frame-ancestors https:")], self.REFUSED),
            ([(csp, "frame-ancestors http://192.0.2.80:9999")], self.REFUSED),
            ([(csp, "frame-ancestors http://192.0.2.80")], self.REFUSED),
            ([(csp, "frame-ancestors *"), (xfo, "DENY")], ""),  # browsers ignore the older header then
            ([(csp, "frame-ancestors *"), (csp, "frame-ancestors 'none'")], self.REFUSED),
            ([(csp, "frame-ancestors *, frame-ancestors 'none'")], self.REFUSED),
        ):
            with self.subTest(headers):
                self.assertEqual(self.check(*headers), want)

    def test_framing_login(self):
        self.assertEqual(self.check(("WWW-Authenticate", "Basic"), status=401), "This page asks for a login.")

    def test_framing_error_page_is_still_a_page(self):
        self.assertEqual(self.check(status=404), "")

    def test_framing_not_answering(self):
        url = self.serve({})
        port = int(url.rsplit(":", 1)[1])
        self.doCleanups()
        self.assertEqual(preview.framing(f"http://127.0.0.1:{port}/", self.BOARD), "This page is not answering.")
        self.assertEqual(preview.framing("file:///etc/hostname", self.BOARD), "This page is not answering.")

    def test_framing_final_page_decides(self):
        base = self.serve({"/": (302, [("Location", "/in"), ("X-Frame-Options", "DENY")]), "/in": (200, []),
                           "/b": (302, [("Location", "/no")]), "/no": (200, [("X-Frame-Options", "DENY")])})
        self.assertEqual(preview.framing(base + "/", self.BOARD), "")
        self.assertEqual(preview.framing(base + "/b", self.BOARD), self.REFUSED)


if __name__ == "__main__":
    unittest.main()
