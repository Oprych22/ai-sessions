"""Token usage and activity per session, read incrementally from the transcripts.

Two sources, used for different things:
- Claude Code's own `cost-state` record (read by board.read_transcript from the file's tail): per-model tokens and
  cost in USD, API time, tool time, lines added/removed. Exact, cheap, and the figure Claude Code itself shows.
- The assistant/user lines themselves, scanned once from the last byte offset: per-day tokens, turns, tool calls,
  tool errors, typed prompts, and the context size of the latest call. Files are append-only, so after the first
  pass only what grew since is read. Each API response is written as one line per content block with the same
  message id and the same usage, so usage is counted once per id.
"""

import datetime
import json
import threading
import time
from pathlib import Path

from svc import db

USAGE_VERSION = 1
RECENT_IDS = 24
_lock = threading.Lock()
last_scan = {"at": None, "seconds": None, "files": 0, "bytes": 0}


def empty_state() -> dict:
    return {
        "v": USAGE_VERSION,
        "days": {},  # "YYYY-MM-DD" (local) -> {in, out, cr, cc, think, turns, prompts, tools}
        "models": {},  # model -> {in, out, cr, cc, think, turns}
        "turns": 0,
        "tool_uses": 0,
        "tool_errors": 0,
        "prompts": 0,
        "ctx": None,  # context size of the latest API call: input + cache read + cache creation
        "ctx_model": None,
        "first_at": None,
        "last_at": None,
        "recent_ids": [],
    }


def _local_day(ts: str) -> str | None:
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
    except (ValueError, AttributeError):
        return None


