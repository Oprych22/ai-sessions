"""Runs with the stdlib: python3 -m unittest discover -s tests. Uses a throwaway ~/.claude layout, never the real one."""

import json
import os
import shlex
import subprocess
import sys
import time
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from svc import db  # noqa: E402
import board  # noqa: E402


def line(**kw):
    return json.dumps(kw) + "\n"


def user(text, ts, cwd="/srv/x/code/demo", entrypoint="cli", **extra):
    return line(type="user", message={"role": "user", "content": text}, timestamp=ts, cwd=cwd, entrypoint=entrypoint, **extra)


os.environ.update({"SITES_YAML": "/nonexistent/sites.yaml", "SERVICES_MD": "/nonexistent/SERVICES.md",
                   "NEW_PROJECT_TEMPLATE": ""})  # never the real registers, nor the live .env's template


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.claude = Path(self.tmp.name) / ".claude"
        (self.claude / "projects" / "-home-x-code-demo").mkdir(parents=True)
        (self.claude / "sessions").mkdir()
        board.CLAUDE_DIR = self.claude
        # Projects root of its own: the real ~/code may not exist (CI) and must never be used.
        (Path(self.tmp.name) / "code").mkdir()
        self.addCleanup(setattr, board, "CODE_ROOT", board.CODE_ROOT)
        board.CODE_ROOT = Path(self.tmp.name) / "code"
        board.TMUX = ["false"]  # no tmux server in tests: list-sessions fails, treated as "no windows"
        self._real_tmux_sessions = board.tmux_sessions
        self.conn = db.connect(":memory:")
        db.migrate(self.conn, ROOT / "migrations")

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_transcripts_folder_yet_is_an_empty_board(self):
        """A computer where Claude Code has not run yet has no ~/.claude/projects: an empty list, not a 500."""
        import shutil
        shutil.rmtree(self.claude / "projects")
        self.assertEqual(board.scan_transcripts(self.conn), [])
        b = board.board(self.conn)
        self.assertEqual((b["live"], b["ended"], b["hidden"]), ([], [], []))

    def write(self, sid, text):
        p = self.claude / "projects" / "-home-x-code-demo" / f"{sid}.jsonl"
        p.write_text(text)
        return p

    SID = "11111111-2222-3333-4444-555555555555"
    SID2 = "aaaaaaaa-2222-3333-4444-555555555555"

    def test_reads_title_prompts_cost_and_skips_headless(self):
        self.write(
            self.SID,
            line(type="mode", mode="normal")
            + user("<command-name>/resume</command-name>", "2026-10-01T10:00:00Z")
            + user("Build me a board", "2026-10-01T10:00:01Z")
            + line(type="assistant", message={"role": "assistant", "content": []}, timestamp="2026-10-01T10:00:05Z")
            + user([{"type": "tool_result", "content": "x"}], "2026-10-01T10:00:06Z")
            + user("make it blue", "2026-10-01T10:01:00Z")
            + line(type="ai-title", aiTitle="Board for sessions")
            + line(type="cost-state", totalCostUSD=1.25, totalLinesAdded=40),
        )
        self.write(self.SID2, user("headless run", "2026-10-01T11:00:00Z", entrypoint="sdk-cli"))
        rows = board.scan_transcripts(self.conn)
        self.assertEqual([r["id"] for r in rows], [self.SID])
        r = rows[0]
        self.assertEqual(r["title"], "Board for sessions")
        self.assertEqual(r["first_prompt"], "Build me a board")
        self.assertEqual(r["last_prompt"], "make it blue")
        self.assertEqual(r["prompts"], 2)
        self.assertEqual(r["cwd"], "/srv/x/code/demo")
        self.assertEqual(r["last_active"], "2026-10-01T10:01:00Z")
        self.assertEqual(r["cost_usd"], 1.25)
        # second scan comes from the cache and gives the same answer
        self.assertEqual(board.scan_transcripts(self.conn)[0]["title"], "Board for sessions")

    def test_cache_invalidates_when_file_grows(self):
        p = self.write(self.SID, user("first", "2026-10-01T10:00:00Z"))
        self.assertEqual(board.scan_transcripts(self.conn)[0]["last_prompt"], "first")
        with p.open("a") as fh:
            fh.write(user("second", "2026-10-01T10:05:00Z"))
        os.utime(p, (p.stat().st_atime, p.stat().st_mtime + 5))
        self.assertEqual(board.scan_transcripts(self.conn)[0]["last_prompt"], "second")

    def test_large_file_reads_head_and_tail_only(self):
        filler = line(type="file-history-snapshot", snapshot={"blob": "x" * 4000}) * 200  # ~800 KB in the middle
        self.write(
            self.SID,
            user("start", "2026-10-01T10:00:00Z") + filler + user("end", "2026-10-01T12:00:00Z")
            + line(type="ai-title", aiTitle="Big one"),
        )
        r = board.scan_transcripts(self.conn)[0]
        self.assertEqual((r["first_prompt"], r["last_prompt"], r["title"]), ("start", "end", "Big one"))
        self.assertIsNone(r["prompts"])

    def test_live_registry_needs_matching_process(self):
        me = os.getpid()
        good = {"pid": me, "sessionId": self.SID, "procStart": board.proc_start(me), "tmux": "demo:@1.%1", "status": "busy", "cwd": "/srv/x"}
        stale = {"pid": me, "sessionId": self.SID2, "procStart": "1", "tmux": "old:@1.%1", "status": "idle"}
        (self.claude / "sessions" / "1.json").write_text(json.dumps(good))
        (self.claude / "sessions" / "2.json").write_text(json.dumps(stale))
        live = board.live_sessions()
        self.assertEqual(list(live), [self.SID])
        self.assertEqual(live[self.SID]["tmux_session"], "demo")
        # a tmux server with one window holding this very process
        board.tmux_sessions = lambda: {
            "demo": {"name": "demo", "attached": True, "activity": 0, "created": 0, "command": "bash",
                     "path": "/srv/x", "claude_pid": me, "resume_id": None, "pane_id": "%1"}
        }
        self.addCleanup(setattr, board, "tmux_sessions", self._real_tmux_sessions)
        self.write(self.SID, user("hello", "2026-10-01T10:00:00Z"))
        self.write(self.SID2, user("older", "2026-09-01T10:00:00Z"))
        b = board.board(self.conn)
        self.assertEqual([r["id"] for r in b["live"]], [self.SID])
        self.assertEqual(b["live"][0]["status_word"], "working")
        self.assertEqual(b["live"][0]["tmux"], "demo")
        self.assertTrue(b["live"][0]["attached"])
        self.assertEqual(b["windows"], [])
        self.assertEqual([r["id"] for r in b["ended"]], [self.SID2])
        # the window name is remembered for a later Resume
        self.assertEqual(self.conn.execute("SELECT name FROM tmux_names").fetchone()[0], "demo")

    def test_hide_and_unhide(self):
        self.write(self.SID, user("hello", "2026-10-01T10:00:00Z"))
        board.set_hidden(self.conn, self.SID, True)
        b = board.board(self.conn)
        self.assertEqual(b["ended"], [])
        self.assertEqual([r["id"] for r in b["hidden"]], [self.SID])
        board.set_hidden(self.conn, self.SID, False)
        self.assertEqual(len(board.board(self.conn)["ended"]), 1)
        with self.assertRaises(ValueError):
            board.set_hidden(self.conn, "not-an-id", True)

    def test_claude_under_finds_this_process_tree(self):
        # python -> (no claude): None; a fake argv is not possible without spawning, so check the shape on ourselves
        self.assertIsNone(board.claude_under(os.getpid()))
        self.assertEqual(board._children(1 << 30), [])

    def test_window_of_prefers_pid_then_pane_then_name(self):
        windows = {"main": {"claude_pid": 42, "pane_id": "%22"}, "other": {"claude_pid": None, "pane_id": "%3"}}
        self.assertEqual(board.window_of({"pid": 42, "tmux": "manage:@22.%22", "tmux_session": "manage"}, windows), "main")
        self.assertEqual(board.window_of({"pid": 7, "tmux": "old:@1.%3", "tmux_session": "old"}, windows), "other")
        self.assertEqual(board.window_of({"pid": 7, "tmux": "other:@1.%9", "tmux_session": "other"}, windows), "other")
        self.assertIsNone(board.window_of({"pid": 7, "tmux": "gone:@1.%9", "tmux_session": "gone"}, windows))

    def test_window_of_never_gives_a_provider_window(self):
        """A claude run by an approved OpenCode command inherits its pane: it must not claim the Gemini window."""
        windows = {"gemini--demo": {"claude_pid": None, "pane_id": "%5", "provider": "gemini"}}
        self.assertIsNone(board.window_of({"pid": 7, "tmux": "gemini--demo:@1.%5", "tmux_session": "gemini--demo"},
                                          windows))

    def test_plan_open(self):
        # no window, nothing remembered: missing
        self.assertEqual(board.plan_open(self.conn, "ghost"), ("missing", "ghost"))
        # a session that last ran in "demo", now ended: resume it there, in its folder
        self.write(self.SID, user("hello", "2026-10-01T10:00:00Z") + line(type="ai-title", aiTitle="Demo work"))
        board.scan_transcripts(self.conn)
        self.conn.execute("INSERT INTO tmux_names VALUES (?, 'demo', '2026-10-01T10:00:00')", (self.SID,))
        self.assertEqual(board.plan_open(self.conn, "demo"), ("resume", self.SID, "/srv/x/code/demo", "Demo work", "demo"))
        # the same session live in another window: attach there instead
        me = os.getpid()
        (self.claude / "sessions" / "1.json").write_text(json.dumps(
            {"pid": me, "sessionId": self.SID, "procStart": board.proc_start(me), "tmux": "other:@1.%1", "status": "idle"}))
        real = board.tmux_sessions
        board.tmux_sessions = lambda: {"other": {"name": "other", "attached": False, "activity": 0, "created": 0,
                                                 "command": "claude", "path": "/", "claude_pid": me, "resume_id": None}}
        try:
            self.assertEqual(board.plan_open(self.conn, "demo"), ("attach", "other"))
            self.assertEqual(board.plan_open(self.conn, "other"), ("attach", "other"))
        finally:
            board.tmux_sessions = real
        with self.assertRaises(ValueError):
            board.plan_open(self.conn, "no spaces here")

    def test_live_without_transcript_is_called_by_its_registry_name(self):
        me = os.getpid()
        (self.claude / "sessions" / "1.json").write_text(json.dumps(
            {"pid": me, "sessionId": self.SID, "procStart": board.proc_start(me), "status": "busy", "name": "bot 2026-12-20-demo"}))
        with mock.patch.object(board, "tmux_sessions", dict):
            self.assertEqual([r["title"] for r in board.board(self.conn)["live"]], ["bot 2026-12-20-demo"])

    def test_resume_uses_typed_name_then_remembered_then_folder(self):
        self.write(self.SID, user("hello", "2026-10-01T10:00:00Z"))
        board.scan_transcripts(self.conn)
        started = []
        real = board.start_window
        board.start_window = lambda name, cwd, cmd: started.append((name, cwd, cmd))
        try:
            self.assertEqual(board.resume(self.conn, self.SID), "demo")  # from the folder
            self.assertEqual(board.resume(self.conn, self.SID, "sites"), "sites")  # the "called" box wins
            self.assertEqual(board.resume(self.conn, self.SID), "sites")  # and is remembered
            self.assertEqual(board.resume(self.conn, self.SID, "  "), "sites")  # blanks mean "not given"
            with self.assertRaises(ValueError):
                board.resume(self.conn, self.SID, "no spaces")
        finally:
            board.start_window = real
        self.assertEqual([c for _, _, c in started], [f"claude --remote-control {n} --resume {self.SID}" for n in ("demo", "sites", "sites", "sites")])
        self.assertEqual(started[1][1], "/srv/x/code/demo")

    def test_start_project_runs_in_code_root_with_an_opening_message(self):
        started = []
        real_sw, real_ts = board.start_window, board.tmux_sessions
        board.start_window = lambda name, cwd, cmd: started.append((name, cwd, cmd))
        board.tmux_sessions = lambda: {"garden-planner": {}}
        try:
            w = board.start_project("Garden Planner", "stock planning for a florist")
            with self.assertRaises(ValueError):
                board.start_project("   ")
        finally:
            board.start_window, board.tmux_sessions = real_sw, real_ts
        self.assertEqual(w, "garden-planner-2")  # the slug was taken, so the window gets a suffix
        name, cwd, cmd = started[0]
        self.assertEqual(cwd, str(board.CODE_ROOT))
        self.assertTrue(cmd.startswith("claude --remote-control garden-planner-2 '"))
        self.assertIn("New project: Garden Planner.", cmd)
        self.assertIn("stock planning for a florist", cmd)
        self.assertIn(f"{board.CODE_ROOT}/garden-planner,", cmd)
        self.assertNotIn(str(Path.home()), board.code_dirs())

    def test_new_project_prompt_names_the_projects_folder_and_no_template_by_default(self):
        with mock.patch.object(board, "CODE_ROOT", Path("/srv/x/work")), \
                mock.patch.object(board.settings.config, "get", lambda k, d=None: d):
            text = board.new_project_prompt("Garden Planner")
        self.assertIn("/srv/x/work/garden-planner", text)
        self.assertIn("git init", text)
        self.assertNotIn("template", text.lower())
        self.assertNotIn("kit", text)

    def test_missing_projects_root_is_named_in_the_error(self):
        board.CODE_ROOT = Path(self.tmp.name) / "nowhere"
        with self.assertRaises(LookupError) as e:
            board.start_project("Garden")
        self.assertIn("nowhere does not exist", str(e.exception))
        self.assertIn("PROJECTS_DIR", str(e.exception))

    def test_new_project_prompt_uses_the_template_setting(self):
        env = {"NEW_PROJECT_TEMPLATE": "~/templates/CLAUDE.md"}
        with mock.patch.object(board, "CODE_ROOT", Path("/srv/x/work")), \
                mock.patch.object(board.settings.config, "get", lambda k, d=None: env.get(k, d)):
            text = board.new_project_prompt("Garden Planner")
        self.assertIn("with a CLAUDE.md from ~/templates/CLAUDE.md", text)

    def _stub(self, windows, live, pane=""):
        saved = {k: getattr(board, k, None) for k in ("tmux_sessions", "live_sessions", "pane_tail")}
        board.tmux_sessions = lambda: windows
        board.live_sessions = lambda: live
        board.pane_tail = lambda pane_id, lines=12: pane

        def restore():
            for k, v in saved.items():
                if v is None:
                    delattr(board, k)
                else:
                    setattr(board, k, v)

        self.addCleanup(restore)

    def test_recent_projects_orders_by_last_use(self):
        root = Path(self.tmp.name) / "code"
        (root / "a").mkdir(parents=True)
        (root / "b").mkdir()
        real = board.CODE_ROOT
        board.CODE_ROOT = root
        self.addCleanup(setattr, board, "CODE_ROOT", real)
        for sid, cwd, ts in (("s1", f"{root}/b", "2026-11-08T10:00:00Z"), ("s2", f"{root}/b/sub", "2026-11-08T11:00:00Z")):
            self.conn.execute(
                "INSERT INTO transcripts (session_id, path, size, mtime, interactive, data) VALUES (?,?,?,?,?,?)",
                (sid, "/x", 1, 1.0, 1, json.dumps({"cwd": cwd, "last_active": ts})),
            )
        got = board.recent_projects(self.conn)
        self.assertEqual([p["name"] for p in got], ["b", "a"])
        self.assertEqual(got[0]["last_used"], "2026-11-08T11:00:00Z")
        self.assertEqual(got[0]["path"], str(root / "b"))
        self.assertIsNone(got[1]["last_used"])

    def test_running_sessions_lists_windowed_live_sessions_newest_first(self):
        sid3 = "bbbbbbbb-2222-3333-4444-555555555555"
        self.write(self.SID, user("older work", "2026-11-08T09:00:00Z"))
        self.write(self.SID2, user("newer work", "2026-11-08T11:00:00Z"))
        self.write(sid3, user("no window", "2026-11-08T12:00:00Z"))
        windows = {
            "demo": {"name": "demo", "attached": False, "activity": 0, "created": 0, "command": "claude",
                     "path": "/srv/x/code/demo", "claude_pid": 41, "resume_id": None, "pane_id": "%1"},
            "demo-2": {"name": "demo-2", "attached": False, "activity": 0, "created": 0, "command": "claude",
                       "path": "/srv/x/code/demo", "claude_pid": 42, "resume_id": None, "pane_id": "%2"},
        }
        live = {
            self.SID: {"pid": 41, "sessionId": self.SID, "cwd": "/srv/x/code/demo", "bridgeSessionId": "session_A"},
            self.SID2: {"pid": 42, "sessionId": self.SID2, "cwd": "/srv/x/code/demo"},
            sid3: {"pid": 43, "sessionId": sid3, "cwd": "/srv/x/code/demo", "bridgeSessionId": "session_C"},
        }
        self._stub(windows, live)
        got = board.running_sessions(self.conn)
        self.assertEqual([r["window"] for r in got], ["demo-2", "demo"])
        self.assertEqual(got[0], {"window": "demo-2", "title": "newer work", "project": "demo",
                                  "last_active": "2026-11-08T11:00:00Z", "claude_url": None})
        self.assertEqual(got[1]["claude_url"], "https://claude.ai/code/session_A")
        self.assertEqual(got[1]["title"], "older work")

    def test_running_sessions_one_row_per_window(self):
        self.write(self.SID, user("older", "2026-11-08T09:00:00Z"))
        self.write(self.SID2, user("newer", "2026-11-08T11:00:00Z"))
        windows = {"demo": {"name": "demo", "attached": False, "activity": 0, "created": 0, "command": "claude",
                            "path": "/srv/x/code/demo", "claude_pid": None, "resume_id": None, "pane_id": "%9"}}
        live = {  # both fall back to the registry's tmux session name, so both resolve to "demo"
            self.SID: {"pid": 41, "sessionId": self.SID, "cwd": "/srv/x/code/demo", "tmux_session": "demo"},
            self.SID2: {"pid": 42, "sessionId": self.SID2, "cwd": "/srv/x/code/demo", "tmux_session": "demo"},
        }
        self._stub(windows, live)
        got = board.running_sessions(self.conn)
        self.assertEqual([(r["window"], r["title"]) for r in got], [("demo", "newer")])

    def test_pane_tail_returns_last_lines_and_fails_to_empty(self):
        real = board.tmux
        self.addCleanup(setattr, board, "tmux", real)
        out = "\n".join(f"line {i}" for i in range(30)) + "\n\n\n"
        board.tmux = lambda *a, **kw: subprocess.CompletedProcess(a, 0, out, "")
        got = board.pane_tail("%1", 12).splitlines()
        self.assertEqual(got, [f"line {i}" for i in range(18, 30)])
        board.tmux = lambda *a, **kw: subprocess.CompletedProcess(a, 1, "x", "")
        self.assertEqual(board.pane_tail("%1"), "")
        for exc in (OSError(), subprocess.TimeoutExpired("tmux", 5)):
            def boom(*a, _e=exc, **kw):
                raise _e
            board.tmux = boom
            self.assertEqual(board.pane_tail("%1"), "")

    def test_start_status_gone_when_window_missing(self):
        self._stub({}, {})
        got = board.start_status("w", now=1030)
        self.assertEqual(got["state"], "gone")
        self.assertIn("Claude exited", got["reason"])

    def test_start_status_starting_then_stuck_with_pane_text(self):
        self._stub({"w": {"created": 1000, "pane_id": "%1", "claude_pid": None}}, {}, "Do you trust the files in this folder?")
        got = board.start_status("w", now=1030)
        self.assertEqual((got["state"], got["age_seconds"], got["window"]), ("starting", 30, "w"))
        got = board.start_status("w", now=1061)
        self.assertEqual(got["state"], "stuck")
        self.assertEqual(got["reason"], "Do you trust the files in this folder?")

    TRUST_SCREEN = (" Accessing workspace:\n /srv/x/code/new\n Quick safety check: Is this a project you created or one you"
                    " trust?\n ❯ No, exit\n   Yes, I trust this folder\n Enter to confirm · Esc to cancel")

    def _code_root(self, *names):
        root = Path(self.tmp.name) / "code"
        for n in names:
            (root / n).mkdir(parents=True)
        root.mkdir(exist_ok=True)
        real = board.CODE_ROOT
        board.CODE_ROOT = root
        self.addCleanup(setattr, board, "CODE_ROOT", real)
        return root

    def test_start_status_trust_prompt_is_stuck_at_once_with_folder(self):
        root = self._code_root("new")
        self._stub({"w": {"created": 1000, "pane_id": "%1", "claude_pid": None, "path": str(root / "new")}}, {},
                   self.TRUST_SCREEN)
        got = board.start_status("w", now=1005)  # well inside stuck_after: no point making the phone wait
        self.assertEqual(got["state"], "stuck")
        self.assertEqual(got["trust_folder"], str(root / "new"))
        self.assertIn("trust this folder", got["reason"])

    def test_start_status_trust_prompt_outside_code_offers_no_trust(self):
        self._code_root()
        self._stub({"w": {"created": 1000, "pane_id": "%1", "claude_pid": None, "path": "/tmp/elsewhere"}}, {},
                   self.TRUST_SCREEN)
        got = board.start_status("w", now=1005)
        self.assertEqual(got["state"], "stuck")
        self.assertNotIn("trust_folder", got)

    def _trust_tmux(self, screens):
        """Fake tmux for trust(): capture-pane returns the next screen, send-keys is recorded."""
        sent, shown = [], list(screens)
        real = board.tmux
        self.addCleanup(setattr, board, "tmux", real)

        def fake(*a, **kw):
            if a[0] == "send-keys":
                sent.append(a[-1])
                return subprocess.CompletedProcess(a, 0, "", "")
            if a[0] == "capture-pane":
                return subprocess.CompletedProcess(a, 0, shown.pop(0) if len(shown) > 1 else shown[0], "")
            raise AssertionError(a)

        board.tmux = fake
        pause = board.TRUST_KEY_PAUSE
        board.TRUST_KEY_PAUSE = 0
        self.addCleanup(setattr, board, "TRUST_KEY_PAUSE", pause)
        return sent

    def test_trust_moves_to_yes_then_confirms(self):
        root = self._code_root("new")
        saved = board.tmux_sessions
        self.addCleanup(setattr, board, "tmux_sessions", saved)
        board.tmux_sessions = lambda: {"w": {"pane_id": "%1", "path": str(root / "new")}}
        self._no_live()
        yes = self.TRUST_SCREEN.replace("❯ No, exit", "  No, exit").replace("   Yes, I", " ❯ Yes, I")
        sent = self._trust_tmux([self.TRUST_SCREEN, self.TRUST_SCREEN, yes])
        board.trust("w")
        self.assertEqual(sent, ["Down", "Enter"])

    def _no_live(self, live=None):
        saved = board.live_sessions
        self.addCleanup(setattr, board, "live_sessions", saved)
        board.live_sessions = lambda: live or {}

    def test_trust_refuses_once_claude_has_registered(self):
        root = self._code_root("new")
        saved = board.tmux_sessions
        self.addCleanup(setattr, board, "tmux_sessions", saved)
        board.tmux_sessions = lambda: {"w": {"pane_id": "%1", "path": str(root / "new"), "claude_pid": 42}}
        self._no_live({"s": {"pid": 42, "sessionId": "s", "tmux": "w:@1.%1"}})
        sent = self._trust_tmux([self.TRUST_SCREEN])  # stale words on screen must not matter
        with self.assertRaises(RuntimeError):
            board.trust("w")
        self.assertEqual(sent, [])

    def test_start_status_ignores_trust_words_without_the_menu(self):
        self._code_root("new")
        self._stub({"w": {"created": 1000, "pane_id": "%1", "claude_pid": None, "path": "/x"}}, {},
                   "Yes, I trust this folder")
        self.assertEqual(board.start_status("w", now=1005)["state"], "starting")

    def test_trust_refuses_folders_outside_code_and_windows_without_the_prompt(self):
        root = self._code_root("new")
        self._no_live()
        saved = board.tmux_sessions
        self.addCleanup(setattr, board, "tmux_sessions", saved)
        board.tmux_sessions = lambda: {"w": {"pane_id": "%1", "path": "/tmp/elsewhere"}}
        sent = self._trust_tmux([self.TRUST_SCREEN])
        with self.assertRaises(ValueError):
            board.trust("w")
        board.tmux_sessions = lambda: {"w": {"pane_id": "%1", "path": str(root / "new")}}
        sent = self._trust_tmux(["❯ Try \"fix the tests\""])
        with self.assertRaises(RuntimeError):
            board.trust("w")
        self.assertEqual(sent, [])
        board.tmux_sessions = lambda: {}
        with self.assertRaises(LookupError):
            board.trust("w")

    def test_trust_never_confirms_when_yes_is_not_selected(self):
        root = self._code_root("new")
        self._no_live()
        saved = board.tmux_sessions
        self.addCleanup(setattr, board, "tmux_sessions", saved)
        board.tmux_sessions = lambda: {"w": {"pane_id": "%1", "path": str(root / "new")}}
        sent = self._trust_tmux([self.TRUST_SCREEN])  # the cursor never moves off "No, exit"
        with self.assertRaises(RuntimeError):
            board.trust("w")
        self.assertNotIn("Enter", sent)

    def test_start_status_ready_needs_bridge_session(self):
        win = {"w": {"created": 1000, "pane_id": "%1", "claude_pid": 42}}
        reg = {"pid": 42, "sessionId": "sid-1", "name": "w"}
        self._stub(win, {"sid-1": dict(reg)})
        self.assertEqual(board.start_status("w", now=1030)["state"], "starting")
        got = board.start_status("w", now=1061)
        self.assertEqual(got["state"], "stuck")
        self.assertTrue(got["reason"].startswith("Remote Control hasn't connected"))
        self._stub(win, {"sid-1": {**reg, "bridgeSessionId": "session_X"}})
        got = board.start_status("w", now=1030)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["claude_url"], "https://claude.ai/code/session_X")
        self.assertEqual((got["session_id"], got["name"]), ("sid-1", "w"))

    def test_start_status_follows_its_own_window(self):
        win = {
            "demo": {"created": 1000, "pane_id": "%1", "claude_pid": 42},
            "demo-2": {"created": 1000, "pane_id": "%2", "claude_pid": None},
        }
        self._stub(win, {"sid-1": {"pid": 42, "sessionId": "sid-1", "bridgeSessionId": "session_X"}})
        self.assertEqual(board.start_status("demo-2", now=1010)["state"], "starting")
        self.assertEqual(board.start_status("demo", now=1010)["state"], "ready")

    def test_start_status_rejects_bad_names(self):
        with self.assertRaises(ValueError):
            board.start_status("a b")

    def test_claude_command_names_the_remote_control_session(self):
        self.assertEqual(board.claude_command("demo"), "claude --remote-control demo")
        self.assertEqual(board.claude_command("demo", "--resume", "abc"), "claude --remote-control demo --resume abc")
        self.assertTrue(board.claude_command("w", "it's").endswith(shlex.quote("it's")))

    def test_start_new_passes_the_first_message(self):
        started = []
        real_sw, real_ts = board.start_window, board.tmux_sessions
        board.start_window = lambda name, cwd, cmd: started.append((name, cwd, cmd))
        board.tmux_sessions = lambda: {}
        try:
            w = board.start_new(str(board.CODE_ROOT), None, "fix the footer")
            w2 = board.start_new(str(board.CODE_ROOT))
        finally:
            board.start_window, board.tmux_sessions = real_sw, real_ts
        self.assertEqual(started[0][2], board.claude_command(w, "fix the footer"))
        self.assertEqual(started[1][2], f"claude --remote-control {w2}")

    def test_first_message_is_never_a_flag(self):
        started = []
        self.addCleanup(setattr, board, "start_window", board.start_window)
        board.start_window = lambda name, cwd, cmd: started.append(cmd)
        board.start_new(str(board.CODE_ROOT), "w", "--help me")
        self.assertEqual(shlex.split(started[0])[-1], " --help me")

    def test_start_window_execs_the_command_so_the_window_ends_with_it(self):
        calls = []
        real = board.tmux
        board.tmux = lambda *a, **k: calls.append((a, k)) or type("R", (), {"returncode": 0, "stderr": ""})()
        try:
            board.start_window("w", str(Path.home()), "claude --resume x")
        finally:
            board.tmux = real
        args, kwargs = calls[0]
        self.assertEqual(args[-1], "bash -lc 'exec claude --resume x'")
        self.assertNotIn("exec bash", args[-1])
        # A tmux server started by the board must live in its own scope, not the board's cgroup, or restarting the
        # board kills every session (incident 2026-11-08).
        self.assertTrue(kwargs.get("own_scope"))

    def test_own_scope_runs_tmux_through_systemd_run(self):
        calls = []
        real_run, real_which = board.subprocess.run, board.shutil.which
        board.subprocess.run = lambda cmd, **k: calls.append(cmd)
        board.shutil.which = lambda name: "/usr/bin/systemd-run"
        try:
            board.tmux("new-session", "-d", own_scope=True)
            board.tmux("list-sessions")
        finally:
            board.subprocess.run, board.shutil.which = real_run, real_which
        self.assertEqual(calls[0][:4], ["systemd-run", "--user", "--scope", "--quiet"])
        self.assertEqual(calls[0][-3:], [*board.TMUX, "new-session", "-d"])
        self.assertEqual(calls[1], [*board.TMUX, "list-sessions"])

    def test_names(self):
        self.assertEqual(board.window_name_for(str(Path.home())), "home")
        self.assertEqual(board.window_name_for("/srv/x/code/My Site"), "my-site")
        self.assertEqual(board.slug("Harbour Sound Library!!"), "harbour-sound-library")
        self.assertEqual(board.free_name("music", {"music": {}, "music-2": {}}), "music-3")
        self.assertEqual(board.free_name("bad name!", {}), "bad-name")
        with self.assertRaises(ValueError):
            board.close_window("rm -rf")
        with self.assertRaises(ValueError):
            board.start_new(str(Path.home()), "bad name!")


