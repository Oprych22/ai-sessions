"""shown.py against fixture transcripts in a throwaway ~/.claude and throwaway roots; never the real ones."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import board  # noqa: E402
import shown  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"
SID2 = "aaaaaaaa-2222-3333-4444-555555555555"
ART = "mcp__claude-artifacts__"
DOCS = "mcp__claude_ai_Claude_Docs__"


class ShownCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "code"
        self.root.mkdir()
        self.project = self.base / "claude" / "projects" / "-x"
        self.project.mkdir(parents=True)
        for target, name, value in ((board, "CLAUDE_DIR", self.base / "claude"), (shown, "ROOTS", [self.root])):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        shown.forget()
        self.n = 0

    def call(self, tool, given, at="2026-12-16T10:00:00Z", result="ok", error=False, cwd=None, done=None):
        """One tool call and its result (at `done`, default `at`), as two transcript lines. result=None leaves the call unanswered."""
        self.n += 1
        tid = f"toolu_{self.n}"
        use = {"type": "assistant", "timestamp": at, "cwd": cwd or str(self.root),
               "message": {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": tool, "input": given}]}}
        out = json.dumps(use) + "\n"
        if result is not None:
            block = {"type": "tool_result", "tool_use_id": tid, "content": result}
            if error:
                block["is_error"] = True
            out += json.dumps({"type": "user", "timestamp": done or at, "message": {"role": "user", "content": [block]}}) + "\n"
        return out

    def transcript(self, text, sid=SID):
        p = self.project / f"{sid}.jsonl"
        p.write_text(text)
        return p

    def file(self, name, data=b"x"):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return str(p)


class RecordedTests(ShownCase):
    def files(self, sid=SID):
        return shown.recorded(sid)["files"]

    def test_each_tool_is_recorded(self):
        self.transcript(self.call("Write", {"file_path": "/a/w.md", "content": ""})
                        + self.call("Edit", {"file_path": "/a/e.md", "old_string": "", "new_string": ""})
                        + self.call("Read", {"file_path": "/a/r.png"}, result=[{"type": "image"}])
                        + self.call("SendUserFile", {"files": ["/a/s1.png", "/a/s2.png"], "status": "normal"})
                        + self.call(ART + "publish_files", {"files": [{"as": "index.html", "path": "/a/p.html"}]})
                        + self.call("Bash", {"command": "cat /a/no.md"}))
        self.assertEqual({p: f["how"] for p, f in self.files().items()},
                         {"/a/w.md": "wrote", "/a/e.md": "edited", "/a/r.png": "read", "/a/s1.png": "sent",
                          "/a/s2.png": "sent", "/a/p.html": "sent"})

    def test_failed_call_left_out(self):
        self.transcript(self.call("Read", {"file_path": "/a/bad.md"}, error=True)
                        + self.call("Write", {"file_path": "/a/waiting.md"}, result=None))
        self.assertEqual(self.files(), {})

    def test_same_file_once(self):
        self.transcript(self.call("Write", {"file_path": "/a/x.md"}, "2026-12-16T10:00:00Z")
                        + self.call("Edit", {"file_path": "/a/x.md"}, "2026-12-16T10:30:00Z")
                        + self.call("Read", {"file_path": "/a/x.md"}, "2026-12-16T11:00:00Z"))
        self.assertEqual(self.files(), {"/a/x.md": {"how": "wrote", "at": "2026-12-16T11:00:00Z"}})

    def test_relative_path(self):
        self.transcript(self.call("Read", {"file_path": "docs/../PLAN.md"}, cwd="/a/b"))
        self.assertEqual(list(self.files()), ["/a/b/PLAN.md"])

    def test_malformed_input_is_ignored(self):
        self.transcript(self.call("Read", {"file_path": 7}) + self.call("SendUserFile", {"files": "x.md"})
                        + self.call("Read", "text") + '"tool_use"\n{"tool_use" broken\n'
                        + self.call("Read", {"file_path": "/a/ok.md"}))
        self.assertEqual(list(self.files()), ["/a/ok.md"])

    def test_subagent_files_included(self):
        self.transcript(self.call("Read", {"file_path": "/a/main.md"}))
        sub = self.project / SID / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-1.jsonl").write_text(self.call("Write", {"file_path": "/a/sub.md"}))
        self.assertEqual(set(self.files()), {"/a/main.md", "/a/sub.md"})

    def test_artifact(self):
        def made(url, title="Map"):
            return [{"type": "text", "text": json.dumps({"url": url, "title": title})}, {"type": "text", "text": "a note, not JSON"}]
        self.transcript(self.call(ART + "publish_version", {"content": ""}, result=made("https://claude.ai/artifact/abc"))
                        + self.call(ART + "edit_version", {"slug": "s"}, result=made("https://evil.example/artifact/x"))
                        + self.call(ART + "create_from_type", {"slug": "s"}, result="plain text")
                        + self.call(ART + "read_artifact", {"slug": "s"}, result=made("https://claude.ai/artifact/other")))
        self.assertEqual(shown.recorded(SID)["artifacts"],
                         {"https://claude.ai/artifact/abc": {"title": "Map", "at": "2026-12-16T10:00:00Z"}})

    def test_claude_doc(self):
        """A Docs result is JSON then prose, the link is under frame; only a doc's birth is a card, named from the call."""
        def made(url):
            got = {"verdict": "allow", "frame": {"slug": "s", "url": url, "artifactUrl": url}}
            return [{"type": "text", "text": json.dumps(got) + "\n\nThe doc's viewer is at " + url + " - open it NOW."}]
        born = {"batch": [], "container": {"kind": "project", "create": {"name": "Q3 plan", "doc": {"markdown": "# Q3"}}}}
        self.transcript(self.call(DOCS + "batch", born, result=made("https://claude.ai/artifact/doc1"))
                        + self.call(DOCS + "batch", {"batch": [], "container": {"kind": "project", "id": "x"}},
                                    result=made("https://claude.ai/artifact/edited"))
                        + self.call(DOCS + "read", {"ref": {"object": "project", "id": "x"}}, result=made("https://claude.ai/artifact/read"))
                        + self.call(DOCS + "batch", born, result=made("https://evil.example/doc"))
                        + self.call(DOCS + "batch", {"container": {"kind": "project", "create": {"doc": {}}}},
                                    result=made("https://claude.ai/artifact/untitled"), at="2026-12-16T10:05:00Z"))
        self.assertEqual(shown.recorded(SID)["artifacts"],
                         {"https://claude.ai/artifact/doc1": {"title": "Q3 plan", "at": "2026-12-16T10:00:00Z"},
                          "https://claude.ai/artifact/untitled": {"title": "Doc", "at": "2026-12-16T10:05:00Z"}})

    def test_unknown_or_malformed_id(self):
        for sid in (SID2, "../x", "*", ""):
            self.assertEqual(shown.recorded(sid), {"files": {}, "artifacts": {}})

    def test_incremental(self):
        first, second = self.call("Read", {"file_path": "/a/1.md"}), self.call("Read", {"file_path": "/a/2.md"})
        p = self.transcript(first + second[:40])
        self.assertEqual(list(self.files()), ["/a/1.md"])
        with p.open("a") as fh:
            fh.write(second[40:])
        with mock.patch.object(shown.json, "loads", wraps=json.loads) as loads:
            self.assertEqual(list(self.files()), ["/a/1.md", "/a/2.md"])
            self.assertEqual(loads.call_count, 2)  # the call and its result; nothing already read

    def test_shrunk_file_is_reread(self):
        p = self.transcript(self.call("Read", {"file_path": "/a/1.md"}) + self.call("Read", {"file_path": "/a/2.md"}))
        self.files()
        p.write_text(self.call("Read", {"file_path": "/a/3.md"}))
        self.assertEqual(list(self.files()), ["/a/3.md"])


