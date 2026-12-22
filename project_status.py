"""The Project status page: every folder under ~/code by its README `Status:` line, with read-only git facts.

Nothing here writes anywhere: git is only asked (log, status, branch, worktree list, blame, symbolic-ref, rev-parse).
The status line is what the last session wrote down; a README without one is Not marked, never a guess.
"""

import re
import subprocess
from pathlib import Path

import settings

GIT_TIMEOUT = 10  # seconds per git command; read at call time
STATUS_RE = re.compile(r"^\s*(?:\*\*)?Status:(?:\*\*)?\s*(waiting|to do|parked|done(?: for now)?)\b\s*(?:[—:-]\s*)?(.*)$",
                       re.IGNORECASE)
TEXT_MAX = 200
SUBJECT_MAX = 80
UNMERGED_MAX = 5


def parse_status(text: str) -> tuple[str, str | None, int] | None:
    """(word, text, 1-based line) of the first line that fits; lines that do not fit are skipped."""
    for n, line in enumerate(text.splitlines(), 1):
        m = STATUS_RE.match(line)
        if m:
            word = m.group(1).lower()
            word = "done" if word.startswith("done") else word
            rest = m.group(2).strip()[:TEXT_MAX].strip()
            return word, rest or None, n
    return None


def _git(repo: Path, *args: str) -> str | None:
    """stdout of a git command, or None when it fails, times out or git is missing."""
    try:
        # --no-optional-locks: `git status` must not refresh or lock the project's index (read-only, and a live
        # session's commit must never meet our index.lock). errors="replace": READMEs and subjects need not be UTF-8.
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return r.stdout if r.returncode == 0 else None


def is_repo(path: Path) -> bool:
    return (path / ".git").exists()


def default_branch(repo: Path) -> str | None:
    ref = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if ref and ref.strip():
        return ref.strip().removeprefix("origin/")
    for name in ("main", "master"):
        if _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{name}") is not None:
            return name
    return None


def worktrees(repo: Path) -> list[tuple[Path, str | None]]:
    """(path, branch) of every worktree, the main one first; branch None when detached."""
    out = _git(repo, "worktree", "list", "--porcelain")
    found: list[tuple[Path, str | None]] = []
    for block in (out or "").strip().split("\n\n"):
        path, branch = None, None
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = Path(line[len("worktree "):])
            elif line.startswith("branch "):
                branch = line[len("branch "):].removeprefix("refs/heads/")
        if path is not None:
            found.append((path, branch))
    return found


def git_facts(repo: Path) -> dict | None:
    """Last commit, changed-file count, unmerged branches (max 5), extra worktrees. None when not a git repo."""
    if not is_repo(repo):
        return None
    facts = {"last_commit_at": None, "last_subject": None, "dirty": 0, "unmerged": [], "worktrees": []}
    log = _git(repo, "log", "-1", "--format=%ct%x00%s")
    if log and "\x00" in log:
        ts, subject = log.rstrip("\n").split("\x00", 1)
        facts["last_commit_at"] = int(ts)
        facts["last_subject"] = subject[:SUBJECT_MAX]
    status = _git(repo, "status", "--porcelain")
    facts["dirty"] = len([line for line in (status or "").splitlines() if line.strip()])
    default = default_branch(repo)
    if default:
        merged = _git(repo, "branch", "--no-merged", default, "--format=%(refname:short)")
        facts["unmerged"] = [b for b in (merged or "").split() if b][:UNMERGED_MAX]
    facts["worktrees"] = [p.name for p, _ in worktrees(repo)[1:]]
    return facts


def marked(path: Path, line: int) -> tuple[int | None, str | None]:
    """When the status line at `line` of path/README.md was written: its commit time, else the file's mtime."""
    readme = path / "README.md"
    blame = _git(path, "blame", "-L", f"{line},{line}", "--porcelain", "--", "README.md")
    if blame:
        first = blame.split(maxsplit=1)[0] if blame.strip() else ""
        if first and set(first) != {"0"}:
            for row in blame.splitlines():
                if row.startswith("committer-time "):
                    return int(row.split()[1]), "commit"
    try:
        return int(readme.stat().st_mtime), "uncommitted"
    except OSError:
        return None, None


# ---- every project under ~/code ----