class AppTests(unittest.TestCase):
    """The HTTP layer: Basic auth on every page, strict Origin check on every POST."""

    @classmethod
    def setUpClass(cls):
        os.environ.update({"SITES_YAML": "/nonexistent/sites.yaml", "SERVICES_MD": "/nonexistent/SERVICES.md",
                           "BOARD_PASS": "pw", "BOARD_USER": "u", "DB_PATH": ":memory:", "BIND_ADDR": "127.0.0.1", "PHONE_TOKEN": "ptok", "RATE_LIMIT_BURST": "1000",
                           "NTFY_SESSIONS_URL": "", "NOTIFY_PUSH": "1"})
        cls.tmp = tempfile.TemporaryDirectory()
        board.CLAUDE_DIR = Path(cls.tmp.name)
        (board.CLAUDE_DIR / "projects").mkdir()
        (board.CLAUDE_DIR / "sessions").mkdir()
        cls.paste_dir = Path(cls.tmp.name) / "uploads"
        os.environ["PASTE_DIR"] = str(cls.paste_dir)
        board.TMUX = ["false"]
        import app as application  # noqa: E402

        application.PASTE_DIR = cls.paste_dir  # in case another test module imported app first

        from svc import web

        cls.server = web.serve_in_thread(application.app)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.tmp.cleanup()

    def req(self, path, method="GET", data=None, auth=("u", "pw"), headers=None, bearer=None):
        import base64
        import urllib.error
        import urllib.request

        h = dict(headers or {})
        if auth:
            h["Authorization"] = "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
        if bearer:
            h["Authorization"] = "Bearer " + bearer
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None

        r = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.build_opener(NoRedirect).open(r) as resp:
                self.last_body = resp.read()
                return resp.status, resp.headers
        except urllib.error.HTTPError as e:
            self.last_body = e.read()
            return e.code, e.headers

    @unittest.skipUnless(board.others(), "no Gemini and Local files in this copy")
    def test_start_with_a_provider(self):
        tmp = Path(self.tmp.name) / "provcode"
        (tmp / "demo").mkdir(parents=True, exist_ok=True)
        calls = []
        self.stub(CODE_ROOT=tmp, start_other=lambda *a: calls.append(("other", *a)) or "gemini--demo",
                  start_new=lambda *a: calls.append(("claude", *a)) or "demo")
        demo = str((tmp / "demo").resolve())
        self.assertEqual(self.post_json("/api/start", {"project": demo, "provider": "gemini", "message": "hi"}), (200, {"window": "gemini--demo"}))
        self.post_json("/api/start", {"project": demo, "provider": "claude"})
        self.post_json("/api/start", {"project": demo})
        self.assertEqual(calls, [("other", "gemini", demo, "hi"), ("claude", demo, None, ""), ("claude", demo, None, "")])
        status, body = self.post_json("/api/start", {"new_name": "x", "provider": "gemini"})
        self.assertEqual(status, 400)
        status, body = self.post_json("/api/start", {"project": "/etc", "provider": "local"})
        self.assertEqual((status, len(calls)), (400, 3))

    @unittest.skipUnless(board.others(), "no Gemini and Local files in this copy")
    def test_other_resume_route(self):
        body = {"provider": "gemini", "session": "ses_abcdefgh12", "cwd": "/tmp"}
        self.assertEqual(self.post_json("/api/other/resume", body)[0], 404)  # OpenCode never listed it
        self.stub(resume_other=lambda p, s, c: "gemini--demo")
        self.assertEqual(self.post_json("/api/other/resume", body), (200, {"window": "gemini--demo"}))
        self.assertEqual(self.post_json("/api/other/resume", {**body, "cwd": ""})[0], 400)  # cwd required

    @unittest.skipUnless(board.others(), "no Gemini and Local files in this copy")
    def test_other_resume_route_auth_and_origin(self):
        body = json.dumps({"provider": "gemini", "session": "ses_abcdefgh12", "cwd": "/tmp"}).encode()
        calls = []
        self.stub(resume_other=lambda p, s, c: calls.append(s) or "gemini--demo")
        self.assertEqual(self.req("/api/other/resume", "POST", body, auth=None, headers={"Origin": self.base})[0], 401)
        self.assertEqual(self.req("/api/other/resume", "POST", body, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(calls, [])

    @unittest.skipUnless(board.others(), "no Gemini and Local files in this copy")
    def test_continue_route(self):
        path, calls = f"/api/workspace/{self.WSID}/continue", []

        def fake(conn, sid, provider, end_live, alongside=False):
            calls.append((sid, provider, end_live, alongside))
            if sid == self.WSID and not end_live and not alongside and provider == "local":
                raise board.others().LiveSession("live")
            if provider == "none":
                raise LookupError("unknown session")
            return "gemini--demo"

        self.stub(continue_with=fake)
        body = json.dumps({"provider": "gemini", "end": False}).encode()
        origin = {"Origin": self.base}
        self.assertEqual(self.req(path, "POST", body, auth=None, headers=origin)[0], 401)
        self.assertEqual(self.req(path, "POST", body, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(calls, [])
        self.assertEqual(self.req(path, "POST", body, headers=origin)[0], 200)
        self.assertEqual(json.loads(self.last_body), {"window": "gemini--demo"})
        self.assertEqual(calls[-1], (self.WSID, "gemini", False, False))
        self.req(path, "POST", json.dumps({"provider": "local", "end": False}).encode(), headers=origin)
        self.assertEqual(self.last_body and json.loads(self.last_body), {"error": "live"})
        self.assertEqual(self.req(path, "POST", json.dumps({"provider": "local", "end": False}).encode(), headers=origin)[0], 409)
        self.assertEqual(self.req(path, "POST", json.dumps({"provider": "local", "end": False, "alongside": True}).encode(), headers=origin)[0], 200)
        self.assertEqual(calls[-1], (self.WSID, "local", False, True))
        self.assertEqual(self.req(path, "POST", json.dumps({"provider": "none", "end": False}).encode(), headers=origin)[0], 404)
        for bad in (b"[]", b"nope", b'{"provider": 5}'):
            self.assertEqual(self.req(path, "POST", bad, headers=origin)[0], 400)

    @unittest.skipUnless(board.others(), "no Gemini and Local files in this copy")
    def test_api_providers(self):
        tmp = Path(self.tmp.name) / "provcode2"
        for n in ("demo", "garden"):
            (tmp / n).mkdir(parents=True, exist_ok=True)
        self.stub(CODE_ROOT=tmp)
        env = mock.patch.dict(os.environ, {"GEMINI_BLOCKED": "garden"})
        env.start()
        self.addCleanup(env.stop)
        import providers

        old = providers.available
        self.addCleanup(setattr, providers, "available", old)
        providers.available = lambda p, timeout=2.0: "The gaming PC is off" if p == "local" else None
        self.assertEqual(self.req("/api/providers", auth=None)[0], 401)
        self.assertEqual(self.req("/api/providers")[0], 200)
        self.assertEqual(json.loads(self.last_body), {"providers": [
            {"key": "gemini", "label": "Gemini", "reason": None, "blocked": [str(tmp / "garden")]},
            {"key": "local", "label": "Local model", "reason": "The gaming PC is off", "blocked": []}]})

    def post_json(self, path, obj, origin=True):
        host = self.base.split("//")[1]
        h = {"Content-Type": "application/json"}
        if origin:
            h["Origin"] = f"http://{host}"
        status, _ = self.req(path, "POST", json.dumps(obj).encode(), auth=None, headers=h, bearer="ptok")
        return status, json.loads(self.last_body or b"{}")

    def stub(self, **fns):
        """Swap names on board, or on others.py for the names that live there."""
        for k, v in fns.items():
            target = board if hasattr(board, k) else board.others()
            old = getattr(target, k)
            setattr(target, k, v)
            self.addCleanup(setattr, target, k, old)

    # --- workspace ---
    WSID = "77777777-2222-3333-4444-555555555555"

    def write_session(self, sid, title="Board work", cwd="/srv/x/code/demo"):
        d = board.CLAUDE_DIR / "projects" / "-home-x-code-demo"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{sid}.jsonl"
        p.write_text(user("hello", "2026-10-01T10:00:00Z", cwd=cwd) + line(type="ai-title", aiTitle=title))
        self.addCleanup(p.unlink)

    def test_board_moved(self):
        self.assertEqual(self.req("/board?view=live")[0], 200)
        self.assertIn(b'id="live"', self.last_body)
        status, headers = self.req("/?view=ended")
        self.assertEqual((status, headers["Location"]), (303, "/board?view=ended"))
        self.assertEqual(self.req("/")[0], 200)

    @unittest.skipUnless((Path(__file__).resolve().parents[1] / "laptop").is_dir(), "no laptop scripts in this copy")
    def test_konsole_links_while_the_laptop_scripts_are_here(self):
        self.req("/board")
        self.assertIn(b"laptop/install.sh", self.last_body)
        self.req("/")
        self.assertIn(b'data-konsole="1"', self.last_body)

    def test_board_hostname_names_the_header(self):
        with mock.patch.dict(os.environ, {"BOARD_HOSTNAME": "workbench"}):
            self.assertEqual(board.hostname(), "workbench")
            self.req("/board")
            self.assertIn(b"workbench", self.last_body)
        with mock.patch.dict(os.environ, {"BOARD_HOSTNAME": ""}):
            self.assertNotIn(board.hostname(), ("", "workbench"))  # blank = the computer's own name

    def test_window_name_never_reaches_inline_script(self):
        """Security review 2026-12-20: any tmux session is listed, and an inline confirm('...') decodes &#39; back to '."""
        bad = "x');alert(1);('"
        w = {"name": bad, "attached": False, "activity": 1, "created": 1, "command": "sleep", "path": "/srv/x",
             "claude_pid": None, "resume_id": None, "pane_id": "%9", "pane_pid": 0, "provider": None, "cmdline": []}
        with mock.patch.object(board, "tmux_sessions", lambda: {bad: w}):
            self.req("/board")
        body = self.last_body.decode()
        self.assertIn("x&#39;);alert(1)", body)  # shown, escaped
        for attr in body.split("onsubmit=")[1:]:
            self.assertNotIn("alert(1)", attr.split(">", 1)[0])

    def test_board_forms_return_to_board(self):
        self.write_session(self.WSID)
        self.req("/board")
        self.assertNotIn(b'"/?view=', self.last_body)
        self.assertIn(b'value="/board?view=', self.last_body)

    def test_api_workspace(self):
        self.write_session(self.WSID)
        self.assertEqual(self.req("/api/workspace", auth=None)[0], 401)
        self.assertEqual(self.req("/api/workspace")[0], 200)
        body = json.loads(self.last_body)
        self.assertEqual(set(body), {"needs", "projects", "limits"})
        ids = [s["id"] for p in body["projects"] for s in p["sessions"]]
        self.assertIn(self.WSID, ids)

    def test_workspace_page_and_static(self):
        self.req("/")
        for marker in (b'id="sidebar"', b'id="stage"'):
            self.assertIn(marker, self.last_body)
        self.assertIn(b'name="provider" value="claude" checked', self.last_body)
        for p in (b"gemini", b"local") if board.others() else ():
            self.assertIn(b'name="provider" value="' + p + b'" disabled', self.last_body)  # until /api/providers answers
        self.assertEqual(self.req("/static/workspace.js", auth=None)[0], 401)
        status, headers = self.req("/static/workspace.js")
        self.assertEqual((status, headers["Content-Type"]), (200, "text/javascript; charset=utf-8"))
        self.assertEqual(self.req("/static/workspace.css")[1]["Content-Type"], "text/css; charset=utf-8")
        for bad in ("/static/../app.py", "/static/%2e%2e%2fapp.py", "/static/other"):
            self.assertEqual(self.req(bad)[0], 404)

    def test_panel_page_and_static(self):
        self.req("/")
        for marker in (b'id="panel"', b'id="panel-open"', b'id="tab-preview"', b'id="tab-diff"', b"/static/panel.js", b"/static/panel.css"):
            self.assertIn(marker, self.last_body)
        for name, ctype in (("panel.js", "text/javascript; charset=utf-8"), ("panel.css", "text/css; charset=utf-8")):
            self.assertEqual(self.req("/static/" + name, auth=None)[0], 401)
            status, headers = self.req("/static/" + name)
            self.assertEqual((status, headers["Content-Type"]), (200, ctype))

    def test_api_workspace_session(self):
        self.write_session(self.WSID, title="One session")
        self.assertEqual(self.req(f"/api/workspace/{self.WSID}", auth=None)[0], 401)
        self.assertEqual(self.req(f"/api/workspace/{self.WSID}")[0], 200)
        body = json.loads(self.last_body)
        self.assertEqual(body["title"], "One session")
        self.assertIn("cost", body["usage"])
        for bad in ("nonsense", "00000000-0000-0000-0000-000000000000"):
            self.assertEqual(self.req(f"/api/workspace/{bad}")[0], 404)

    # --- sending a prompt from the workspace ---
    # --- side panel files ---

    FILE_CSP = {
        "image": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'",
        "html": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; frame-ancestors 'self'",
        "markdown": "sandbox allow-popups allow-popups-to-escape-sandbox; default-src 'none'; style-src 'unsafe-inline'; "
                    "img-src data:; frame-ancestors 'self'",
        "pdf": "sandbox; frame-ancestors 'self'",
    }

    def shown_files(self, **files):
        """A session that read each file; returns {key: path}. A value of None leaves the file off the disk."""
        import shown

        root = Path(tempfile.mkdtemp(dir=self.tmp.name)).resolve()
        old = shown.ROOTS
        shown.ROOTS = [root]
        self.addCleanup(setattr, shown, "ROOTS", old)
        shown.forget()
        self.write_session(self.WSID)
        out, lines = {}, ""
        for n, (name, data) in enumerate(files.items()):
            path = root / name
            if data is not None:
                path.write_bytes(data)
            out[name] = str(path)
            lines += line(type="assistant", timestamp="2026-10-01T10:00:00Z", cwd="/", message={"role": "assistant", "content": [
                {"type": "tool_use", "id": f"t{n}", "name": "Read", "input": {"file_path": str(path)}}]})
            lines += line(type="user", timestamp="2026-10-01T10:00:01Z", message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"t{n}", "content": "ok"}]})
        with (board.CLAUDE_DIR / "projects" / "-home-x-code-demo" / f"{self.WSID}.jsonl").open("a") as fh:
            fh.write(lines)
        return out

    def file_url(self, path, **more):
        from urllib.parse import quote

        return f"/s/{self.WSID}/file?p={quote(path, safe='')}" + "".join(f"&{k}={v}" for k, v in more.items())

    def test_file_route(self):
        f = self.shown_files(**{"a.png": b"png", "gone.md": None, "big.png": b"", "fake.pdf": b"no", "x.py": b"code"})
        os.truncate(f["big.png"], 20 * 1024 * 1024 + 1)
        self.assertEqual(self.req(self.file_url(f["a.png"]), auth=None)[0], 401)
        self.assertEqual(self.req(self.file_url(f["a.png"]), auth=None, bearer="ptok")[0], 401)
        self.assertEqual(self.req(self.file_url(f["a.png"]))[0], 200)
        self.assertEqual(self.last_body, b"png")
        said = set()
        for url in (self.file_url("/etc/hostname"), self.file_url("/etc/x.md"), self.file_url(f["x.py"]), self.file_url(f["a.png"] + "x"),
                    f"/s/{self.WSID}/file", self.file_url(f["a.png"]).replace(self.WSID, "nonsense")):
            self.assertEqual(self.req(url)[0], 404, url)
            said.add(self.last_body)
        self.assertEqual(len(said), 1)
        self.assertEqual(self.req(self.file_url(f["gone.md"]))[0], 410)
        self.assertEqual(self.last_body, b"That file is no longer on disk.")
        self.assertEqual(self.req(self.file_url(f["big.png"]))[0], 413)
        self.assertEqual(self.req(self.file_url(f["fake.pdf"]))[0], 415)

    def test_file_headers(self):
        f = self.shown_files(**{"a.svg": b"<svg/>", "a.html": b"<p>", "a.md": b"# T", "a.pdf": b"%PDF-1.7", "a.jpg": b"j"})
        for name, kind, ctype in (("a.svg", "image", "image/svg+xml"), ("a.jpg", "image", "image/jpeg"), ("a.html", "html", "text/html; charset=utf-8"),
                                  ("a.md", "markdown", "text/html; charset=utf-8"), ("a.pdf", "pdf", "application/pdf")):
            status, headers = self.req(self.file_url(f[name]))
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Security-Policy"], self.FILE_CSP[kind])
            self.assertEqual(headers["Content-Type"], ctype)
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(self.req(self.file_url(f[name], v=1))[1]["Cache-Control"], "private, max-age=86400")

    def test_preview_route_only_known_urls(self):
        import http.server
        import threading
        from urllib.parse import quote

        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header("X-Frame-Options", "DENY")
                self.end_headers()

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        at = f"http://127.0.0.1:{server.server_address[1]}"
        row = {"id": self.WSID, "previews": [{"url": at + "/ok", "label": "x", "loopback": False}, {"url": at + "/loop", "label": "y", "loopback": True}]}
        self.stub(board=lambda *a, **k: {"live": [row], "ended": [], "hidden": []})
        route = f"/api/workspace/{self.WSID}/preview?url="
        for url in (at + "/other", at + "/loop", "", "file:///etc/hostname"):
            self.assertEqual(self.req(route + quote(url, safe=""))[0], 404, url)
        self.assertEqual(self.req(route.replace(self.WSID, "nonsense") + quote(at + "/ok", safe=""))[0], 404)
        self.assertEqual(self.req(route + quote(at + "/ok", safe=""), auth=None)[0], 401)
        self.assertEqual(hits, [])
        self.assertEqual(self.req(route + quote(at + "/ok", safe=""))[0], 200)
        self.assertEqual(json.loads(self.last_body), {"refused": "This page does not allow being shown here."})
        self.assertEqual(hits, ["/ok"])

    def test_diff_embed(self):
        self.write_session(self.WSID)
        url = f"/s/{self.WSID}/diff"
        self.req(url)
        for marker in (b"<nav", b"<footer", b'class="plate"'):
            self.assertIn(marker, self.last_body)
        self.assertIn(b'<html lang="en" data-theme="light">', self.last_body)
        self.req(url + "?theme=dark")  # only the panel chooses a theme
        self.assertIn(b'data-theme="light"', self.last_body)
        self.req(url + "?embed=1&theme=dark")
        for marker in (b"<nav", b"<footer", b'class="plate"'):
            self.assertNotIn(marker, self.last_body)
        self.assertIn(b'data-theme="dark"', self.last_body)
        self.req(url + "?embed=1&theme=light")
        self.assertIn(b'data-theme="light"', self.last_body)

    def test_file_errors_are_not_cached(self):
        f = self.shown_files(**{"gone.md": None})
        self.assertEqual(self.req(self.file_url(f["gone.md"], v=1))[1]["Cache-Control"], "no-store")

    def test_markdown_page(self):
        f = self.shown_files(**{"a.md": "# Títle\n<b>x</b>".encode()})
        self.req(self.file_url(f["a.md"]))
        page = self.last_body.decode()
        self.assertIn("<h1>Títle</h1>", page)
        self.assertIn("&lt;b&gt;", page)
        self.assertIn('data-theme="dark"', page)
        self.req(self.file_url(f["a.md"], theme="light"))
        self.assertIn(b'data-theme="light"', self.last_body)
        self.req(self.file_url(f["a.md"], theme="%22%3E"))
        self.assertIn(b'data-theme="dark"', self.last_body)

    def test_file_name_with_odd_characters(self):
        f = self.shown_files(**{"a b#1 50%&c.md": b"odd one", "a+b é.md": b"plus"})
        for name, text in (("a b#1 50%&c.md", b"odd one"), ("a+b é.md", b"plus")):
            self.assertEqual(self.req(self.file_url(f[name]))[0], 200)
            self.assertIn(text, self.last_body)

    def test_shown_route(self):
        f = self.shown_files(**{"a.png": b"png"})
        url = f"/api/workspace/{self.WSID}/shown"
        self.assertEqual(self.req(url, auth=None)[0], 401)
        self.assertEqual(self.req(url, auth=None, bearer="ptok")[0], 401)
        self.assertEqual(self.req(url)[0], 200)
        self.assertEqual([i["path"] for i in json.loads(self.last_body)["items"]], [f["a.png"]])
        self.assertEqual(self.req("/api/workspace/nonsense/shown")[0], 404)
        self.assertIn("error", json.loads(self.last_body))

    def prompt_setup(self, status="idle", event=None, window=True):
        """One live session in window `w`; returns the list every tmux call is recorded in."""
        calls = []
        reg = {"sessionId": self.WSID, "pid": 4242, "status": status, "statusUpdatedAt": 1000, "kind": "interactive"}
        win = {"name": "w", "pane_id": "%7", "claude_pid": 4242, "resume_id": None, "created": 1}
        def fake(*args, stdin=None, **kw):
            if args[0] == "display-message":
                return subprocess.CompletedProcess(args, 0, "0\n", "")
            calls.append((args, stdin))
            return subprocess.CompletedProcess(args, 0, "", "")
        self.stub(tmux=fake, live_sessions=lambda: {self.WSID: reg} if status else {},
                  tmux_sessions=lambda: {"w": win} if window else {}, TRUST_KEY_PAUSE=0)
        self.conn = db.connect(":memory:")
        db.migrate(self.conn, ROOT / "migrations")
        if event:
            self.conn.execute("INSERT INTO hook_events(session_id, event, kind, at) VALUES (?,?,?,?)", (self.WSID, "Notification", event, 5000))
        return calls

    def test_send_prompt_pastes_then_enters(self):
        calls = self.prompt_setup()
        board.send_prompt(self.conn, self.WSID, "one\ntwo")
        (load, text), (paste, _), (enter, _) = calls
        self.assertEqual((load[0], text), ("load-buffer", "one\ntwo"))
        self.assertEqual(load[-1], "-")
        buf = load[load.index("-b") + 1]
        self.assertEqual(paste, ("paste-buffer", "-p", "-d", "-b", buf, "-t", "%7"))
        self.assertEqual(enter, ("send-keys", "-t", "%7", "Enter"))
        board.send_prompt(self.conn, self.WSID, "again")
        self.assertNotEqual(calls[3][0][calls[3][0].index("-b") + 1], buf)

    def test_send_prompt_works_while_busy(self):
        self.assertEqual(len(self.prompt_setup(status="busy") or []), 0)
        board.send_prompt(self.conn, self.WSID, "queue this")

    def test_send_prompt_refuses(self):
        for kw, text in [({"status": "waiting"}, "x"), ({"event": "permission_prompt"}, "x"), ({"status": None}, "x"),
                         ({"window": False}, "x"), ({}, "  \n "), ({}, "x" * 100_001)]:
            calls = self.prompt_setup(**kw)
            with self.assertRaises(ValueError, msg=str(kw)):
                board.send_prompt(self.conn, self.WSID, text)
            self.assertEqual(calls, [])

    def test_send_prompt_strips_controls(self):
        calls = self.prompt_setup()
        board.send_prompt(self.conn, self.WSID, "a\x1b[201~\x03b\r\nc\td\x9be\x7f")
        self.assertEqual(calls[0][1], "a[201~b\nc\tde")

    def test_send_prompt_refuses_a_pane_claude_is_not_in(self):
        """tmux_sessions keeps the first pane of a window, and window_of can match by name alone: that pane may be bash."""
        calls = self.prompt_setup()
        self.stub(tmux_sessions=lambda: {"w": {"name": "w", "pane_id": "%1", "claude_pid": None, "resume_id": None, "created": 1}},
                  window_of=lambda reg, windows: "w")
        with self.assertRaises(ValueError):
            board.send_prompt(self.conn, self.WSID, "rm -rf x")
        self.assertEqual(calls, [])

    def test_send_prompt_holds_enter_when_a_question_appears(self):
        calls = self.prompt_setup(status="busy")
        states = iter(["busy", "waiting"])
        self.stub(live_sessions=lambda: {self.WSID: {"sessionId": self.WSID, "pid": 4242, "status": next(states), "statusUpdatedAt": 1000}})
        with self.assertRaisesRegex(ValueError, "Enter was not sent"):
            board.send_prompt(self.conn, self.WSID, "hello")
        self.assertNotIn("Enter", [a for args, _ in calls for a in args])

    def test_send_prompt_leaves_scrollback_first(self):
        """With the window scrolled back (tmux copy mode) Enter would go to tmux, not to Claude."""
        calls = self.prompt_setup()
        fake = board.tmux
        self.stub(tmux=lambda *a, **k: subprocess.CompletedProcess(a, 0, "1\n", "") if a[0] == "display-message" else fake(*a, **k))
        board.send_prompt(self.conn, self.WSID, "x")
        self.assertEqual([c[0][0] for c in calls], ["send-keys", "load-buffer", "paste-buffer", "send-keys"])
        self.assertEqual(calls[0][0], ("send-keys", "-t", "%7", "-X", "cancel"))

    def test_send_prompt_reports_a_failed_paste(self):
        self.prompt_setup()
        sent = []
        def fake(*args, stdin=None, **kw):
            sent.append(args[0])
            return subprocess.CompletedProcess(args, 1 if args[0] == "paste-buffer" else 0, "", "no pane")
        self.stub(tmux=fake)
        with self.assertRaises(ValueError):
            board.send_prompt(self.conn, self.WSID, "x")
        self.assertNotIn("send-keys", sent)

    def test_prompt_route_auth(self):
        path, sent = f"/api/workspace/{self.WSID}/prompt", []
        self.stub(send_prompt=lambda conn, sid, text: sent.append((sid, text)))
        body = json.dumps({"text": "hi"}).encode()
        origin = {"Origin": self.base}
        self.assertEqual(self.req(path, "POST", body, auth=None, headers=origin)[0], 401)
        self.assertEqual(self.req(path, "POST", body, auth=None, headers=origin, bearer="ptok")[0], 401)
        self.assertEqual(self.req(path, "POST", body, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(sent, [])
        self.assertEqual(self.req(path, "POST", body, headers=origin)[0], 200)
        self.assertEqual(sent, [(self.WSID, "hi")])
        for bad in (b"nope", b"[]", b'{"text": 5}'):
            self.assertEqual(self.req(path, "POST", bad, headers=origin)[0], 400)

    # --- paste an image ---
    PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    def paste_post(self, data, origin="self"):
        host = self.base.split("//")[1]
        h = {"Content-Type": "application/octet-stream"}
        if origin == "self":
            h["Origin"] = f"http://{host}"
        elif origin:
            h["Origin"] = origin
        status, _ = self.req("/api/paste", "POST", data, headers=h)
        try:
            return status, json.loads(self.last_body or b"{}")
        except ValueError:
            return status, {}

    def paste_files(self):
        return sorted(self.paste_dir.iterdir()) if self.paste_dir.exists() else []

    def test_paste_page_needs_auth(self):
        self.assertEqual(self.req("/paste", auth=None)[0], 401)
        status, _ = self.req("/paste")
        self.assertEqual(status, 200)
        self.assertIn(b"Paste", self.last_body)

    def test_paste_upload_saves_and_lists(self):
        status, body = self.paste_post(self.PNG)
        self.assertEqual(status, 200, body)
        path = Path(body["path"])
        self.assertEqual(path.parent, self.paste_dir)
        self.assertEqual(path.name, body["name"])
        self.assertEqual(path.read_bytes(), self.PNG)
        self.req("/paste")
        self.assertIn(body["name"].encode(), self.last_body)
        status, headers = self.req(f"/paste/img/{body['name']}")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(self.last_body, self.PNG)
        self.assertEqual(self.req(f"/paste/img/{body['name']}", auth=None)[0], 401)

    def test_paste_rejects(self):
        import paste as paste_mod
        before = self.paste_files()
        self.assertEqual(self.paste_post(self.PNG, origin=None)[0], 403)
        self.assertEqual(self.paste_post(self.PNG, origin="http://evil.example")[0], 403)
        self.assertEqual(self.paste_post(b"")[0], 400)
        self.assertEqual(self.paste_post(b"<svg></svg>")[0], 415)
        try:  # over the server's body limit: 413 before the body is read, so the sender may see the socket close first
            status, _ = self.paste_post(self.PNG + b"\x00" * paste_mod.MAX_BYTES)
        except OSError:
            status = 413
        self.assertEqual(status, 413)
        self.assertEqual(self.paste_files(), before)

    def test_paste_img_bad_names(self):
        self.paste_dir.mkdir(exist_ok=True)
        (self.paste_dir / "notes.txt").write_bytes(b"secret")
        self.addCleanup((self.paste_dir / "notes.txt").unlink)
        for path in ("/paste/img/..%2Fx.png", "/paste/img/notes.txt", "/paste/img/2026-01-01-000000.png",
                     "/paste/img/..%2F..%2Fetc%2Fpasswd"):
            self.assertEqual(self.req(path)[0], 404, path)

    # --- hook events and the waiting state ---
    def _live_reg(self, sid, status="idle", updated=1000):
        import os as _os
        reg = board.CLAUDE_DIR / "sessions" / f"{sid}.json"
        reg.write_text(json.dumps({"pid": _os.getpid(), "sessionId": sid, "cwd": "/tmp", "procStart": board.proc_start(_os.getpid()),
                                   "status": status, "statusUpdatedAt": updated, "updatedAt": updated, "startedAt": 1}))
        self.addCleanup(reg.unlink)

    def hook(self, obj, **kw):
        host = self.base.split("//")[1]
        h = {"Content-Type": "application/json", "Origin": f"http://{host}"}
        status, _ = self.req("/api/hook", "POST", json.dumps(obj).encode(), headers=h, **kw)
        return status, json.loads(self.last_body or b"{}")

    def test_hook_route_needs_auth_and_origin(self):
        body = json.dumps({"event": "Notification", "session_id": "x"}).encode()
        self.assertEqual(self.req("/api/hook", "POST", body, auth=None, headers={"Origin": f"http://{self.base.split('//')[1]}"})[0], 401)
        self.assertEqual(self.req("/api/hook", "POST", body)[0], 403)
        self.assertEqual(self.req("/api/hook", "POST", body, auth=None, bearer="ptok",
                                  headers={"Origin": f"http://{self.base.split('//')[1]}"})[0], 401)
        self.assertEqual(self.hook({"event": "Notification"})[0], 400)

    def test_unknown_session_ignored(self):
        import app as application
        status, out = self.hook({"event": "Notification", "kind": "permission_prompt", "session_id": "nope", "message": "m"})
        self.assertEqual((status, out), (200, {"ok": True, "ignored": "unknown session"}))
        self.assertNotIn("nope", application.waiting.rows(application.conn))

    def test_session_registered_after_first_post_is_stored_on_retry(self):
        import app as application
        ev = {"event": "Notification", "kind": "permission_prompt", "session_id": "live-late", "message": "m"}
        self.assertEqual(self.hook(ev), (200, {"ok": True, "ignored": "unknown session"}))
        self.assertEqual(application.waiting.rows(application.conn).get("live-late"), None)
        self._live_reg("live-late")
        self.assertEqual(self.hook(ev), (200, {"ok": True}))
        self.assertIn("live-late", application.waiting.rows(application.conn))

    def test_waiting_api_shape_and_board_row(self):
        self._live_reg("live-w1")
        self.assertEqual(self.hook({"event": "Notification", "kind": "permission_prompt", "session_id": "live-w1", "message": "ok?"}),
                         (200, {"ok": True}))
        self.assertEqual(self.req("/api/waiting")[0], 200)
        self.assertEqual(json.loads(self.last_body)["live-w1"], "permission")
        self.req("/board")
        self.assertIn("needs you: permission", self.last_body.decode())
        self.assertIn('data-sid="live-w1"', self.last_body.decode())
        self.hook({"event": "UserPromptSubmit", "session_id": "live-w1"})
        self.req("/api/waiting")
        self.assertEqual(json.loads(self.last_body)["live-w1"], "idle")

    def test_registry_status_waiting_shows_needs_you(self):
        self._live_reg("live-w2", status="waiting")
        self.req("/api/waiting")
        self.assertEqual(json.loads(self.last_body)["live-w2"], "waiting")
        self.req("/board")
        html = self.last_body.decode()
        self.assertIn("needs you", html)
        self.assertIn('class="lamp needs"', html)

    def test_one_push_per_spell_through_hook_route(self):
        import http.server
        import threading as th

        import app as application

        got = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                got.append(self.headers.get("Title"))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        th.Thread(target=stub.serve_forever, daemon=True).start()
        self.addCleanup(stub.server_close)
        self.addCleanup(stub.shutdown)
        self.stub(tmux_sessions=lambda: {})
        old = application.NTFY_SESSIONS_URL
        application.NTFY_SESSIONS_URL = f"http://127.0.0.1:{stub.server_address[1]}/t"
        self.addCleanup(setattr, application, "NTFY_SESSIONS_URL", old)
        threads = []
        real = th.Thread

        class Tracking(real):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                threads.append(self)

        application.threading.Thread = Tracking
        self.addCleanup(setattr, application.threading, "Thread", real)
        self._live_reg("live-push", status="waiting")
        self.hook({"event": "Notification", "kind": "idle_prompt", "session_id": "live-push", "message": "a"})
        for t in list(threads):
            t.join(5)
        self.hook({"event": "Notification", "kind": "permission_prompt", "session_id": "live-push", "message": "b"})
        for t in list(threads):
            t.join(5)
        self.assertEqual(len(got), 1)

    def test_push_skipped_when_registry_went_busy(self):
        import app as application

        self._live_reg("live-busy", status="busy")
        calls = []
        old = application.NTFY_SESSIONS_URL
        application.NTFY_SESSIONS_URL = "http://127.0.0.1:9/never"
        self.addCleanup(setattr, application, "NTFY_SESSIONS_URL", old)
        self.stub(tmux_sessions=lambda: {})
        oldp = application.waiting.push
        application.waiting.push = lambda *a: calls.append(a) or True
        self.addCleanup(setattr, application.waiting, "push", oldp)
        row = {"session_id": "live-busy", "kind": "idle_prompt", "pushed": 0, "at": 1, "message": "m"}
        application.maybe_push(row, {"status": "idle"})
        self.assertEqual(calls, [])

    def test_safe_when_survives_oserror(self):
        import app as application

        old = application.when

        def boom(v):
            raise OSError("year out of range")

        application.when = boom
        self.addCleanup(setattr, application, "when", old)
        self.assertEqual(application.safe_when("x"), "x")

    def test_waiting_sorts_above_idle_and_busy(self):
        for sid, st in (("live-s-idle", "idle"), ("live-s-busy", "busy"), ("live-s-wait", "waiting")):
            self._live_reg(sid, status=st)
        self.req("/api/sessions")
        ids = [r["id"] for r in json.loads(self.last_body)["live"] if r["id"].startswith("live-s-")]
        self.assertEqual(ids[0], "live-s-wait")

    def test_row_ids_for_push_link(self):
        self._live_reg("live-anchor")
        self.req("/board")
        html = self.last_body.decode()
        self.assertEqual(html.count(' id="live-anchor"'), 1)

    # --- Changes page ---
    def _repo_session(self, sid, name, cwd, start, end, title="Changes demo"):
        d = board.CLAUDE_DIR / "projects" / name
        d.mkdir(exist_ok=True)
        (d / f"{sid}.jsonl").write_text(user(title, start, cwd=str(cwd)) + user("more", end, cwd=str(cwd)))
        self.addCleanup((d / f"{sid}.jsonl").unlink, missing_ok=True)  # the shared temp ~/.claude must not leak into the index tests

    def _repo(self):
        import tempfile as tf

        tmp = tf.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
               "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com"}
        repo = Path(tmp.name)
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "base"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, env=env)
        (repo / "notes.txt").write_text("hello world line\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "add notes"], check=True, env=env)
        return repo

    @staticmethod
    def _span():
        import datetime as dt

        now = dt.datetime.now(dt.timezone.utc)
        f = "%Y-%m-%dT%H:%M:%SZ"
        return (now - dt.timedelta(hours=1)).strftime(f), (now + dt.timedelta(hours=1)).strftime(f)

    D_SID = "dddddddd-2222-3333-4444-555555555555"
    D_SID2 = "eeeeeeee-2222-3333-4444-555555555555"

    def test_diff_page_needs_auth(self):
        status, _ = self.req(f"/s/{self.D_SID}/diff", auth=None)
        self.assertEqual(status, 401)

    def test_diff_page_bad_id_is_404(self):
        status, _ = self.req("/s/not-an-id/diff")
        self.assertEqual(status, 404)

    def test_diff_page_unknown_session_404(self):
        status, _ = self.req("/s/99999999-2222-3333-4444-555555555555/diff")
        self.assertEqual(status, 404)

    def test_diff_page_renders_changes(self):
        repo = self._repo()
        a, b = self._span()
        self._repo_session(self.D_SID, "-tmp-d1", repo, a, b)
        status, _ = self.req(f"/s/{self.D_SID}/diff")
        self.assertEqual(status, 200)
        body = self.last_body.decode()
        self.assertIn("notes.txt", body)
        self.assertIn("hello world line", body)
        self.assertIn("add notes", body)

    def test_diff_page_not_a_repo_is_plain(self):
        import tempfile as tf

        with tf.TemporaryDirectory() as d:
            a, b = self._span()
            self._repo_session("ffffffff-2222-3333-4444-555555555555", "-tmp-d3", d, a, b)
            status, _ = self.req("/s/ffffffff-2222-3333-4444-555555555555/diff")
            self.assertEqual(status, 200)
            self.assertIn("not a git repo", self.last_body.decode())

    def test_diff_page_warns_on_overlap(self):
        repo = self._repo()
        a, b = self._span()
        self._repo_session(self.D_SID, "-tmp-d1", repo, a, b)
        self._repo_session(self.D_SID2, "-tmp-d2", repo, a, b, title="Other session")
        status, _ = self.req(f"/s/{self.D_SID}/diff")
        self.assertEqual(status, 200)
        body = self.last_body.decode()
        self.assertIn("may include other sessions' work", body.replace("&#39;", "'"))
        self.assertIn("Other session", body)

    def test_diff_page_live_shows_untracked_count(self):
        repo = self._repo()
        (repo / "scratch.txt").write_text("x\n")
        (repo / "scratch2.txt").write_text("y\n")
        me = os.getpid()
        sid = "12121212-2222-3333-4444-555555555555"
        a, b = self._span()
        self._repo_session(sid, "-tmp-d4", repo, a, b)
        reg = board.CLAUDE_DIR / "sessions" / "live-d4.json"
        reg.write_text(json.dumps({"pid": me, "sessionId": sid, "procStart": board.proc_start(me), "status": "idle", "cwd": str(repo)}))
        self.addCleanup(reg.unlink)
        status, _ = self.req(f"/s/{sid}/diff")
        self.assertEqual(status, 200)
        self.assertIn("2 untracked files", self.last_body.decode())

    def test_diff_page_gone_folder_and_bad_timestamp_are_200(self):
        sid = "34343434-2222-3333-4444-555555555555"
        self._repo_session(sid, "-tmp-d5", "/nonexistent/gone-folder", "garbage-start", "garbage-end")
        status, _ = self.req(f"/s/{sid}/diff")
        self.assertEqual(status, 200)
        self.assertIn("folder is gone", self.last_body.decode())

    def test_diff_page_bad_commit_timestamp_is_200(self):
        from app import safe_when

        self.assertEqual(safe_when("not-a-date"), "not-a-date")
        self.assertEqual(safe_when(None), "")

    def test_board_row_links_changes(self):
        repo = self._repo()
        a, b = self._span()
        self._repo_session(self.D_SID, "-tmp-d1", repo, a, b)
        status, _ = self.req("/board")
        self.assertEqual(status, 200)
        self.assertIn(f"/s/{self.D_SID}/diff", self.last_body.decode())

    @unittest.skipUnless((ROOT / "phone.py").is_file(), "no phone.py in this copy")
    def test_phone_page_is_basic_only(self):
        self.assertEqual(self.req("/phone", auth=None, bearer="ptok")[0], 401)
        self.assertEqual(self.req("/phone/app.apk", auth=None, bearer="ptok")[0], 401)
        status, _ = self.req("/phone")
        self.assertEqual(status, 200)
        body = self.last_body.decode()
        self.assertIn("sessionslauncher://setup?board=http%3A%2F%2F127.0.0.1", body)
        self.assertIn("token=ptok", body)

    @unittest.skipUnless((ROOT / "phone.py").is_file(), "no phone.py in this copy")
    def test_apk_download(self):
        import app as application

        old = application.PHONE.APK_PATH
        self.addCleanup(setattr, application.PHONE, "APK_PATH", old)
        application.PHONE.APK_PATH = Path(self.tmp.name) / "missing.apk"
        self.assertEqual(self.req("/phone/app.apk")[0], 404)
        self.req("/phone")
        self.assertIn("No APK built yet", self.last_body.decode())
        apk = Path(self.tmp.name) / "x.apk"
        apk.write_bytes(b"PK\x03\x04")
        application.PHONE.APK_PATH = apk
        status, headers = self.req("/phone/app.apk")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/vnd.android.package-archive")
        self.assertEqual(self.last_body, b"PK\x03\x04")

    @unittest.skipUnless((ROOT / "phone.py").is_file(), "no phone.py in this copy")
    def test_app_update_routes_take_the_phone_token(self):
        import app as application

        for name in ("APK_PATH", "APK_INFO_PATH"):
            self.addCleanup(setattr, application.PHONE, name, getattr(application.PHONE, name))
        application.PHONE.APK_PATH = Path(self.tmp.name) / "none.apk"
        application.PHONE.APK_INFO_PATH = Path(self.tmp.name) / "none.json"
        for path in ("/api/app", "/api/app.apk"):
            self.assertEqual(self.req(path, auth=None, bearer="ptok")[0], 404, path)
            self.assertEqual(json.loads(self.last_body), {"error": "no APK built yet"}, path)
        apk = Path(self.tmp.name) / "u.apk"
        apk.write_bytes(b"PK\x03\x04apk")
        info = Path(self.tmp.name) / "u.json"
        info.write_text(json.dumps({"version_code": 42, "version_name": "1.0.42", "built": "2026-11-08T12:00:00Z"}))
        application.PHONE.APK_PATH, application.PHONE.APK_INFO_PATH = apk, info
        self.assertEqual(self.req("/api/app", auth=None, bearer="ptok")[0], 200)
        self.assertEqual(json.loads(self.last_body),
                         {"version_code": 42, "version_name": "1.0.42", "built": "2026-11-08T12:00:00Z"})
        status, headers = self.req("/api/app.apk", auth=None, bearer="ptok")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/vnd.android.package-archive")
        self.assertEqual(self.last_body, b"PK\x03\x04apk")
        for path in ("/api/app", "/api/app.apk"):
            self.assertEqual(self.req(path, auth=None, bearer="wrong")[0], 401, path)
            self.assertEqual(self.req(path)[0], 200, path)
        self.assertEqual(self.req("/phone/app.apk", auth=None, bearer="ptok")[0], 401)
        # the JSON without the APK it describes is not an update
        application.PHONE.APK_PATH = Path(self.tmp.name) / "none.apk"
        self.assertEqual(self.req("/api/app", auth=None, bearer="ptok")[0], 404)

    def test_phone_token_opens_only_the_phone_api(self):
        self.assertEqual(self.req("/api/projects", auth=None, bearer="ptok")[0], 200)
        self.assertIn("projects", json.loads(self.last_body))
        for path in ("/", "/board", "/usage", "/api/sessions", "/api/usage"):
            self.assertEqual(self.req(path, auth=None, bearer="ptok")[0], 401, path)
        self.assertEqual(self.req("/hide", "POST", b"id=x", auth=None, bearer="ptok")[0], 401)
        self.assertEqual(self.req("/api/projects", auth=None, bearer="wrong")[0], 401)
        self.assertEqual(self.req("/api/projects", auth=None)[0], 401)
        self.assertEqual(self.req("/api/projects")[0], 200)

    def test_phone_running_takes_the_phone_token(self):
        self.stub(running_sessions=lambda conn: [{"window": "demo", "title": "t", "project": "demo",
                                                   "last_active": None, "claude_url": None}])
        self.assertEqual(self.req("/api/running", auth=None, bearer="ptok")[0], 200)
        self.assertEqual(json.loads(self.last_body)["sessions"][0]["window"], "demo")
        self.assertEqual(self.req("/api/running", auth=None, bearer="wrong")[0], 401)
        self.assertEqual(self.req("/api/running")[0], 200)
        self.assertEqual(self.req("/api/sessions", auth=None, bearer="ptok")[0], 401)

    def test_phone_start_needs_origin(self):
        self.stub(code_dirs=lambda: ["/x/code/demo"], start_new=lambda *a: "demo")
        body = {"project": "/x/code/demo"}
        self.assertEqual(self.post_json("/api/start", body, origin=False)[0], 403)
        self.assertNotEqual(self.post_json("/api/start", body)[0], 403)

    def test_phone_start_rejects_paths_outside_code(self):
        self.stub(code_dirs=lambda: ["/x/code/demo"], start_new=lambda *a: "demo")
        for p in ("/etc", "/x/code/demo/../../etc", "/x/code/other"):
            status, out = self.post_json("/api/start", {"project": p})
            self.assertEqual(status, 400, p)
            self.assertIn("error", out)

    def test_phone_start_existing_and_new(self):
        calls = []
        self.stub(code_dirs=lambda: ["/x/code/demo"],
                  start_new=lambda *a: calls.append(("new", a)) or "demo",
                  start_project=lambda *a: calls.append(("project", a)) or "garden")
        self.assertEqual(self.post_json("/api/start", {"project": "/x/code/demo", "called": "fix", "message": "hello"}),
                         (200, {"window": "demo"}))
        self.assertEqual(self.post_json("/api/start", {"project": "/x/code/demo", "called": ""})[0], 200)
        self.assertEqual(self.post_json("/api/start", {"new_name": "Garden", "about": "about"}),
                         (200, {"window": "garden"}))
        self.assertEqual(calls, [("new", ("/x/code/demo", "fix", "hello")), ("new", ("/x/code/demo", None, "")),
                                 ("project", ("Garden", "about"))])
        self.assertEqual(self.post_json("/api/start", {})[0], 400)

    def test_phone_status_adds_terminal_link_when_stuck(self):
        self.stub(start_status=lambda w: {"state": "stuck", "window": w})
        self.assertEqual(self.req("/api/start/w", auth=None, bearer="ptok")[0], 200)
        self.assertTrue(json.loads(self.last_body)["terminal_url"].endswith("/?arg=w"))
        self.stub(start_status=lambda w: {"state": "ready", "window": w})
        self.req("/api/start/w", auth=None, bearer="ptok")
        self.assertNotIn("terminal_url", json.loads(self.last_body))

    def test_phone_trust_takes_the_token_and_needs_origin(self):
        calls = []
        self.stub(trust=lambda w: calls.append(w))
        self.assertEqual(self.post_json("/api/start/w/trust", {}, origin=False)[0], 403)
        self.assertEqual(self.post_json("/api/start/w/trust", {}), (200, {"window": "w", "trusted": True}))
        self.assertEqual(calls, ["w"])
        self.stub(trust=lambda w: (_ for _ in ()).throw(ValueError("only project folders")))
        status, out = self.post_json("/api/start/w/trust", {})
        self.assertEqual((status, out["error"]), (400, "only project folders"))

    def test_phone_status_bad_window_is_400(self):
        self.stub(start_status=lambda w: (_ for _ in ()).throw(ValueError("bad window")))
        self.assertEqual(self.req("/api/start/w", auth=None, bearer="ptok")[0], 400)

    def test_auth_required(self):
        status, headers = self.req("/", auth=None)
        self.assertEqual(status, 401)
        self.assertIn("Basic", headers.get("WWW-Authenticate", ""))
        self.assertEqual(self.req("/", auth=("u", "wrong"))[0], 401)
        self.assertEqual(self.req("/")[0], 200)
        self.assertEqual(self.req("/health", auth=None)[0], 200)

    def test_health_reports_registry_changed(self):
        bad = board.CLAUDE_DIR / "sessions" / "bad.json"
        entry = json.loads((Path(__file__).parent / "fixtures" / "registry-2.1.325.json").read_text())
        entry.update(pid=os.getpid(), procStart=board.proc_start(os.getpid()))
        del entry["updatedAt"]  # a live entry missing a required field
        bad.write_text(json.dumps(entry))
        try:
            self.assertEqual(self.req("/health", auth=None)[0], 503)
        finally:
            bad.unlink()

    def test_health_unreadable_registry_json_is_degraded(self):
        bad = board.CLAUDE_DIR / "sessions" / "partial.json"
        bad.write_text("{")
        try:
            status, _ = self.req("/health", auth=None)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(self.last_body)["status"], "degraded")
        finally:
            bad.unlink()

    def test_health_registry_warn_is_degraded(self):
        f = board.CLAUDE_DIR / "sessions" / "warn.json"
        entry = json.loads((Path(__file__).parent / "fixtures" / "registry-2.1.325.json").read_text())
        entry.update(status="thinking", pid=os.getpid(), procStart=board.proc_start(os.getpid()))
        f.write_text(json.dumps(entry))
        try:
            status, _ = self.req("/health", auth=None)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(self.last_body)["status"], "degraded")
        finally:
            f.unlink()

    def test_post_needs_same_origin(self):
        self.assertEqual(self.req("/hide", "POST", b"id=x")[0], 403)
        self.assertEqual(self.req("/hide", "POST", b"id=x", headers={"Origin": "http://evil.example"})[0], 403)
        host = self.base.split("//")[1]
        status, headers = self.req("/hide", "POST", b"id=x&back=/", headers={"Origin": f"http://{host}"})
        self.assertEqual(status, 303)
        self.assertIn("notice=Could", headers["Location"])

    def test_resume_takes_the_window_name_from_the_called_box(self):
        # the box posts as "window" (not "name", which browser autofill fills with a person's name)
        seen = []
        real = board.resume
        board.resume = lambda conn, sid, name=None: seen.append((sid, name)) or "foo"
        try:
            host = self.base.split("//")[1]
            status, headers = self.req("/resume", "POST", b"id=s&window=foo&back=/", headers={"Origin": f"http://{host}"})
        finally:
            board.resume = real
        self.assertEqual(status, 303)
        self.assertIn("window+%27foo%27", headers["Location"].replace("'", "%27"))
        self.assertEqual(seen, [("s", "foo")])