class ShellTests(ShownCase):
    """Files a shell command made: named in the command or its output, and changed while the call ran."""

    def made(self, name, when):
        path = self.file(name)
        os.utime(path, (when, when))
        return path

    def test_file_named_by_a_command_or_its_output(self):
        t = 1797500000  # 2026-12-17T09:33:20Z
        shot = self.made("shots/a.png", t + 5)
        page = self.made("out/report.html", t + 9)
        self.made("old.md", t - 3600)
        self.transcript(self.call("Bash", {"command": f"python3 shoot.py {shot} && cat old.md"}, at="2026-12-17T09:33:20Z",
                                  done="2026-12-17T09:33:30Z")
                        + self.call("Bash", {"command": "make report"}, at="2026-12-17T09:33:20Z", done="2026-12-17T09:33:30Z",
                                    result=[{"type": "text", "text": "Saved to out/report.html (12 KB)"}]))
        self.assertEqual({p: f["how"] for p, f in shown.recorded(SID)["files"].items()}, {shot: "changed", page: "changed"})

    def test_changed_after_the_call_left_out(self):
        later = self.made("later.md", 1797500000 + 600)
        self.transcript(self.call("Bash", {"command": f"grep x {later}"}, at="2026-12-17T09:33:20Z"))
        self.assertEqual(shown.recorded(SID)["files"], {})

    def test_failed_or_missing_left_out(self):
        t = 1797500000
        bad = self.made("bad.png", t + 5)
        self.transcript(self.call("Bash", {"command": f"shoot {bad}"}, at="2026-12-17T09:33:20Z", error=True)
                        + self.call("Bash", {"command": "rm gone.png"}, at="2026-12-17T09:33:20Z"))
        self.assertEqual(shown.recorded(SID)["files"], {})

    def test_a_stronger_record_wins(self):
        t = 1797500000
        path = self.made("x.md", t + 5)
        self.transcript(self.call("Write", {"file_path": path}, at="2026-12-17T09:33:20Z")
                        + self.call("Bash", {"command": f"wc {path}"}, at="2026-12-17T09:33:20Z"))
        self.assertEqual(shown.recorded(SID)["files"][path]["how"], "wrote")


