"""Waiting state: hook events from Claude Code light the red lamp until the session is busy again."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import board  # noqa: E402
import waiting  # noqa: E402
from svc import db  # noqa: E402


class WaitingTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        db.migrate(self.conn, ROOT / "migrations")

    def rec(self, event="Notification", kind="permission_prompt", at=100, sid="s1"):
        return waiting.record(self.conn, sid, event, kind, "m", at)

    def test_permission_spell_ends_at_any_registry_update_after_grace(self):
        row = self.rec(at=100_000)
        st = waiting.state
        self.assertIsNone(st(row, {"status": "busy", "statusUpdatedAt": 101_000}))  # busy is never at a prompt, even inside grace
        self.assertEqual(st(row, {"status": "waiting", "statusUpdatedAt": 101_000}), "permission")  # inside grace
        self.assertEqual(st(row, {"status": "idle", "statusUpdatedAt": 101_000}), "permission")
        self.assertIsNone(st(row, {"status": "busy", "statusUpdatedAt": 150_000}))
        self.assertIsNone(st(row, {"status": "idle", "statusUpdatedAt": 200_000}))
        self.assertEqual(st(row, {"status": "idle", "statusUpdatedAt": 99_000}), "permission")
        self.assertTrue(waiting.spell_over(row, {"status": "idle", "statusUpdatedAt": 200_000}))

    def test_user_prompt_ends_spell(self):
        self.rec()
        self.rec("UserPromptSubmit", None, 120)
        self.assertEqual(waiting.rows(self.conn), {})

    def test_idle_prompt_does_not_light_red(self):
        self.assertIsNone(waiting.state(self.rec(kind="idle_prompt"), {"status": "idle", "statusUpdatedAt": 90}))

    def test_unknown_event_ignored(self):
        self.assertIsNone(self.rec("Stop", None))
        self.assertEqual(waiting.rows(self.conn), {})

    def test_idle_prompt_keeps_pending_permission(self):
        self.rec()
        self.rec(kind="idle_prompt", at=200)
        r = waiting.rows(self.conn)["s1"]
        self.assertEqual((r["kind"], r["at"]), ("permission_prompt", 100))

    def test_unknown_notification_kind_ignored(self):
        self.assertIsNone(self.rec(kind="auth_success"))
        self.assertIsNone(self.rec(kind=None))
        self.assertEqual(waiting.rows(self.conn), {})

    def test_latest_event_replaces_and_resets_pushed(self):
        self.rec()
        self.conn.execute("UPDATE hook_events SET pushed=1")
        waiting.record(self.conn, "s1", "Notification", "permission_prompt", "m", 200, reg={"statusUpdatedAt": 5000})
        r = waiting.rows(self.conn)["s1"]
        self.assertEqual((r["at"], r["pushed"]), (200, 0))


    def test_push_only_when_no_active_terminal(self):
        row = self.rec(kind="idle_prompt")
        self.assertFalse(waiting.should_push(row, 1, True))
        self.assertTrue(waiting.should_push(row, 0, True))

    def test_push_once_per_spell(self):
        row = self.rec(kind="idle_prompt", at=100_000)
        self.conn.execute("UPDATE hook_events SET pushed=1")
        again = waiting.record(self.conn, "s1", "Notification", "idle_prompt", "m", 105_000, reg={"statusUpdatedAt": 90_000})
        self.assertEqual(again["pushed"], 1)
        self.assertFalse(waiting.should_push(again, 0, True))

    def test_new_spell_pushes_again(self):
        self.rec(kind="idle_prompt", at=100_000)
        self.conn.execute("UPDATE hook_events SET pushed=1")
        new = waiting.record(self.conn, "s1", "Notification", "idle_prompt", "m", 300_000, reg={"statusUpdatedAt": 200_000})
        self.assertEqual(new["pushed"], 0)
        self.assertTrue(waiting.should_push(new, 0, True))

    def test_push_disabled(self):
        self.assertFalse(waiting.should_push(self.rec(kind="idle_prompt"), 0, False))

    def test_push_failure_returns_false(self):
        self.assertFalse(waiting.push("http://127.0.0.1:9/x", "t", "b", None))

    def test_active_clients_counts_recent_only(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "tmux"
            fake.write_text("#!/bin/sh\necho 1000000\necho 998800\n")
            fake.chmod(0o755)
            old = board.TMUX
            board.TMUX = [str(fake)]
            try:
                self.assertEqual(board.active_clients("w", now=1_000_000, minutes=10), 1)
            finally:
                board.TMUX = old
    def test_idle_after_answered_permission_starts_new_spell(self):
        self.rec(at=100_000)
        self.conn.execute("UPDATE hook_events SET pushed=1")
        row = waiting.record(self.conn, "s1", "Notification", "idle_prompt", "m", 200_000, reg={"statusUpdatedAt": 150_000})
        self.assertEqual((row["kind"], row["pushed"]), ("idle_prompt", 0))
        self.assertTrue(waiting.should_push(row, 0, True))

    def test_push_encodes_non_ascii_title(self):
        import http.server, threading
        got = {}

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                got["t"] = self.headers["Title"]
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_port}/x"
        self.assertTrue(waiting.push(url, "caf\u00e9", "b", None))
        self.assertEqual(got["t"], "=?UTF-8?B?Y2Fmw6k=?=")
        self.assertTrue(waiting.push(url, "plain", "b", None))
        self.assertEqual(got["t"], "plain")
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    unittest.main()
