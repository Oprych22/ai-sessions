"""Read what a session changed in its git folder. Read-only git, never raises.

changes() feeds the per-session Changes page; parse_diff() is pure.
"""

import os
import subprocess

MAX_LINES = 5000  # total diff lines rendered across all files, then truncated=True
UNTRACKED_MAX_LINES = 200
UNTRACKED_MAX_BYTES = 200_000
MAX_COMMITS = 100
UNTRACKED_MAX_ENTRIES = 200
GIT_TIMEOUT = 5


def _git(cwd, *args):
    """Run git read-only in cwd; stdout text, or None on any failure."""
    cmd = ["git", "-C", cwd, "-c", "core.quotePath=false", "-c", "core.fsmonitor=false", "--no-pager", *args]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if p.returncode != 0:
        return None
    return p.stdout.decode("utf-8", errors="replace")


def _new_file(path):
    return {"path": path, "old_path": None, "binary": False, "added": 0, "removed": 0, "lines": []}


def _header_path(rest):
    """Path from the text after 'diff --git a/'. Ambiguous with spaces; handles the same-path case."""
    n = (len(rest) - 3) // 2
    if n > 0 and rest[n:n + 3] == " b/" and rest[:n] == rest[n + 3:]:
        return rest[:n]
    i = rest.rfind(" b/")
    return rest[i + 3:] if i >= 0 else rest


_ESC = {"t": 9, "n": 10, "r": 13, "a": 7, "b": 8, "f": 12, "v": 11, '"': 34, "\\": 92}


def _quoted_end(s):
    """Index just past the closing quote of s (which starts with a quote), or -1."""
    i = 1
    while i < len(s):
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == '"':
            return i + 1
        i += 1
    return -1


def _unquote(tok):
    """Undo git's C-style quoting of a path: \\t \\n \\" \\\\ and octal \\NNN bytes (UTF-8)."""
    if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
        tok = tok[1:-1]
    out = bytearray()
    i = 0
    while i < len(tok):
        c = tok[i]
        if c == "\\" and i + 1 < len(tok):
            n = tok[i + 1]
            if n in "01234567":
                j = i + 1
                while j < len(tok) and j < i + 4 and tok[j] in "01234567":
                    j += 1
                out.append(int(tok[i + 1:j], 8) & 0xFF)
                i = j
                continue
            if n in _ESC:
                out.append(_ESC[n])
                i += 2
                continue
        out += c.encode("utf-8")
        i += 1
    return out.decode("utf-8", errors="replace")


def _b_path(tok):
    """Path from a 'b/...' token, quoted or not; None for /dev/null."""
    tok = tok.split("\t")[0] if not tok.startswith('"') else tok
    p = _unquote(tok) if tok.startswith('"') else tok
    return p[2:] if p.startswith("b/") else None


def _diff_header_path(rest):
    """Path from the text after 'diff --git '."""
    if rest.startswith('"'):
        end = _quoted_end(rest)
        if end > 0:
            return _b_path(rest[end:].strip()) or ""
    i = rest.find(' "b/')
    if i >= 0:
        return _b_path(rest[i + 1:]) or ""
    if rest.startswith("a/"):
        return _header_path(rest[2:])
    return rest


def parse_diff(text):
    files = []
    cur = None
    in_hunk = False
    for raw in text.split("\n"):
        if raw.startswith("diff --git "):  # content lines always carry a prefix char, so this is a header
            cur = _new_file(_diff_header_path(raw[len("diff --git "):]))
            files.append(cur)
            in_hunk = False
            continue
        if cur is None:
            continue
        if in_hunk and raw[:1] in (" ", "+", "-", "\\", ""):
            if raw.startswith("+"):
                cur["added"] += 1
                cur["lines"].append(("add", raw[1:]))
            elif raw.startswith("-"):
                cur["removed"] += 1
                cur["lines"].append(("del", raw[1:]))
            elif raw.startswith("\\"):
                continue
            elif raw == "":
                continue  # trailing newline, not a context line
            else:
                cur["lines"].append(("ctx", raw[1:]))
            continue
        if raw.startswith("@@"):
            in_hunk = True
            cur["lines"].append(("hunk", raw))
        elif raw.startswith("+++ "):
            p = _b_path(raw[4:])
            if p:
                cur["path"] = p
        elif raw.startswith("rename from "):
            cur["old_path"] = _unquote(raw[len("rename from "):])
        elif raw.startswith("rename to "):
            cur["path"] = _unquote(raw[len("rename to "):])
        elif raw.startswith("Binary files ") or raw.startswith("GIT binary patch"):
            cur["binary"] = True
    return files


