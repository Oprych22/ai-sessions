"""Usage scanner: counts once per message id, reads only what grew, leaves a half-written line for next time."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from svc import db  # noqa: E402
import usage  # noqa: E402


def assistant(mid, model, ts, block, **u):
    base = {"input_tokens": 2, "output_tokens": 100, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 50,
            "output_tokens_details": {"thinking_tokens": 10}}
    base.update(u)
    return json.dumps({"type": "assistant", "timestamp": ts, "message": {"id": mid, "model": model, "usage": base, "content": [block]}}) + "\n"


def user(content, ts):
    return json.dumps({"type": "user", "timestamp": ts, "message": {"role": "user", "content": content}}) + "\n"


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "s.jsonl"
        self.conn = db.connect(":memory:")
        db.migrate(self.conn, ROOT / "migrations")

    def tearDown(self):
        self.tmp.cleanup()

    def test_counts_once_per_message_and_tools_per_block(self):
        text = (
            user("do a thing", "2026-10-01T10:00:00Z")
            + assistant("m1", "claude-opus-5-5", "2026-10-01T10:00:01Z", {"type": "thinking"})
            + assistant("m1", "claude-opus-5-5", "2026-10-01T10:00:02Z", {"type": "tool_use", "id": "t1"})
            + assistant("m1", "claude-opus-5-5", "2026-10-01T10:00:02Z", {"type": "tool_use", "id": "t2"})
            + user([{"type": "tool_result", "tool_use_id": "t1", "content": "boom", "is_error": True}], "2026-10-01T10:00:03Z")
            + user([{"type": "tool_result", "tool_use_id": "t2", "content": "ok"}], "2026-10-01T10:00:03Z")
            + assistant("m2", "claude-haiku-5-5", "2026-10-02T09:00:00Z", {"type": "text", "text": "done"}, output_tokens=7, cache_read_input_tokens=5000)
        )
        self.path.write_text(text)
        state, offset = usage.scan_file(self.path, usage.empty_state(), 0)
        self.assertEqual(offset, len(text.encode()))
        self.assertEqual(state["turns"], 2)
        self.assertEqual(state["tool_uses"], 2)
        self.assertEqual(state["tool_errors"], 1)
        self.assertEqual(state["prompts"], 1)
        self.assertEqual(state["models"]["claude-opus-5-5"]["out"], 100)
        self.assertEqual(state["models"]["claude-haiku-5-5"]["out"], 7)
        self.assertEqual(state["ctx"], 2 + 5000 + 50)
        self.assertEqual(state["ctx_model"], "claude-haiku-5-5")
        self.assertEqual(len(state["days"]), 2)
        self.assertEqual(state["first_at"], "2026-10-01T10:00:00Z")
        self.assertEqual(state["last_at"], "2026-10-02T09:00:00Z")

    def test_incremental_and_partial_line(self):
        first = user("hi", "2026-10-01T10:00:00Z") + assistant("m1", "m", "2026-10-01T10:00:01Z", {"type": "text", "text": "x"})
        self.path.write_text(first + '{"type":"assistant","half')
        state, offset = usage.scan_file(self.path, usage.empty_state(), 0)
        self.assertEqual(offset, len(first.encode()))  # the half line waits
        self.assertEqual(state["turns"], 1)
        rest = ' written"}\n' + assistant("m2", "m", "2026-10-01T10:00:05Z", {"type": "text", "text": "y"})
        with self.path.open("a") as fh:
            fh.write(rest)
        state, offset2 = usage.scan_file(self.path, state, offset)
        self.assertEqual(state["turns"], 2)  # the mended half line is junk JSON and is skipped, m2 counts
        self.assertEqual(offset2, self.path.stat().st_size)

    def test_refresh_uses_cache_and_restarts_on_shrink(self):
        self.path.write_text(user("hi", "2026-10-01T10:00:00Z") + assistant("m1", "m", "2026-10-01T10:00:01Z", {"type": "text", "text": "x"}))
        rows = [{"id": "11111111-2222-3333-4444-555555555555", "path": str(self.path)}]
        self.assertEqual(usage.refresh(self.conn, rows), 1)
        self.assertEqual(usage.refresh(self.conn, rows), 0)
        self.assertEqual(usage.load(self.conn)[rows[0]["id"]]["turns"], 1)
        self.path.write_text(assistant("m9", "m", "2026-10-03T10:00:01Z", {"type": "text", "text": "x"}))  # rewritten, shorter
        self.assertEqual(usage.refresh(self.conn, rows), 1)
        self.assertEqual(usage.load(self.conn)[rows[0]["id"]]["turns"], 1)
        self.assertEqual(list(usage.load(self.conn)[rows[0]["id"]]["models"]), ["m"])

    def test_summarise_prefers_cost_state_and_aggregate_sums(self):
        row = {"id": "a", "cost_usd": 3.0, "api_ms": 60000, "tool_ms": 0, "lines_added": 10, "lines_removed": 1, "prompts": 2,
               "model_usage": {"claude-opus-5-5": {"inputTokens": 10, "outputTokens": 200, "cacheReadInputTokens": 900, "cacheCreationInputTokens": 90, "thinkingTokens": 5, "costUSD": 3.0}},
               "cwd_short": "~/code/x", "title": "A", "live": False}
        state = usage.empty_state(); state.update(turns=4, tool_uses=3, prompts=2, ctx=500, days={"2026-10-01": {"out": 200, "turns": 4}}, last_at="2026-10-01T10:00:00Z")
        row["usage"] = usage.summarise(row, state)
        self.assertEqual(row["usage"]["output"], 200)
        self.assertAlmostEqual(row["usage"]["cache_hit"], 900 / 1000)
        self.assertEqual(row["usage"]["turns"], 4)
        rep = usage.aggregate([row], None)
        self.assertEqual(rep["totals"]["cost"], 3.0)
        self.assertEqual(rep["by_model"][0]["short"], "opus-5-5")
        self.assertEqual(rep["by_project"][0]["project"], "~/code/x")
        self.assertAlmostEqual(rep["sessions"][0]["usage"]["cost_per_prompt"], 1.5)
        day = next(d for d in rep["by_day"] if d["day"] == "2026-10-01")
        self.assertAlmostEqual(day["cost"], 3.0)
        # a 7-day range excludes a session last active in 2026-10-01
        self.assertEqual(usage.aggregate([row], 7)["totals"]["sessions"], 0)


if __name__ == "__main__":
    unittest.main()