class ClearTests(ShownCase):
    """After /clear the list carries on from the conversation before it."""

    def derived(self, before, via="clear", sid=SID2):
        return json.dumps({"type": "derived-from", "v": 1, "sessionId": sid,
                           "sessions": [{"type": "claude_code_session", "id": before, "via": via}]}) + "\n"

    def test_files_from_before_clear(self):
        old, new = self.file("old.md"), self.file("new.md")
        self.transcript(self.call("Write", {"file_path": old}))
        self.transcript(self.derived(SID) + self.call("Write", {"file_path": new}), sid=SID2)
        self.assertEqual(set(shown.recorded(SID2)["files"]), {old, new})
        self.assertEqual(set(shown.recorded(SID)["files"]), {old})  # never forwards
        self.assertEqual(shown.read(SID2, old)[0], "markdown")

    def test_only_clear_and_no_loops(self):
        self.transcript(self.derived(SID2, sid=SID) + self.call("Write", {"file_path": "/a/one.md"}))
        self.transcript(self.derived(SID, sid=SID2) + self.call("Write", {"file_path": "/a/two.md"}), sid=SID2)
        self.assertEqual(set(shown.recorded(SID2)["files"]), {"/a/one.md", "/a/two.md"})
        self.transcript(self.derived(SID, via="compact") + self.call("Write", {"file_path": "/a/two.md"}), sid=SID2)
        self.assertEqual(set(shown.recorded(SID2)["files"]), {"/a/two.md"})


class ListingTests(ShownCase):
    def test_listing(self):
        old, new, gone = self.file("docs/old.md"), self.file("new.png"), self.file("gone.html")
        hidden, code = self.file(".git/x.md"), self.file("app.py")
        outside = self.base / "outside.md"
        outside.write_text("x")
        self.transcript(
            self.call("Write", {"file_path": old}, "2026-12-16T10:00:00Z") + self.call("Read", {"file_path": new}, "2026-12-16T12:00:00Z")
            + self.call("Read", {"file_path": gone}, "2026-12-16T11:00:00Z")
            + "".join(self.call("Read", {"file_path": str(p)}) for p in (hidden, code, outside))
            + self.call(ART + "publish_version", {}, "2026-12-16T11:30:00Z",
                        result=[{"type": "text", "text": '{"url": "https://claude.ai/artifact/a", "title": "Map"}'}]))
        os.unlink(gone)
        got = shown.listing(SID)
        self.assertEqual(got["more"], 0)
        self.assertEqual([i.get("name") or i["title"] for i in got["items"]], ["new.png", "Map", "gone.html", "old.md"])
        self.assertEqual(got["items"][0], {"type": "file", "path": new, "name": "new.png", "folder": str(self.root), "kind": "image",
                                           "how": "read", "at": "2026-12-16T12:00:00Z", "gone": False, "v": os.stat(new).st_mtime_ns})
        self.assertEqual(got["items"][1], {"type": "artifact", "url": "https://claude.ai/artifact/a", "title": "Map", "at": "2026-12-16T11:30:00Z"})
        self.assertEqual((got["items"][2]["gone"], got["items"][2]["v"]), (True, 0))

    def test_listing_stops_at_the_limit(self):
        self.transcript("".join(self.call("Read", {"file_path": self.file(f"{n}.md")}) for n in range(61)))
        got = shown.listing(SID)
        self.assertEqual((len(got["items"]), got["more"]), (60, 1))

    def test_same_file_edited_many_times_is_one_card(self):
        path = self.file("PLAN.md")
        self.transcript("".join(self.call("Edit", {"file_path": path}, f"2026-12-16T10:0{n}:00Z") for n in range(10)))
        items = shown.listing(SID)["items"]
        self.assertEqual([(i["how"], i["at"]) for i in items], [("edited", "2026-12-16T10:09:00Z")])