def _cap(files, budget):
    """Trim to a shared line budget. Returns (files, budget_left, truncated)."""
    out = []
    truncated = False
    for f in files:
        if budget <= 0:
            truncated = True
            break
        if len(f["lines"]) > budget:
            f = {**f, "lines": f["lines"][:budget]}
            truncated = True
        budget -= len(f["lines"])
        out.append(f)
    return out, budget, truncated


def _untracked(cwd, budget):
    """(entries, entries_beyond_cap, budget_left, truncated). Shown lines count against the budget."""
    out = _git(cwd, "ls-files", "--others", "--exclude-standard", "-z")
    paths = [p for p in (out or "").split("\0") if p]
    res = []
    truncated = False
    for path in paths[:UNTRACKED_MAX_ENTRIES]:
        lines = _read_small_text(os.path.join(cwd, path))
        if lines is not None:
            if len(lines) > budget:
                lines = None
                truncated = True
            else:
                budget -= len(lines)
        res.append({"path": path, "lines": lines})
    return res, max(0, len(paths) - UNTRACKED_MAX_ENTRIES), budget, truncated


def _read_small_text(full):
    try:
        if os.path.islink(full) or not os.path.isfile(full) or os.path.getsize(full) > UNTRACKED_MAX_BYTES:
            return None
        with open(full, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if b"\0" in data:
        return None
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines if len(lines) < UNTRACKED_MAX_LINES else None


def _result(ok, reason=None):
    return {"ok": ok, "reason": reason, "branch": None, "uncommitted": None, "untracked": [], "untracked_more": 0, "commits": [], "truncated": False}


def changes(cwd, since, until, live):
    if not cwd or not os.path.isdir(cwd):
        return _result(False, "folder is gone")
    if _git(cwd, "rev-parse", "--is-inside-work-tree") is None:
        return _result(False, "not a git repo")
    r = _result(True)
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    if branch is None:  # no commits yet
        branch = _git(cwd, "symbolic-ref", "-q", "--short", "HEAD")
    r["branch"] = branch.strip() if branch else None
    has_head = _git(cwd, "rev-parse", "--verify", "-q", "HEAD") is not None
    budget = MAX_LINES

    if live:
        r["uncommitted"] = []
        if has_head:
            files = parse_diff(_git(cwd, "diff", "HEAD", "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "-M") or "")
            r["uncommitted"], budget, t = _cap(files, budget)
            r["truncated"] |= t
        r["untracked"], r["untracked_more"], budget, t = _untracked(cwd, budget)
        r["truncated"] |= t

    if has_head:
        args = ["log", "--no-color", f"-n{MAX_COMMITS}", "--format=%H%x1f%s%x1f%cI", "-z"]
        if since:
            args.append(f"--since={since}")
        if until and not live:
            args.append(f"--until={until}")
        log = _git(cwd, *args) or ""
        for rec in log.split("\0"):
            rec = rec.strip("\n")
            parts = rec.split("\x1f")
            if len(parts) != 3:
                continue
            sha, subject, when = parts
            if budget <= 0:
                r["truncated"] = True
                r["commits"].append({"sha": sha, "subject": subject, "when": when, "files": []})
                continue
            files = parse_diff(_git(cwd, "show", "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "-M", "--format=", sha) or "")
            files, budget, t = _cap(files, budget)
            r["truncated"] |= t
            r["commits"].append({"sha": sha, "subject": subject, "when": when, "files": files})
    return r
