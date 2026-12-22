"""The made-up home (scripts/demo_home.py): three invented projects and eight sessions, one in every state the board
shows. Tests and pictures use it, so no real session, prompt or path is ever needed."""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import board  # noqa: E402
import demo_home  # noqa: E402
import diffview  # noqa: E402
from svc import db  # noqa: E402


class DemoHomeFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "demo"
        self.paths = demo_home.build(self.dir)

    def test_three_projects_each_a_git_repo(self):
        code = self.paths["code"]
        self.assertEqual(sorted(p.name for p in code.iterdir()), ["bakery-site", "garden-planner", "tide-tables"])
        for p in code.iterdir():
            self.assertTrue((p / ".git").is_dir(), p)

    def test_eight_interactive_transcripts_across_the_three(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        db.migrate(conn, ROOT / "migrations")
        with mock.patch.object(board, "CLAUDE_DIR", self.paths["claude"]):
            rows = board.scan_transcripts(conn)
        self.assertEqual(len(rows), 8)
        self.assertEqual({Path(r["cwd"]).name for r in rows}, {"bakery-site", "garden-planner", "tide-tables"})
        self.assertTrue(all(r["title"] for r in rows))

    def test_one_project_has_changes_to_show(self):
        busy = demo_home.SESSIONS[0]
        got = diffview.changes(str(self.paths["code"] / busy["project"]), None, None, True)
        self.assertTrue(got["ok"], got)
        self.assertEqual([f["path"] for f in got["uncommitted"]], ["index.html"], got)

    def test_hidden_and_auto_closed_rows_are_in_the_db(self):
        conn = db.connect(self.paths["db"])
        self.addCleanup(conn.close)
        hidden = {r[0] for r in conn.execute("SELECT session_id FROM hidden")}
        closed = {r[0] for r in conn.execute("SELECT session_id FROM auto_closed")}
        self.assertEqual(hidden, {s["id"] for s in demo_home.SESSIONS if s["state"] == "hidden"})
        self.assertEqual(closed, {s["id"] for s in demo_home.SESSIONS if s["state"] == "auto_closed"})

    def test_env_file_keeps_the_demo_away_from_the_real_home(self):
        env = dict(line.split("=", 1) for line in self.paths["env"].read_text().splitlines() if "=" in line)
        self.assertEqual(env["HOME"], str(self.paths["home"]))
        self.assertEqual(env["TMUX_TMPDIR"], str(self.dir / "tmux"))
        self.assertEqual(env["BIND_ADDR"], "127.0.0.1")
        self.assertEqual(env["IDLE_CLOSE_MINUTES"], "0")
        for name in ("TERMINAL_URL", "ALLOW_NETWORK", "PUBLIC_URL", "ALLOWED_HOSTS"):  # a real .env must not leak in
            self.assertEqual(env[name], "", name)
        self.assertGreaterEqual(len(env["BOARD_PASS"]), 12)
        for name in ("USER", "LOGNAME", "BOARD_HOSTNAME"):  # the footer's ssh line and the header name
            self.assertNotEqual(env[name], os.environ.get(name), name)

    def test_building_twice_starts_from_scratch(self):
        again = demo_home.build(self.dir)
        self.assertEqual(again["code"], self.paths["code"])


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class DemoHomeLive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "demo"
        self.paths = demo_home.build(self.dir)
        env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": str(self.dir / "tmux")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TMUX", None)
        tm = mock.patch.object(board, "TMUX", ["tmux"])  # other tests leave board.TMUX pointing at `false`
        tm.start()
        self.addCleanup(tm.stop)
        self.addCleanup(demo_home.stop_live, self.dir)
        demo_home.start_live(self.dir)

    def test_every_state_shows_on_the_board(self):
        conn = db.connect(self.paths["db"])
        self.addCleanup(conn.close)
        with mock.patch.object(board, "CLAUDE_DIR", self.paths["claude"]):
            got = board.board(conn)
        state = {r["id"]: r["status"] for r in got["live"] + got["ended"] + got["hidden"]}
        want = {"busy": "busy", "idle": "idle", "waiting": "waiting", "shell": "shell", "starting": "starting",
                "ended": "ended", "auto_closed": "ended", "hidden": "ended"}
        self.assertEqual(state, {s["id"]: want[s["state"]] for s in demo_home.SESSIONS})
        self.assertEqual([r["id"] for r in got["hidden"]], [s["id"] for s in demo_home.SESSIONS if s["state"] == "hidden"])
        live = {r["id"]: r for r in got["live"]}
        self.assertTrue(all(r["tmux"] for r in live.values()))
        auto = [r for r in got["ended"] if r["auto_closed"]]
        self.assertEqual(len(auto), 1)

    def test_stop_live_ends_the_demo_tmux_server(self):
        demo_home.stop_live(self.dir)
        with mock.patch.object(board, "CLAUDE_DIR", self.paths["claude"]):
            self.assertEqual(board.live_sessions(), {})
            self.assertEqual(board.tmux_sessions(), {})


if __name__ == "__main__":
    unittest.main()