class ReadTests(ShownCase):
    def read_calls(self, *paths, sid=SID):
        self.transcript("".join(self.call("Read", {"file_path": str(p)}) for p in paths), sid)

    def test_read(self):
        path = self.file("a.md", b"# Hi")
        self.read_calls(path)
        self.assertEqual(shown.read(SID, path), ("markdown", b"# Hi"))

    def test_read_refuses(self):
        outside, env = self.base / "outside.md", self.root / ".env"
        outside.write_text("secret")
        env.write_text("secret")
        untouched, other, in_git = self.file("untouched.md"), self.file("other.md"), self.file(".git/x.md")
        link_out, link_env = self.root / "notes.md", self.root / "env.md"
        link_out.symlink_to(outside)
        link_env.symlink_to(env)
        self.read_calls(outside, in_git, link_out, link_env)
        self.read_calls(other, sid=SID2)
        for path in (untouched, other, str(outside), in_git, str(link_out), str(link_env), "", "a.md"):
            with self.subTest(path), self.assertRaises(LookupError):
                shown.read(SID, path)

    def test_read_limits(self):
        big, fake, gone, folder = self.file("big.png"), self.file("fake.pdf", b"x" * 1024 + b"%PDF-"), self.file("gone.md"), self.root / "dir.md"
        real = self.file("real.pdf", b"junk\n%PDF-1.7")
        os.truncate(big, 20 * 1024 * 1024 + 1)
        os.unlink(gone)
        folder.mkdir()
        self.read_calls(big, fake, gone, folder, real)
        with self.assertRaisesRegex(ValueError, "^too big$"):
            shown.read(SID, big)
        with self.assertRaisesRegex(ValueError, "^not a PDF$"):
            shown.read(SID, fake)
        for path in (gone, str(folder)):
            with self.assertRaises(FileNotFoundError):
                shown.read(SID, path)
        self.assertEqual(shown.read(SID, real)[0], "pdf")
        os.truncate(big, 20 * 1024 * 1024)
        self.assertEqual(len(shown.read(SID, big)[1]), 20 * 1024 * 1024)

    def test_read_does_not_wait_on_a_pipe(self):
        pipe = self.root / "pipe.md"
        os.mkfifo(pipe)
        self.read_calls(pipe)
        with self.assertRaises(FileNotFoundError):
            shown.read(SID, str(pipe))


class MarkdownTests(unittest.TestCase):
    def test_markdown(self):
        out = shown.markdown("<script>x</script>\n\n[a](javascript:alert(1)) [b](https://x.example/)\n\n| h |\n|---|\n| c |\n\n~~old~~")
        self.assertIn("&lt;script&gt;", out)
        self.assertNotIn("<script", out)
        self.assertNotIn('href="javascript', out)
        self.assertIn('<a href="https://x.example/" target="_blank" rel="noopener noreferrer">b</a>', out)
        self.assertIn("<table>", out)
        self.assertIn("<s>old</s>", out)

    def test_very_long_markdown_is_plain_text(self):  # formatting it takes seconds, in the process that carries the terminal
        with mock.patch.object(shown._md, "render", side_effect=AssertionError("formatted")):
            out = shown.markdown("# <b>x</b>\n" * 100_000)
        self.assertTrue(out.startswith("<pre># &lt;b&gt;x&lt;/b&gt;\n"))
        self.assertIn("<h1>", shown.markdown("# x\n" * 1000))

    def test_links_that_lead_nowhere_are_not_links(self):
        out = shown.markdown("[a](docs/x.md) [b](#part) [c](/end) [d](mailto:a@example.com)")
        self.assertEqual(out.count("href="), 1)
        self.assertIn('href="mailto:a@example.com"', out)


if __name__ == "__main__":
    unittest.main()