def _bump(bucket: dict, key: str, n: int) -> None:
    bucket[key] = bucket.get(key, 0) + n


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def apply_line(state: dict, line: dict) -> None:
    kind = line.get("type")
    ts = line.get("timestamp")
    day = _local_day(ts) if ts else None
    if kind == "assistant":
        msg = line.get("message") or {}
        content = msg.get("content") or []
        tools = sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_use")
        if tools:
            state["tool_uses"] += tools
            if day:
                _bump(state["days"].setdefault(day, {}), "tools", tools)
        mid = msg.get("id")
        usage = msg.get("usage") or {}
        if not usage or (mid and mid in state["recent_ids"]):
            return
        if mid:
            state["recent_ids"] = (state["recent_ids"] + [mid])[-RECENT_IDS:]
        model = msg.get("model") or "unknown"
        inp = int(usage.get("input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        cr = int(usage.get("cache_read_input_tokens") or 0)
        cc = int(usage.get("cache_creation_input_tokens") or 0)
        think = int(((usage.get("output_tokens_details") or {}).get("thinking_tokens")) or 0)
        for bucket in (state["models"].setdefault(model, {}), state["days"].setdefault(day, {}) if day else {}):
            _bump(bucket, "in", inp)
            _bump(bucket, "out", out)
            _bump(bucket, "cr", cr)
            _bump(bucket, "cc", cc)
            _bump(bucket, "think", think)
            _bump(bucket, "turns", 1)
        state["turns"] += 1
        state["ctx"] = inp + cr + cc
        state["ctx_model"] = model
        if ts:
            state["first_at"] = state["first_at"] or ts
            state["last_at"] = ts
    elif kind == "user":
        if line.get("isMeta") or line.get("isSidechain"):
            return
        content = (line.get("message") or {}).get("content")
        if isinstance(content, list):
            errors = sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error"))
            state["tool_errors"] += errors
        text = _text_of(content).lstrip()
        if text and not text.startswith("<") and not text.startswith("[Request interrupted"):
            state["prompts"] += 1
            if day:
                _bump(state["days"].setdefault(day, {}), "prompts", 1)
            if ts:
                state["first_at"] = state["first_at"] or ts
                state["last_at"] = ts


def scan_file(path: Path, state: dict, offset: int) -> tuple[dict, int]:
    """Apply every complete line from offset onwards; returns (state, new offset). A trailing partial line (Claude
    is mid-write) is left for next time."""
    with path.open("rb") as fh:
        fh.seek(offset)
        pos = offset
        while True:
            raw = fh.readline()
            if not raw:
                break
            if not raw.endswith(b"\n"):
                break
            pos += len(raw)
            if b'"assistant"' not in raw and b'"user"' not in raw:  # cheap pre-filter; the big snapshot lines skip json
                continue
            try:
                apply_line(state, json.loads(raw))
            except ValueError:
                continue
    return state, pos


def refresh(conn, rows: list[dict]) -> int:
    """Bring the usage table up to date for these transcript rows (board.scan_transcripts output). Returns how many
    files were read. Runs under a lock so the scanner thread and a page load never scan the same file twice."""
    if not _lock.acquire(blocking=False):
        return 0
    t0 = time.monotonic()
    read, read_bytes = 0, 0
    try:
        cached = {
            r["session_id"]: r for r in conn.execute("SELECT session_id, path, offset, size, data FROM usage")
        }
        for row in rows:
            path = Path(row.get("path") or "")
            if not path.is_file():
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            hit = cached.get(row["id"])
            if hit and hit["size"] == size and hit["path"] == str(path):
                continue
            state, offset = (json.loads(hit["data"]), hit["offset"]) if hit else (empty_state(), 0)
            if not hit or state.get("v") != USAGE_VERSION or size < offset or hit["path"] != str(path):
                state, offset = empty_state(), 0
            try:
                state, offset = scan_file(path, state, offset)
            except OSError:
                continue
            read += 1
            read_bytes += max(0, offset - (hit["offset"] if hit and hit["path"] == str(path) else 0))
            conn.execute(
                "INSERT INTO usage (session_id, path, offset, size, updated_at, data) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id) DO UPDATE SET path=excluded.path, offset=excluded.offset, size=excluded.size,"
                " updated_at=excluded.updated_at, data=excluded.data",
                (row["id"], str(path), offset, size, db.now_iso(), json.dumps(state)),
            )
            conn.commit()
        last_scan.update(at=db.now_iso(), seconds=round(time.monotonic() - t0, 1), files=read, bytes=read_bytes)
    finally:
        _lock.release()
    return read


def load(conn) -> dict[str, dict]:
    """session_id -> usage state (without the bookkeeping fields)."""
    out = {}
    for r in conn.execute("SELECT session_id, data FROM usage"):
        state = json.loads(r["data"])
        state.pop("recent_ids", None)
        out[r["session_id"]] = state
    return out


# ---- per-session summary and page aggregates ----


def summarise(row: dict, state: dict | None) -> dict:
    """The usage cluster for one board row: Claude Code's figures first, scanned figures for what it lacks."""
    mu = row.get("model_usage") or {}
    inp = sum(m.get("inputTokens", 0) for m in mu.values())
    out = sum(m.get("outputTokens", 0) for m in mu.values())
    cr = sum(m.get("cacheReadInputTokens", 0) for m in mu.values())
    cc = sum(m.get("cacheCreationInputTokens", 0) for m in mu.values())
    think = sum(m.get("thinkingTokens", 0) for m in mu.values())
    state = state or {}
    if not mu and state.get("models"):  # old transcript without cost-state: fall back to the scan
        inp = sum(m.get("in", 0) for m in state["models"].values())
        out = sum(m.get("out", 0) for m in state["models"].values())
        cr = sum(m.get("cr", 0) for m in state["models"].values())
        cc = sum(m.get("cc", 0) for m in state["models"].values())
        think = sum(m.get("think", 0) for m in state["models"].values())
    context_in = inp + cr + cc
    models = sorted(mu or state.get("models", {}), key=lambda m: -(mu.get(m, {}).get("costUSD", 0) if mu else 0))
    return {
        "cost": row.get("cost_usd") or 0.0,
        "input": inp,
        "output": out,
        "cache_read": cr,
        "cache_create": cc,
        "thinking": think,
        "cache_hit": (cr / context_in) if context_in else None,
        "api_ms": row.get("api_ms") or 0,
        "tool_ms": row.get("tool_ms") or 0,
        "lines_added": row.get("lines_added") or 0,
        "lines_removed": row.get("lines_removed") or 0,
        "turns": state.get("turns", 0),
        "tool_uses": state.get("tool_uses", 0),
        "tool_errors": state.get("tool_errors", 0),
        "prompts": state.get("prompts") or row.get("prompts") or 0,
        "ctx": state.get("ctx"),
        "models": models,
        "model": models[0] if models else None,
        "model_usage": mu,
        "days": state.get("days", {}),
        "first_at": state.get("first_at") or row.get("started"),
        "last_at": state.get("last_at") or row.get("last_active"),
    }


def _short_model(name: str | None) -> str:
    return (name or "").replace("claude-", "") or "?"


def aggregate(sessions: list[dict], days: int | None) -> dict:
    """Everything the /usage page shows. `days` limits to sessions active in the last N days (None = all)."""
    cutoff = None
    if days:
        cutoff = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days)).isoformat()
    chosen = [s for s in sessions if not cutoff or (s["usage"]["last_at"] or "") >= cutoff]
    u = [s["usage"] for s in chosen]
    totals = {
        "sessions": len(chosen),
        "cost": sum(x["cost"] for x in u),
        "output": sum(x["output"] for x in u),
        "input": sum(x["input"] for x in u),
        "cache_read": sum(x["cache_read"] for x in u),
        "cache_create": sum(x["cache_create"] for x in u),
        "thinking": sum(x["thinking"] for x in u),
        "api_ms": sum(x["api_ms"] for x in u),
        "tool_ms": sum(x["tool_ms"] for x in u),
        "lines_added": sum(x["lines_added"] for x in u),
        "lines_removed": sum(x["lines_removed"] for x in u),
        "prompts": sum(x["prompts"] for x in u),
        "turns": sum(x["turns"] for x in u),
        "tool_uses": sum(x["tool_uses"] for x in u),
        "tool_errors": sum(x["tool_errors"] for x in u),
    }
    ctx_in = totals["input"] + totals["cache_read"] + totals["cache_create"]
    totals["cache_hit"] = totals["cache_read"] / ctx_in if ctx_in else None
    totals["cost_per_prompt"] = totals["cost"] / totals["prompts"] if totals["prompts"] else None

    # by day: tokens exact from the scan; cost apportioned from each session's own total by that day's output share
    by_day: dict[str, dict] = {}
    for s in chosen:
        x = s["usage"]
        session_out = sum(d.get("out", 0) for d in x["days"].values()) or 0
        for day, d in x["days"].items():
            b = by_day.setdefault(day, {"out": 0, "cr": 0, "cc": 0, "in": 0, "prompts": 0, "turns": 0, "tools": 0, "cost": 0.0, "sessions": 0})
            for k in ("out", "cr", "cc", "in", "prompts", "turns", "tools"):
                b[k] += d.get(k, 0)
            b["sessions"] += 1
            if session_out and x["cost"]:
                b["cost"] += x["cost"] * d.get("out", 0) / session_out
    today = datetime.date.today()
    span = days or (max(1, (today - min((datetime.date.fromisoformat(d) for d in by_day), default=today)).days + 1))
    span = min(span, 120)
    day_rows = []
    for i in range(span - 1, -1, -1):
        d = (today - datetime.timedelta(days=i)).isoformat()
        day_rows.append({"day": d, **by_day.get(d, {"out": 0, "cr": 0, "cc": 0, "in": 0, "prompts": 0, "turns": 0, "tools": 0, "cost": 0.0, "sessions": 0})})

    by_model: dict[str, dict] = {}
    for s in chosen:
        for m, mu in (s["usage"]["model_usage"] or {}).items():
            b = by_model.setdefault(m, {"model": m, "short": _short_model(m), "cost": 0.0, "in": 0, "out": 0, "cr": 0, "cc": 0, "think": 0, "sessions": 0})
            b["cost"] += mu.get("costUSD", 0)
            b["in"] += mu.get("inputTokens", 0)
            b["out"] += mu.get("outputTokens", 0)
            b["cr"] += mu.get("cacheReadInputTokens", 0)
            b["cc"] += mu.get("cacheCreationInputTokens", 0)
            b["think"] += mu.get("thinkingTokens", 0)
            b["sessions"] += 1
    model_rows = sorted(by_model.values(), key=lambda b: -b["cost"])
    for b in model_rows:
        b["share"] = b["cost"] / totals["cost"] if totals["cost"] else 0
        b["out_per_dollar"] = b["out"] / b["cost"] if b["cost"] else None

    by_project: dict[str, dict] = {}
    for s in chosen:
        x = s["usage"]
        b = by_project.setdefault(s["cwd_short"], {"project": s["cwd_short"], "sessions": 0, "cost": 0.0, "out": 0, "cr": 0, "prompts": 0, "lines_added": 0, "api_ms": 0, "tool_errors": 0, "tool_uses": 0})
        b["sessions"] += 1
        for k in ("cost", "lines_added", "api_ms", "prompts", "tool_errors", "tool_uses"):
            b[k] += x[k]
        b["out"] += x["output"]
        b["cr"] += x["cache_read"]
    project_rows = sorted(by_project.values(), key=lambda b: -b["cost"])
    for b in project_rows:
        b["cost_per_prompt"] = b["cost"] / b["prompts"] if b["prompts"] else None
        b["share"] = b["cost"] / totals["cost"] if totals["cost"] else 0

    ranked = sorted(chosen, key=lambda s: -s["usage"]["cost"])
    for s in ranked:
        x = s["usage"]
        x["cost_per_prompt"] = x["cost"] / x["prompts"] if x["prompts"] else None
        x["error_rate"] = x["tool_errors"] / x["tool_uses"] if x["tool_uses"] else None
    return {"days": days, "totals": totals, "by_day": day_rows, "by_model": model_rows, "by_project": project_rows, "sessions": ranked}