if __name__ == "__main__":
    unittest.main()


class ReaperTests(unittest.TestCase):
    SID = "11111111-2222-3333-4444-555555555555"
    SID2 = "aaaaaaaa-2222-3333-4444-555555555555"

    def setUp(self):
        self.conn = db.connect(":memory:")
        db.migrate(self.conn, ROOT / "migrations")
        self.killed = []
        self._real = (board.live_sessions, board.tmux_sessions, board.tmux)
        now = time.time() * 1000
        self.regs = {
            self.SID: {"pid": 1, "status": "idle", "statusUpdatedAt": now - 90 * 60000, "tmux": "a:@1.%1", "tmux_session": "a"},
            self.SID2: {"pid": 2, "status": "idle", "statusUpdatedAt": now - 90 * 60000, "tmux": "b:@1.%2", "tmux_session": "b"},
            "cccccccc-2222-3333-4444-555555555555": {"pid": 3, "status": "busy", "statusUpdatedAt": now - 900 * 60000, "tmux": "c:@1.%3", "tmux_session": "c"},
            "dddddddd-2222-3333-4444-555555555555": {"pid": 4, "status": "idle", "statusUpdatedAt": now - 5 * 60000, "tmux": "d:@1.%4", "tmux_session": "d"},
        }
        win = lambda n, pid, attached: {"name": n, "attached": attached, "activity": 0, "created": 0, "command": "bash", "path": "/", "claude_pid": pid, "resume_id": None, "pane_id": "%" + str(pid)}
        self.windows = {"a": win("a", 1, False), "b": win("b", 2, True), "c": win("c", 3, False), "d": win("d", 4, False)}
        board.live_sessions = lambda: self.regs
        board.tmux_sessions = lambda: self.windows

        def fake_tmux(*args, timeout=5.0, own_scope=False):
            self.killed.append(args[-1])
            return subprocess.CompletedProcess(args, 0, "", "")

        board.tmux = fake_tmux

    def tearDown(self):
        board.live_sessions, board.tmux_sessions, board.tmux = self._real

    def test_closes_only_detached_idle_sessions_past_the_limit(self):
        closed = board.reap(self.conn, 60)
        self.assertEqual([c["window"] for c in closed], ["a"])  # b attached, c working, d not idle long enough
        self.assertEqual(self.killed, ["=a"])
        self.assertEqual(self.conn.execute("SELECT window, idle_minutes FROM auto_closed").fetchone()[:], ("a", 90))

    def test_permission_prompt_status_is_not_closed(self):
        self.regs[self.SID]["status"] = "waiting"
        self.assertIsNone(board.idle_minutes(self.regs[self.SID]))
        closed = board.reap(self.conn, 60)
        self.assertEqual(closed, [])
        self.assertEqual(self.killed, [])

    def test_remembers_windows_so_a_cleared_session_resumes_after_closing(self):
        # /clear gave window "a" a new session id while the board page was shut; the closer must record it
        self.conn.execute("INSERT INTO tmux_names (session_id, name, seen_at) VALUES ('old', 'a', '2000-01-01T00:00:00+00:00')")
        board.reap(self.conn, 60)
        self.assertEqual(self.conn.execute("SELECT name FROM tmux_names WHERE session_id = ?", (self.SID,)).fetchone()[0], "a")
        del self.windows["a"], self.regs[self.SID]
        self.assertEqual(board.plan_open(self.conn, "a")[1], self.SID)

    def test_cleared_window_is_not_still_starting_its_resume_id(self):
        # window "a" was started as `claude --resume OLD`, then /clear moved that same process (pid 1) to SID
        old = "eeeeeeee-2222-3333-4444-555555555555"
        self.windows["a"]["resume_id"] = old
        self.assertEqual(board.starting_windows(self.windows, self.regs), {})
        self.assertEqual(board.end(old), "already ended")  # must not close the live window
        self.assertEqual(self.killed, [])
        self.assertEqual(board.plan_open(self.conn, "a"), ("attach", "a"))  # the window exists: plain attach
        self.conn.execute("INSERT INTO tmux_names VALUES (?, 'z', '2026-10-01T00:00:00')", (old,))
        self.assertEqual(board.plan_open(self.conn, "z"), ("resume", old, str(Path.home()), old[:8], "z"))
        # a --resume process that has not registered yet is still starting; the older of two such windows wins
        self.windows["e"] = dict(self.windows["a"], name="e", claude_pid=99, resume_id=old, created=20)
        self.windows["f"] = dict(self.windows["a"], name="f", claude_pid=98, resume_id=old, created=10)
        self.assertEqual(board.starting_windows(self.windows, self.regs), {old: "f"})
        self.assertEqual(board.end(old), "closed f (it was still starting)")
        self.assertEqual(self.killed, ["=f"])
        # Resume of the old id while nothing is starting it: a fresh window, not the live one it used to run in
        del self.windows["e"], self.windows["f"]
        self.conn.execute("INSERT INTO transcripts (session_id, path, size, mtime, data) VALUES (?, 'p', 0, 0, ?)",
                          (old, json.dumps({"cwd": "/"})))
        self.assertEqual(board.resume(self.conn, old), "z")  # remembered name, free again now e and f are gone
        self.assertIn("--resume " + old, self.killed[-1])

    def test_kept_and_attached_options(self):
        board.set_kept(self.conn, self.SID, True)
        self.assertEqual([c["window"] for c in board.reap(self.conn, 60, include_attached=True)], ["b"])
        self.assertEqual(board.reap(self.conn, 0), [])

    def test_board_shows_countdown_and_kept(self):
        board.CLAUDE_DIR = Path(tempfile.mkdtemp())
        (board.CLAUDE_DIR / "projects").mkdir()
        board.set_kept(self.conn, self.SID2, True)
        rows = {r["id"]: r for r in board.board(self.conn, 120)["live"]}
        self.assertEqual(rows[self.SID]["closes_in"], 30)
        self.assertTrue(rows[self.SID2]["kept"])
        self.assertIsNone(rows[self.SID2]["closes_in"])