STALE_AFTER = 14 * 86400  # a status line this much older than the last commit is likely stale
def on_me(text: str | None) -> bool:
    """A waiting line addressed to you: it starts with "me" or the board's user name (BOARD_USER)."""
    if not text:
        return False
    name = re.escape(settings.board_user())
    return bool(re.match(rf"^({name}|me)\b", text, re.IGNORECASE))
GROUPS = (("me", "Waiting on you", False), ("others", "Waiting on others", False), ("todo", "To do", False),
          ("unmarked", "Not marked", False), ("parked", "Parked", True), ("done", "Done for now", True))


def read_ignore(path: Path) -> set[str]:
    """Folder names to leave out, one per line; blank lines and # comments skipped. A missing file ignores nothing."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return set()
    return {line.strip() for line in lines if line.strip() and not line.strip().startswith("#")}


def _read_line(folder: Path) -> tuple[str, str | None, int] | None:
    try:
        return parse_status((folder / "README.md").read_text(errors="replace"))
    except OSError:
        return None


def flag_of(row: dict) -> str | None:
    git = row.get("git")
    if not git:
        return None
    if row.get("status") == "done":
        if git["unmerged"]:
            return "Marked done but has unmerged branches"
        if git["dirty"]:
            return "Marked done but has uncommitted changes"
        if git["worktrees"]:
            return "Marked done but has another worktree"
    if row.get("marked_at") is not None and git["last_commit_at"] is not None \
            and git["last_commit_at"] - row["marked_at"] > STALE_AFTER:
        return "Status line older than the last commit"
    return None


def project_row(folder: Path) -> dict:
    """One project: the newest status line across its worktrees, its git facts and its flag."""
    row = {"name": folder.name, "status": None, "on_me": False, "text": None, "marked_at": None, "marked_from": None,
           "branch": None, "flag": None, "git": git_facts(folder)}
    if row["git"] is None:
        copies = [(folder, None)]
        default = None
    else:
        copies = worktrees(folder) or [(folder, None)]
        default = default_branch(folder)
    best = None
    for path, branch in copies:
        found = _read_line(path)
        if not found:
            continue
        when, source = marked(path, found[2])
        if best is None or (when or 0) > (best[1] or 0):
            best = (found, when, source, path, branch)
    if best:
        (word, text, _line), when, source, path, branch = best
        row.update(status=word, text=text, marked_at=when, marked_from=source,
                   on_me=word == "waiting" and on_me(text),
                   branch=branch if branch and branch != default else None)
    row["flag"] = flag_of(row)
    return row


def collect(code_root: Path, ignore: set[str]) -> list[dict]:
    """Every folder directly under code_root with a README.md or .git, sorted by name. A folder whose .git is a file
    is a worktree of another repo: its main project's row counts it."""
    from concurrent.futures import ThreadPoolExecutor

    try:
        entries = sorted(code_root.iterdir())
    except OSError:
        return []
    folders = [p for p in entries if p.is_dir() and not p.name.startswith(".") and p.name not in ignore
               and not (p / ".git").is_file() and ((p / "README.md").is_file() or (p / ".git").is_dir())]
    def safe_row(folder: Path) -> dict:
        try:
            return project_row(folder)
        except Exception:  # one odd folder must not take the page down: list it with nothing known
            return {"name": folder.name, "status": None, "on_me": False, "text": None, "marked_at": None,
                    "marked_from": None, "branch": None, "flag": None, "git": None}

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(safe_row, folders))


def _key(row: dict) -> str:
    status = row.get("status")
    if status == "waiting":
        return "me" if row.get("on_me") else "others"
    return {"to do": "todo", "parked": "parked", "done": "done"}.get(status, "unmarked")


def group(rows: list[dict]) -> list[dict]:
    """The six groups in page order, each newest first (Not marked by last commit). Empty groups are kept."""
    out = [{"key": k, "title": t, "fold": f, "rows": []} for k, t, f in GROUPS]
    by_key = {g["key"]: g for g in out}
    for r in rows:
        by_key[_key(r)]["rows"].append(r)
    for g in out:
        if g["key"] == "unmarked":
            g["rows"].sort(key=lambda r: -((r.get("git") or {}).get("last_commit_at") or 0))
        else:
            g["rows"].sort(key=lambda r: -(r.get("marked_at") or 0))
    return out
