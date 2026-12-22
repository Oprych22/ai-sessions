"""Sidebar grouping for the workspace page: pure functions over board rows."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import board  # noqa: E402
import workspace  # noqa: E402

ROOT = Path("/srv/x/code")


def row(sid, project="demo", status="ended", last="2026-12-01T10:00:00Z", since=None, needs=None, **kw):
    return {"id": sid, "title": f"t-{sid}", "cwd": f"/srv/x/code/{project}", "status": status, "status_word": status,
            "needs": needs, "last_active": last, "status_since": since, "live": status != "ended", "tmux": None, **kw}


def ms(iso):
    return workspace.epoch_ms(iso)


def data(*rows, hidden=()):
    return {"live": [r for r in rows if r["live"]], "ended": [r for r in rows if not r["live"]], "hidden": list(hidden)}


class WorkspaceTests(unittest.TestCase):
    def test_project_of(self):
        for cwd, want in [("/srv/x/code/demo", ("demo", "demo")), ("/srv/x/code/demo/sub/dir", ("demo", "demo")),
                          ("/srv/x/code", ("~code", "code (no project)")), ("/srv/x", ("~other", "Home and other")),
                          ("/srv/x/code-old/a", ("~other", "Home and other")), (None, ("~other", "Home and other"))]:
            self.assertEqual(workspace.project_of(cwd, ROOT), want)

    def test_state_of(self):
        for status, needs, want in [("waiting", None, "needs"), ("idle", "permission", "needs"), ("starting", None, "starting"),
                                    ("busy", None, "busy"), ("idle", None, "idle"), ("ended", None, "ended")]:
            self.assertEqual(workspace.state_of({"status": status, "needs": needs}), want)

    def test_other_rows(self):
        win = {"name": "gemini--demo", "provider": "gemini", "path": "/srv/x/code/demo/sub", "created": 1000, "activity": 2000}
        out = workspace.build({**data(row("1", "demo"), row("2", "new")), "other": [win]}, ROOT)
        self.assertEqual(out["projects"][0]["key"], "demo")
        self.assertEqual(out["projects"][0]["live"], 1)
        self.assertEqual(out["projects"][0]["sessions"][0],
                         {"id": "other:gemini--demo", "title": "demo", "state": "open", "word": "open", "provider": "gemini",
                          "since": 1000_000, "last_active": 2000_000, "window": "gemini--demo", "project": "demo",
                          "session": None, "old": False})
        self.assertIsNone(out["projects"][0]["sessions"][1]["provider"])
        self.assertEqual(out["needs"], [])

    def _ses(self, sid, title, created, updated=None, folder="/srv/x/code/demo"):
        return {"id": sid, "title": title, "created": created, "updated": updated or created, "directory": folder}

    def _win(self, **kw):
        return {"name": "gemini--demo", "provider": "gemini", "path": "/srv/x/code/demo", "created": 1000,
                "activity": 2000, "cmdline": ["opencode"], **kw}

    @unittest.skipUnless(board.others(), "no Gemini and Local files in this copy")
    def test_other_live_titled(self):
        cache = {("gemini", "/srv/x/code/demo"): [self._ses("ses_aaaaaaaa1", "Fix the thing", 1_000_500)]}
        out = workspace.build({**data(), "other": [self._win()]}, ROOT, cache)
        item = out["projects"][0]["sessions"][0]
        self.assertEqual((item["id"], item["title"], item["session"], item["state"]),
                         ("other:gemini--demo", "Fix the thing", "ses_aaaaaaaa1", "open"))

    @unittest.skipUnless(board.others(), "no Gemini and Local files in this copy")
    def test_other_ended_rows(self):
        cache = {("gemini", "/srv/x/code/demo"): [self._ses("ses_aaaaaaaa2", "Old work", 500_000, 600_000),
                                                   self._ses("ses_aaaaaaaa1", "Live one", 1_000_500)]}
        out = workspace.build({**data(), "other": [self._win()]}, ROOT, cache)
        sessions = out["projects"][0]["sessions"]
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0]["id"], "other:gemini--demo")
        self.assertEqual(sessions[1], {"id": "other:gemini:ses_aaaaaaaa2", "title": "Old work", "state": "ended",
                                       "word": "ended", "since": 600_000, "last_active": 600_000, "window": None,
                                       "project": "demo", "provider": "gemini", "session": "ses_aaaaaaaa2",
                                       "cwd": "/srv/x/code/demo", "cwd_short": "/srv/x/code/demo", "old": False})
        self.assertEqual(out["projects"][0]["live"], 1)

    def test_other_same_id_under_two_keys_is_one_row(self):
        ses = self._ses("ses_aaaaaaaa2", "Old work", 500_000, 600_000)
        cache = {("gemini", "/srv/x/code/demo"): [ses], ("gemini", "/srv/x/code/demo/sub"): [ses]}
        out = workspace.build(data(), ROOT, cache)
        self.assertEqual([s["session"] for p in out["projects"] for s in p["sessions"]], ["ses_aaaaaaaa2"])

    @unittest.skipUnless(board.others(), "no Gemini and Local files in this copy")
    def test_other_two_windows_keep_folder_title(self):
        cache = {("gemini", "/srv/x/code/demo"): [self._ses("ses_aaaaaaaa1", "Mine?", 1_000_500)]}
        wins = [self._win(), self._win(name="gemini--demo-2")]
        out = workspace.build({**data(), "other": wins}, ROOT, cache)
        live = [s for s in out["projects"][0]["sessions"] if s["state"] == "open"]
        self.assertEqual([s["title"] for s in live], ["demo", "demo"])

    def test_other_cache_empty(self):
        base = {**data(row("1", "demo")), "other": [self._win()]}
        want = workspace.build(base, ROOT)
        self.assertEqual(workspace.build(base, ROOT, {}), want)
        self.assertEqual([s["title"] for s in want["projects"][0]["sessions"] if s["provider"]], ["demo"])

    def test_claude_rows_untouched(self):
        base = {**data(row("1", "demo"), row("2", "demo", status="busy")), "other": [self._win()]}
        cache = {("gemini", "/srv/x/code/demo"): [self._ses("ses_aaaaaaaa1", "X", 1_000_500)]}

        def claude(out):
            return [s for p in out["projects"] for s in p["sessions"] if not s["provider"]]
        self.assertEqual(claude(workspace.build(base, ROOT, cache)), claude(workspace.build(base, ROOT)))

    def test_unknown_live_status_is_idle(self):
        self.assertEqual(workspace.state_of({"status": "thinking-new", "needs": None, "live": True}), "idle")

    def test_build_orders_projects_by_last_use(self):
        out = workspace.build(data(row("1", "a", last="2026-12-01T10:00:00Z"), row("2", "b", last="2026-12-03T10:00:00Z"),
                                   row("3", "c", last="2026-12-02T10:00:00Z"),
                                   row("4", "old", "idle", last="2026-11-01T10:00:00Z", since=ms("2026-11-01T10:00:00Z"))), ROOT)
        self.assertEqual([p["key"] for p in out["projects"]], ["old", "b", "c", "a"])
        self.assertEqual([p["live"] for p in out["projects"]], [1, 0, 0, 0])
        self.assertEqual(out["projects"][1]["last_used"], ms("2026-12-03T10:00:00Z"))
        self.assertEqual(out["projects"][1]["path"], "/srv/x/code/b")

    def test_build_orders_sessions(self):
        t = ms("2026-12-02T10:00:00Z")
        rows = [row("e1", last="2026-12-01T10:00:00Z"), row("e2", last="2026-12-03T10:00:00Z"), row("i", status="idle", since=t),
                row("s", status="shell", since=t), row("b", status="busy", since=t), row("st", status="starting", since=t),
                row("n", status="waiting", since=t)]
        out = workspace.build(data(*rows), ROOT)
        self.assertEqual([s["id"] for s in out["projects"][0]["sessions"]], ["n", "st", "b", "s", "i", "e2", "e1"])

    def test_needs_lists_needs_and_starting_only(self):
        rows = [row("i", status="idle"), row("st", status="starting"), row("n", status="waiting"), row("e")]
        out = workspace.build(data(*rows), ROOT)
        self.assertEqual([s["id"] for s in out["needs"]], ["n", "st"])
        self.assertEqual(len(out["projects"][0]["sessions"]), 4)

    def test_hidden_left_out(self):
        out = workspace.build(data(row("a"), hidden=[row("h", "secret")]), ROOT)
        self.assertEqual([p["key"] for p in out["projects"]], ["demo"])

    def _bot(self, state="busy", last=5000, **kw):
        return {"task": "2026-12-20-demo", "title": "bot: demo", "cwd": "/srv/x/code/demo", "state": state, "word": "working",
                "since": last, "last_active": last, "session": "s-1", "last_result": "", **kw}

    def test_a_running_bot_task_replaces_its_session(self):
        out = workspace.build(data(row("s-1", status="busy"), row("2")), ROOT, bots=[self._bot()])
        [p] = out["projects"]
        self.assertEqual([i["id"] for i in p["sessions"]], ["bot:2026-12-20-demo", "2"])
        self.assertEqual(p["live"], 1)
        self.assertEqual(p["sessions"][0], {"id": "bot:2026-12-20-demo", "title": "bot: demo", "state": "busy", "word": "working",
                                            "since": 5000, "last_active": 5000, "window": None, "project": "demo",
                                            "provider": "bot", "old": False})

    def test_a_session_with_a_window_is_never_replaced(self):
        out = workspace.build(data(row("s-1", status="waiting", tmux="demo")), ROOT, bots=[self._bot()])
        self.assertEqual({i["id"] for i in out["projects"][0]["sessions"]}, {"s-1", "bot:2026-12-20-demo"})
        self.assertEqual([i["id"] for i in out["needs"]], ["s-1"])

    def test_an_ended_bot_task_hides_nothing_and_gets_old(self):
        bot = self._bot("ended", word="needs you")
        out = workspace.build(data(row("s-1", status="idle", tmux="demo")), ROOT, bots=[bot], cutoff_ms=6000)
        self.assertEqual([(i["id"], i["old"]) for i in out["projects"][0]["sessions"]], [("s-1", False), ("bot:2026-12-20-demo", True)])
        self.assertEqual(out["needs"], [])  # it cannot be answered here

    def test_old_ended_sessions_marked(self):
        cut = ms("2026-12-10T00:00:00Z")
        rows = [row("old", last="2026-12-01T10:00:00Z"), row("new", last="2026-12-11T10:00:00Z"),
                row("live", status="idle", last="2026-12-01T10:00:00Z", since=ms("2026-12-01T10:00:00Z")),
                {**row("home", last="2026-12-01T10:00:00Z"), "cwd": "/srv/x"}]
        out = workspace.build(data(*rows), ROOT, cutoff_ms=cut)
        flags = {s["id"]: s["old"] for p in out["projects"] for s in p["sessions"]}
        self.assertEqual(flags, {"old": True, "new": False, "live": False, "home": False})
        self.assertFalse(any(s["old"] for p in workspace.build(data(*rows), ROOT)["projects"] for s in p["sessions"]))

    def test_old_other_ended_marked(self):
        cache = {("gemini", "/srv/x/code/demo"): [{"id": "g1", "title": "T", "updated": ms("2026-12-01T10:00:00Z"),
                                                     "directory": "/srv/x/code/demo"}]}
        out = workspace.build(data(), ROOT, cache, cutoff_ms=ms("2026-12-10T00:00:00Z"))
        self.assertTrue(out["projects"][0]["sessions"][0]["old"])

    def test_item_fields_and_missing_times(self):
        out = workspace.build(data(row("a", status="idle", last=None, since=None, tmux="win")), ROOT)
        item = out["projects"][0]["sessions"][0]
        self.assertEqual(item, {"id": "a", "title": "t-a", "state": "idle", "word": "idle", "since": 0, "last_active": 0,
                                "window": "win", "project": "demo", "provider": None, "old": False})
        self.assertEqual(workspace.epoch_ms("rubbish"), 0)


if __name__ == "__main__":
    unittest.main()