class RegistryCheckTests(unittest.TestCase):
    FIXTURE = Path(__file__).parent / "fixtures" / "registry-2.1.325.json"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        old = board.proc_start
        board.proc_start = lambda pid: "12345678" if pid == 4242 else None  # the fixture's process is "alive"
        self.addCleanup(setattr, board, "proc_start", old)

    def put(self, entry=None, name="1.json", raw=None):
        data = json.loads(self.FIXTURE.read_text()) if entry is None else entry
        (self.dir / name).write_text(raw if raw is not None else json.dumps(data))

    def mutated(self, **changes):
        data = json.loads(self.FIXTURE.read_text())
        for k, v in changes.items():
            if v is None:
                data.pop(k, None)
            else:
                data[k] = v
        return data

    def test_real_entry_is_ok(self):
        self.put()
        self.assertEqual(board.check_registry(self.dir), ("ok", []))

    def test_status_waiting_is_ok(self):
        self.put(self.mutated(status="waiting"))
        self.assertEqual(board.check_registry(self.dir), ("ok", []))

    def test_non_interactive_entries_skipped(self):
        self.put({"kind": "sdk-cli", "pid": "x"})
        self.assertEqual(board.check_registry(self.dir), ("ok", []))

    def test_missing_tmux_is_fine(self):
        self.put(self.mutated(tmux=None))
        self.assertEqual(board.check_registry(self.dir), ("ok", []))

    def test_missing_required_field_is_changed(self):
        self.put(self.mutated(procStart=None))
        self.assertEqual(board.check_registry(self.dir), ("changed", ["procStart missing in 1.json"]))

    def test_wrong_type_is_changed(self):
        self.put(self.mutated(pid="123"))
        state, problems = board.check_registry(self.dir)
        self.assertEqual(state, "changed")
        self.assertEqual(len(problems), 1)

    def test_unknown_status_is_warn(self):
        self.put(self.mutated(status="thinking"))
        state, problems = board.check_registry(self.dir)
        self.assertEqual(state, "warn")
        self.assertIn("'thinking'", problems[0])

    def test_unreadable_json_is_warn(self):
        self.put(raw="{")
        self.assertEqual(board.check_registry(self.dir)[0], "warn")

    def test_dead_process_entry_is_skipped(self):
        self.put(self.mutated(procStart="999", status=None))
        self.assertEqual(board.check_registry(self.dir), ("ok", []))

    def test_default_dir_follows_claude_dir(self):
        (self.dir / "sessions").mkdir()
        (self.dir / "sessions" / "x.json").write_text("{")
        old = board.CLAUDE_DIR
        board.CLAUDE_DIR = self.dir
        try:
            self.assertEqual(board.check_registry()[0], "warn")
        finally:
            board.CLAUDE_DIR = old
