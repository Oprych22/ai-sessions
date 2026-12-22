"""Throwaway git repos in a tempdir; no dependence on ~/.gitconfig."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import diffview  # noqa: E402

ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}

TWO_FILES = """diff --git a/a.txt b/a.txt
index 111..222 100644
--- a/a.txt
+++ b/a.txt
@@ -1,3 +1,3 @@
 one
-two
+TWO
 three
diff --git a/b.txt b/b.txt
new file mode 100644
index 0000000..333
--- /dev/null
+++ b/b.txt
@@ -0,0 +1,2 @@
+x
+y
"""


class DiffviewTests(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in ENV}
        os.environ.update(ENV)
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def git(self, *args, date=None):
        env = dict(os.environ)
        if date:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date
        subprocess.run(["git", "-C", self.repo, *args], check=True, env=env, capture_output=True)

    def init(self):
        self.git("init", "-q", "-b", "main")

    def write(self, name, content, binary=False):
        p = Path(self.repo, name)
        if binary:
            p.write_bytes(content)
        else:
            p.write_text(content)

    def commit(self, name, content, date, msg="c"):
        self.write(name, content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg, date=date)

    def test_prefix_config_does_not_break_paths(self):
        self.init()
        self.commit("sub.txt", "x\n", "2026-11-14T09:00:00+0000")
        self.commit("a.txt", "one\n", "2026-11-14T10:00:00+0000")
        self.write("a.txt", "two\n")
        self.git("config", "diff.noprefix", "true")
        self.git("config", "diff.mnemonicPrefix", "true")
        r = diffview.changes(self.repo, None, None, True)
        self.assertEqual([f["path"] for f in r["uncommitted"]], ["a.txt"])
        self.assertEqual([f["path"] for f in r["commits"][0]["files"]], ["a.txt"])

    def test_parse_diff_counts_and_kinds(self):
        files = diffview.parse_diff(TWO_FILES)
        self.assertEqual([f["path"] for f in files], ["a.txt", "b.txt"])
        self.assertEqual((files[0]["added"], files[0]["removed"]), (1, 1))
        self.assertEqual((files[1]["added"], files[1]["removed"]), (2, 0))
        kinds = [k for k, _ in files[0]["lines"]]
        self.assertEqual(kinds, ["hunk", "ctx", "del", "add", "ctx"])
        self.assertEqual(files[0]["lines"][2], ("del", "two"))
        self.assertFalse(files[0]["binary"])
        self.assertIsNone(files[0]["old_path"])

    def test_uncommitted_and_untracked(self):
        self.init()
        self.commit("a.txt", "one\ntwo\n", "2026-11-14T09:00:00+0000")
        self.write("a.txt", "one\nTWO\n")
        self.write("new.txt", "1\n2\n3\n")
        r = diffview.changes(self.repo, None, None, True)
        self.assertTrue(r["ok"])
        self.assertEqual(r["branch"], "main")
        self.assertEqual([f["path"] for f in r["uncommitted"]], ["a.txt"])
        self.assertEqual(r["untracked"], [{"path": "new.txt", "lines": ["1", "2", "3"]}])
        self.assertFalse(r["truncated"])

    def test_commits_since_start_only(self):
        self.init()
        self.commit("a.txt", "1\n", "2026-11-14T09:00:00+0000", "early")
        self.commit("a.txt", "2\n", "2026-11-14T11:00:00+0000", "late")
        r = diffview.changes(self.repo, "2026-11-14T10:00:00+00:00", None, True)
        self.assertEqual([c["subject"] for c in r["commits"]], ["late"])
        c = r["commits"][0]
        self.assertEqual(len(c["sha"]), 40)
        self.assertTrue(c["when"].startswith("2026-11-14T11:00:00"))
        self.assertEqual(c["files"][0]["path"], "a.txt")

    def test_ended_session_bounded_by_until(self):
        self.init()
        self.commit("a.txt", "1\n", "2026-11-14T11:00:00+0000", "in")
        self.commit("a.txt", "2\n", "2026-11-14T13:00:00+0000", "after")
        self.write("u.txt", "x\n")
        r = diffview.changes(self.repo, "2026-11-14T10:00:00+00:00", "2026-11-14T12:00:00+00:00", False)
        self.assertEqual([c["subject"] for c in r["commits"]], ["in"])
        self.assertIsNone(r["uncommitted"])
        self.assertEqual(r["untracked"], [])

    def test_not_a_repo_and_missing_dir(self):
        r = diffview.changes(self.repo, None, None, True)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "not a git repo")
        r = diffview.changes(os.path.join(self.repo, "nope"), None, None, True)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "folder is gone")

    def test_repo_without_commits(self):
        self.init()
        self.write("f.txt", "hi\n")
        r = diffview.changes(self.repo, None, None, True)
        self.assertTrue(r["ok"])
        self.assertEqual(r["uncommitted"], [])
        self.assertEqual([u["path"] for u in r["untracked"]], ["f.txt"])
        self.assertEqual(r["commits"], [])

    def test_binary_and_odd_names(self):
        self.init()
        self.commit("seed.txt", "s\n", "2026-11-14T09:00:00+0000")
        self.write("pic.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR\x00\xff", binary=True)
        self.write("a b é.txt", "hello\n")
        self.git("add", "-A")
        r = diffview.changes(self.repo, None, None, True)
        by = {f["path"]: f for f in r["uncommitted"]}
        self.assertTrue(by["pic.png"]["binary"])
        self.assertEqual(by["pic.png"]["lines"], [])
        self.assertIn("a b é.txt", by)
        # untracked binary and odd name
        self.write("raw.bin", b"\x00\x01\x02", binary=True)
        self.write("x y é.md", "t\n")
        r = diffview.changes(self.repo, None, None, True)
        u = {x["path"]: x for x in r["untracked"]}
        self.assertIsNone(u["raw.bin"]["lines"])
        self.assertEqual(u["x y é.md"]["lines"], ["t"])

    def test_untracked_large_is_none(self):
        self.init()
        self.commit("s.txt", "s\n", "2026-11-14T09:00:00+0000")
        self.write("big.txt", "\n".join(str(i) for i in range(250)) + "\n")
        r = diffview.changes(self.repo, None, None, True)
        self.assertIsNone(r["untracked"][0]["lines"])

    def test_truncates_at_max_lines(self):
        self.init()
        self.commit("a.txt", "".join(f"{i}\n" for i in range(50)), "2026-11-14T09:00:00+0000")
        self.write("a.txt", "".join(f"x{i}\n" for i in range(50)))
        old = diffview.MAX_LINES
        diffview.MAX_LINES = 10
        try:
            r = diffview.changes(self.repo, None, None, True)
        finally:
            diffview.MAX_LINES = old
        self.assertTrue(r["truncated"])
        self.assertLessEqual(sum(len(f["lines"]) for f in r["uncommitted"]), 10)

    def test_untracked_list_capped(self):
        self.init()
        self.commit("s.txt", "s\n", "2026-11-14T09:00:00+0000")
        for i in range(205):
            self.write(f"u{i:03}.txt", "x\n")
        r = diffview.changes(self.repo, None, None, True)
        self.assertEqual(len(r["untracked"]), 200)
        self.assertEqual(r["untracked_more"], 5)
        self.assertEqual(diffview.changes(self.repo, None, None, False)["untracked_more"], 0)

    def test_untracked_lines_share_budget(self):
        self.init()
        self.commit("s.txt", "s\n", "2026-11-14T09:00:00+0000")
        self.write("a.txt", "1\n2\n3\n")
        self.write("b.txt", "1\n2\n3\n")
        old = diffview.MAX_LINES
        diffview.MAX_LINES = 5
        try:
            r = diffview.changes(self.repo, None, None, True)
        finally:
            diffview.MAX_LINES = old
        self.assertTrue(r["truncated"])
        self.assertEqual(r["untracked"][0]["lines"], ["1", "2", "3"])
        self.assertIsNone(r["untracked"][1]["lines"])

    def test_parse_diff_quoted_paths(self):
        text = (
            'diff --git "a/x\\ty" "b/x\\ty"\n--- "a/x\\ty"\n+++ "b/x\\ty"\n@@ -1 +1 @@\n-a\n+b\n'
            'diff --git "a/\\303\\251.txt" "b/\\303\\251.txt"\nnew file mode 100644\n--- /dev/null\n+++ "b/\\303\\251.txt"\n@@ -0,0 +1 @@\n+q\n'
        )
        files = diffview.parse_diff(text)
        self.assertEqual([f["path"] for f in files], ["x\ty", "\u00e9.txt"])
        self.assertEqual((files[0]["added"], files[0]["removed"]), (1, 1))

    def test_no_git_show_after_budget_spent(self):
        from unittest import mock
        self.init()
        for i, h in enumerate(("09", "10", "11")):
            self.commit("a.txt", f"{i}\n" * 5, f"2026-11-14T{h}:00:00+0000", f"c{i}")
        calls = []
        real = diffview._git

        def spy(cwd, *args):
            if args and args[0] == "show":
                calls.append(args)
            return real(cwd, *args)

        old = diffview.MAX_LINES
        diffview.MAX_LINES = 2
        try:
            with mock.patch.object(diffview, "_git", spy):
                r = diffview.changes(self.repo, None, None, False)
        finally:
            diffview.MAX_LINES = old
        self.assertEqual(len(r["commits"]), 3)
        self.assertEqual(len(calls), 1)
        self.assertEqual(r["commits"][1]["files"], [])
        self.assertTrue(r["truncated"])


if __name__ == "__main__":
    unittest.main()
