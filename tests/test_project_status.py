"""Project status page: README status lines, git facts, grouping. Throwaway git repos; no dependence on ~/.gitconfig."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import project_status  # noqa: E402
from project_status import parse_status, git_facts, marked  # noqa: E402

ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


class GitCase(unittest.TestCase):
    """Temp dir with git helpers. Paths are given relative to self.root."""

    def setUp(self):
        self._env = {k: os.environ.get(k) for k in ENV}
        os.environ.update(ENV)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def git(self, repo, *args, date=None):
        env = dict(os.environ)
        if date:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date
        return subprocess.run(["git", "-C", str(self.root / repo), *args], check=True, env=env,
                              capture_output=True, text=True).stdout

    def init(self, repo):
        (self.root / repo).mkdir(parents=True, exist_ok=True)
        self.git(repo, "init", "-q", "-b", "main")

    def write(self, path, content):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)

    def commit(self, repo, name, content, date="2026-12-01T10:00:00+0000", msg="c"):
        self.write(f"{repo}/{name}", content)
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", msg, date=date)


class ParseStatusTests(unittest.TestCase):
    def test_plain_line(self):
        self.assertEqual(parse_status("# X\nStatus: to do — stage 2\n"), ("to do", "stage 2", 2))

    def test_bold_and_colon_separator(self):
        self.assertEqual(parse_status("**Status:** waiting: Alex: read")[:2], ("waiting", "Alex: read"))

    def test_done_for_now(self):
        self.assertEqual(parse_status("Status: done for now")[:2], ("done", None))

    def test_old_prose_skipped(self):
        self.assertEqual(parse_status("**Status (2026-12-02):** Valve\nStatus: parked — freeze")[:2], ("parked", "freeze"))

    def test_unknown_word_skipped(self):
        self.assertIsNone(parse_status("Status: live\n"))

    def test_heading_skipped(self):
        self.assertIsNone(parse_status("## Status:\n- live\n"))

    def test_case_insensitive(self):
        self.assertEqual(parse_status("status: TO DO")[0], "to do")

    def test_word_must_be_whole(self):
        self.assertIsNone(parse_status("Status: doneish\n"))

    def test_text_capped(self):
        self.assertEqual(len(parse_status("Status: to do — " + "x" * 500)[1]), 200)


class GitFactsTests(GitCase):
    def test_git_facts(self):
        self.init("r")
        self.commit("r", "a.txt", "1\n", msg="first")
        self.git("r", "branch", "feat")
        self.git("r", "checkout", "-q", "feat")
        self.commit("r", "b.txt", "2\n", msg="on feat")
        self.git("r", "checkout", "-q", "main")
        self.git("r", "worktree", "add", "-q", str(self.root / "wt"), "-b", "wtb")
        self.write("r/a.txt", "changed\n")
        f = git_facts(self.root / "r")
        self.assertEqual((f["dirty"], f["unmerged"], f["worktrees"], f["last_subject"]), (1, ["feat"], ["wt"], "first"))
        self.assertIsInstance(f["last_commit_at"], int)

    def test_unmerged_capped_at_5(self):
        self.init("r")
        self.commit("r", "a.txt", "1\n")
        for i in range(7):
            self.git("r", "checkout", "-q", "-b", f"b{i}", "main")
            self.commit("r", f"f{i}.txt", "x\n")
        self.git("r", "checkout", "-q", "main")
        self.assertEqual(len(git_facts(self.root / "r")["unmerged"]), 5)

    def test_subject_capped_at_80(self):
        self.init("r")
        self.commit("r", "a.txt", "1\n", msg="s" * 120)
        self.assertEqual(len(git_facts(self.root / "r")["last_subject"]), 80)

    def test_no_commits(self):
        self.init("r")
        self.assertEqual(git_facts(self.root / "r"),
                         {"last_commit_at": None, "last_subject": None, "dirty": 0, "unmerged": [], "worktrees": []})

    def test_detached_head(self):
        self.init("r")
        self.commit("r", "a.txt", "1\n", msg="one")
        sha = self.git("r", "rev-parse", "HEAD").strip()
        self.commit("r", "a.txt", "2\n", msg="two")
        self.git("r", "checkout", "-q", sha)
        self.assertEqual(git_facts(self.root / "r")["last_subject"], "one")

    def test_not_a_repo(self):
        (self.root / "plain").mkdir()
        self.assertIsNone(git_facts(self.root / "plain"))

    def test_git_timeout_degrades(self):
        self.init("r")
        self.commit("r", "a.txt", "1\n")
        with mock.patch.object(project_status, "GIT_TIMEOUT", 0.000001):
            f = git_facts(self.root / "r")
        self.assertIn(f, (None, {"last_commit_at": None, "last_subject": None, "dirty": 0, "unmerged": [], "worktrees": []}))

    def test_marked_committed_then_uncommitted(self):
        self.init("r")
        self.commit("r", "README.md", "# R\nStatus: to do\n", date="2026-12-01T10:00:00+0000")
        self.assertEqual(marked(self.root / "r", 2), (1796119200, "commit"))
        self.write("r/README.md", "# R\nStatus: done\n")
        ts, source = marked(self.root / "r", 2)
        self.assertEqual((ts, source), (int((self.root / "r/README.md").stat().st_mtime), "uncommitted"))

    def test_marked_not_a_repo(self):
        self.write("plain/README.md", "Status: to do\n")
        self.assertEqual(marked(self.root / "plain", 1)[1], "uncommitted")


def row(name="p", status=None, text=None, marked_at=None, git=None, **kw):
    r = {"name": name, "status": status, "on_me": False, "text": text, "marked_at": marked_at, "marked_from": None,
         "branch": None, "flag": None, "git": git}
    r.update(kw)
    return r


def facts(last=None, dirty=0, unmerged=(), worktrees=()):
    return {"last_commit_at": last, "last_subject": "s", "dirty": dirty, "unmerged": list(unmerged), "worktrees": list(worktrees)}


class CollectTests(GitCase):
    def names(self, ignore=()):
        return [r["name"] for r in project_status.collect(self.root / "code", set(ignore))]

    def by_name(self):
        return {r["name"]: r for r in project_status.collect(self.root / "code", set())}

    def test_lists_folders_with_readme_or_git(self):
        self.write("code/a/README.md", "# A\n")
        self.init("code/b")
        (self.root / "code/c").mkdir()
        self.write("code/.hidden/README.md", "Status: to do\n")
        self.assertEqual(self.names(), ["a", "b"])

    def test_ignore_list(self):
        self.write("ignore.txt", "x\n# note\n\n  y  \n")
        self.assertEqual(project_status.read_ignore(self.root / "ignore.txt"), {"x", "y"})
        self.assertEqual(project_status.read_ignore(self.root / "missing.txt"), set())
        self.write("code/a/README.md", "# A\n")
        self.write("code/b/README.md", "# B\n")
        self.assertEqual(self.names({"a"}), ["b"])

    def test_worktree_folder_folded(self):
        self.init("code/r")
        self.commit("code/r", "README.md", "# R\n")
        self.git("code/r", "worktree", "add", "-q", str(self.root / "code/r-wt"), "-b", "wtb")
        rows = project_status.collect(self.root / "code", set())
        self.assertEqual([r["name"] for r in rows], ["r"])
        self.assertEqual(rows[0]["git"]["worktrees"], ["r-wt"])

    def test_newest_line_across_worktrees_wins(self):
        self.init("code/r")
        self.commit("code/r", "README.md", "# R\nStatus: to do — main\n", date="2026-12-01T10:00:00+0000")
        self.git("code/r", "worktree", "add", "-q", str(self.root / "code/r-wt"), "-b", "feat")
        self.commit("code/r-wt", "README.md", "# R\nStatus: waiting — Jo\n", date="2026-12-05T10:00:00+0000")
        r = self.by_name()["r"]
        self.assertEqual((r["status"], r["text"], r["branch"], r["marked_from"]), ("waiting", "Jo", "feat", "commit"))

    def test_main_line_has_no_branch(self):
        self.init("code/r")
        self.commit("code/r", "README.md", "# R\nStatus: to do — x\n")
        r = self.by_name()["r"]
        self.assertEqual((r["status"], r["branch"]), ("to do", None))

    def test_main_folder_on_other_branch_named(self):
        self.init("code/r")
        self.commit("code/r", "README.md", "# R\n")
        self.git("code/r", "checkout", "-q", "-b", "feat")
        self.commit("code/r", "README.md", "# R\nStatus: to do — x\n")
        self.assertEqual(self.by_name()["r"]["branch"], "feat")

    def test_unmarked_project(self):
        self.init("code/r")
        self.commit("code/r", "README.md", "# R\nnothing\n")
        r = self.by_name()["r"]
        self.assertEqual((r["status"], r["text"], r["marked_at"]), (None, None, None))

    def test_not_a_repo_listed(self):
        self.write("code/a/README.md", "Status: parked\n")
        r = self.by_name()["a"]
        self.assertEqual((r["git"], r["status"], r["marked_from"]), (None, "parked", "uncommitted"))

    def test_on_me(self):
        for name, text in (("a", "Alex: x"), ("b", "me: x"), ("c", "Jo: x"), ("d", "Alexa: x")):
            self.write(f"code/{name}/README.md", f"Status: waiting — {text}\n")
        with mock.patch.dict(os.environ, {"BOARD_USER": "alex"}):
            got = {n: r["on_me"] for n, r in self.by_name().items()}
        self.assertEqual(got, {"a": True, "b": True, "c": False, "d": False})

    def test_on_me_follows_board_user(self):
        for name, text in (("a", "Sam: x"), ("b", "Alex: x"), ("c", "me: x")):
            self.write(f"code/{name}/README.md", f"Status: waiting — {text}\n")
        with mock.patch.dict(os.environ, {"BOARD_USER": "sam"}):
            got = {n: r["on_me"] for n, r in self.by_name().items()}
        self.assertEqual(got, {"a": True, "b": False, "c": True})

    def test_flag_done_with_branch(self):
        self.init("code/r")
        self.commit("code/r", "README.md", "Status: done\n")
        self.git("code/r", "checkout", "-q", "-b", "feat")
        self.commit("code/r", "x.txt", "x\n")
        self.git("code/r", "checkout", "-q", "main")
        self.assertEqual(self.by_name()["r"]["flag"], "Marked done but has unmerged branches")


class FlagAndGroupTests(unittest.TestCase):
    DAY = 86400

    def test_flag_done_dirty(self):
        self.assertEqual(project_status.flag_of(row(status="done", marked_at=10, git=facts(10, dirty=2))),
                         "Marked done but has uncommitted changes")

    def test_flag_done_worktree(self):
        self.assertEqual(project_status.flag_of(row(status="done", marked_at=10, git=facts(10, worktrees=["x"]))),
                         "Marked done but has another worktree")

    def test_flag_precedence(self):
        r = row(status="done", marked_at=10, git=facts(10, dirty=1, unmerged=["b"], worktrees=["x"]))
        self.assertEqual(project_status.flag_of(r), "Marked done but has unmerged branches")

    def test_no_flag_when_not_done(self):
        self.assertIsNone(project_status.flag_of(row(status="to do", marked_at=10, git=facts(10, dirty=3))))

    def test_flag_stale_line(self):
        r = row(status="to do", marked_at=0, git=facts(15 * self.DAY))
        self.assertEqual(project_status.flag_of(r), "Status line older than the last commit")

    def test_no_flag_at_14_days(self):
        self.assertIsNone(project_status.flag_of(row(status="to do", marked_at=0, git=facts(14 * self.DAY))))

    def test_no_flag_unmarked_or_no_git(self):
        self.assertIsNone(project_status.flag_of(row(git=facts(99 * self.DAY))))
        self.assertIsNone(project_status.flag_of(row(status="done", marked_at=1, git=None)))

    def test_group_order_and_titles(self):
        g = project_status.group([])
        self.assertEqual([x["key"] for x in g], ["me", "others", "todo", "unmarked", "parked", "done"])
        self.assertEqual([x["title"] for x in g], ["Waiting on you", "Waiting on others", "To do", "Not marked",
                                                   "Parked", "Done for now"])
        self.assertEqual([x["fold"] for x in g], [False, False, False, False, True, True])

    def test_rows_land_in_groups(self):
        rows = [row("a", "waiting", on_me=True), row("b", "waiting"), row("c", "to do"), row("d"),
                row("e", "parked"), row("f", "done")]
        g = {x["key"]: [r["name"] for r in x["rows"]] for x in project_status.group(rows)}
        self.assertEqual(g, {"me": ["a"], "others": ["b"], "todo": ["c"], "unmarked": ["d"], "parked": ["e"], "done": ["f"]})

    def test_newest_first_within_group(self):
        rows = [row("old", "to do", marked_at=1), row("new", "to do", marked_at=5),
                row("u1", git=facts(3)), row("u2", git=None), row("u3", git=facts(7))]
        g = {x["key"]: [r["name"] for r in x["rows"]] for x in project_status.group(rows)}
        self.assertEqual(g["todo"], ["new", "old"])
        self.assertEqual(g["unmarked"], ["u3", "u1", "u2"])


class RouteTests(GitCase):
    @classmethod
    def setUpClass(cls):
        os.environ.update({"SITES_YAML": "/nonexistent/sites.yaml", "SERVICES_MD": "/nonexistent/SERVICES.md",
                           "BOARD_PASS": "pw", "BOARD_USER": "u", "DB_PATH": ":memory:", "BIND_ADDR": "127.0.0.1",
                           "PHONE_TOKEN": "ptok", "RATE_LIMIT_BURST": "1000", "NTFY_SESSIONS_URL": ""})
        import app as application
        from svc import web

        cls.app = application
        cls.server = web.serve_in_thread(application.app)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        super().setUp()
        self.write("code/a/README.md", "# A\nStatus: waiting — me: read it\n")
        self.write("code/b/README.md", "# B\nStatus: done\n")
        self.write("code/c/README.md", "# C\nStatus: to do — <img src=x onerror=alert(1)>\n")
        self.swap(self.app.board, "CODE_ROOT", self.root / "code")
        self.swap(self.app, "STATUS_IGNORE", self.root / "none.txt")
        self.swap(self.app, "workspace_data", lambda: {"projects": [
            {"key": "a", "sessions": [{"id": "s1", "title": "one", "last_active": 5},
                                      {"id": "s2", "title": "two", "last_active": 9}]}]})
        self.app._status_cache.clear()

    def swap(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, old)

    def get(self, path, login=("u", "pw")):
        import base64
        import urllib.error
        import urllib.request

        h = {}
        if login:
            h["Authorization"] = "Basic " + base64.b64encode(f"{login[0]}:{login[1]}".encode()).decode()
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, headers=h), timeout=10) as r:
                return r.status, r.read().decode(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), dict(e.headers)

    def test_status_needs_auth(self):
        self.assertEqual(self.get("/api/status", login=None)[0], 401)
        self.assertEqual(self.get("/status", login=None)[0], 401)

    def test_api_shape(self):
        import json

        status, body, headers = self.get("/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        data = json.loads(body)
        self.assertIsInstance(data["read_at"], int)
        self.assertEqual([g["key"] for g in data["groups"]], ["me", "others", "todo", "unmarked", "parked", "done"])
        me = data["groups"][0]["rows"][0]
        self.assertEqual((me["name"], me["text"], me["git"]), ("a", "me: read it", None))

    def test_last_session_joined(self):
        rows = {r["name"]: r for g in self.app.status_data()["groups"] for r in g["rows"]}
        self.assertEqual(rows["a"]["last_session"]["id"], "s2")
        self.assertIsNone(rows["b"]["last_session"])

    def test_cached_for_60s(self):
        calls = []
        real = self.app.project_status.collect
        self.swap(self.app.project_status, "collect", lambda *a: calls.append(1) or real(*a))
        now = [1000.0]
        self.swap(self.app, "status_clock", lambda: now[0])
        self.app.status_data()
        now[0] += 59
        self.app.status_data()
        self.assertEqual(len(calls), 1)
        now[0] += 2
        self.assertEqual(self.app.status_data()["read_at"], 1061)
        self.assertEqual(len(calls), 2)

    def test_page_escapes_text(self):
        status, body, _ = self.get("/status")
        self.assertEqual(status, 200)
        self.assertIn("&lt;img src=x", body)
        self.assertNotIn("<img src=x", body)

    def test_page_folds_parked_and_done(self):
        body = self.get("/status")[1]
        self.assertIn("<details", body)
        self.assertIn("Done for now (1)", body)
        self.assertIn('href="/?s=s2"', body)

    def test_nav_links_status(self):
        for path in ("/", "/board", "/usage", "/paste", *(["/phone"] if (ROOT / "phone.py").is_file() else [])):
            self.assertIn('href="/status"', self.get(path)[1], path)


class ReviewFixTests(GitCase):
    def test_non_utf8_readme_does_not_break(self):
        self.init("code/r")
        (self.root / "code/r/README.md").write_bytes(b"# R\nStatus: to do \xe9t\xe9\n")
        self.git("code/r", "add", "-A")
        self.git("code/r", "commit", "-q", "-m", "caf\xe9")
        r = project_status.project_row(self.root / "code/r")
        self.assertEqual((r["status"], r["marked_from"]), ("to do", "commit"))

    def test_one_failing_project_keeps_the_rest(self):
        self.write("code/a/README.md", "Status: to do\n")
        self.write("code/b/README.md", "Status: done\n")
        real = project_status.project_row

        def boom(folder):
            if folder.name == "a":
                raise RuntimeError("x")
            return real(folder)

        with mock.patch.object(project_status, "project_row", boom):
            rows = project_status.collect(self.root / "code", set())
        self.assertEqual([(r["name"], r["status"]) for r in rows], [("a", None), ("b", "done")])

    def test_git_facts_do_not_touch_the_index(self):
        self.init("r")
        self.commit("r", "a.txt", "1\n")
        index = self.root / "r/.git/index"
        os.utime(index, (1_000_000, 1_000_000))
        self.write("r/a.txt", "1\n")  # same content, newer mtime: a plain git status would refresh the index
        os.utime(self.root / "r/a.txt", (2_000_000_000, 2_000_000_000))
        git_facts(self.root / "r")
        self.assertEqual(index.stat().st_mtime, 1_000_000)


if __name__ == "__main__":
    unittest.main()
