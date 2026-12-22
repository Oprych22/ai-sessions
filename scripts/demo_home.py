#!/usr/bin/env python3
"""A made-up home for tests and pictures: three invented projects, eight sessions, one in every state the board shows.

    python3 scripts/demo_home.py DIR            # write DIR/home (code, .claude, keys), DIR/board.db and DIR/demo.env
    python3 scripts/demo_home.py DIR --live     # the same, then a demo tmux server whose windows stand in for Claude
    python3 scripts/demo_home.py DIR --stop     # kill that tmux server

Then run a board on it, beside (never instead of) a real one:

    env $(cat DIR/demo.env | xargs) python3 app.py

Nothing in it is real: no session, prompt, project name or path from anyone's computer. DIR is wiped and rebuilt
each time. The tmux server lives under DIR/tmux (TMUX_TMPDIR), so it never touches your own tmux sessions, and the
"claude" processes are scripts/demo_claude.py, which only print a pretend screen and sleep.
"""

import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))

from svc import db  # noqa: E402

PROJECTS = {
    "bakery-site": {
        "index.html": "<!doctype html>\n<title>Corner Bakery</title>\n<h1>Corner Bakery</h1>\n<p>Bread, buns and birthday cakes.</p>\n<footer></footer>\n",
        "style.css": "body { font-family: Georgia, serif; margin: 2rem; }\n",
        "README.md": "# Corner Bakery\n\nThe bakery's one-page site.\n\nStatus: to do — opening hours in the footer\n",
    },
    "garden-planner": {
        "planner.py": 'BEDS = ["front", "back", "greenhouse"]\n\n\ndef sow_by(crop, last_frost):\n    return last_frost\n',
        "test_planner.py": "import planner\n\n\ndef test_beds():\n    assert len(planner.BEDS) == 3\n",
        "README.md": "# Garden planner\n\nWhat to sow in which bed, and when.\n\nStatus: waiting — me: check the frost dates\n",
    },
    "tide-tables": {
        "tides.py": "import csv\n\n\ndef read(path):\n    with open(path) as fh:\n        return list(csv.DictReader(fh))\n",
        "harbour.csv": "date,high,low\n2026-12-01,06:12,12:30\n2026-12-02,06:58,13:14\n",
        "README.md": "# Tide tables\n\nDaily high and low water from the harbour's CSV.\n\nStatus: to do — spring and neap chart\n",
    },
}

# The uncommitted change the busy session is making, so the Diff panel has something to show.
CHANGE = ("bakery-site", "index.html", "<footer></footer>",
          "<footer>\n  <p>Open Tuesday to Saturday, 7am to 3pm. Sundays 8am to noon.</p>\n</footer>")

SESSIONS = [
    {"id": "d0000000-0000-4000-8000-000000000001", "project": "bakery-site", "state": "busy", "window": "bakery-site",
     "title": "Add the opening hours to the footer", "ago": 25,
     "prompts": ["Put the opening hours in the footer: Tuesday to Saturday 7 to 3, Sundays 8 to noon.",
                 "Keep it one line on a phone if it fits."]},
    {"id": "d0000000-0000-4000-8000-000000000002", "project": "garden-planner", "state": "idle", "window": "garden-planner",
     "title": "Sowing calendar from the last frost date", "ago": 50,
     "prompts": ["Work out sowing dates from the last frost date for each crop.", "Show me the table for beans."]},
    {"id": "d0000000-0000-4000-8000-000000000003", "project": "tide-tables", "state": "waiting", "window": "tide-tables",
     "title": "Parse the harbour CSV into daily tables", "ago": 15,
     "prompts": ["Read harbour.csv and write one table per day with high and low water."]},
    {"id": "d0000000-0000-4000-8000-000000000004", "project": "garden-planner", "state": "shell", "window": "garden-tests",
     "title": "Run the tests and fix what fails", "ago": 90,
     "prompts": ["Run the test suite and fix anything that fails."]},
    {"id": "d0000000-0000-4000-8000-000000000005", "project": "tide-tables", "state": "starting", "window": "tide-chart",
     "title": "Chart of spring and neap tides", "ago": 60 * 26,
     "prompts": ["Draw a chart of spring and neap tides for December."]},
    {"id": "d0000000-0000-4000-8000-000000000006", "project": "bakery-site", "state": "ended", "window": "bakery-photos",
     "title": "Make the cake photos smaller", "ago": 60 * 5,
     "prompts": ["The cake photos are 4 MB each. Make them small enough for a phone."]},
    {"id": "d0000000-0000-4000-8000-000000000007", "project": "garden-planner", "state": "auto_closed", "window": "garden-beds",
     "title": "Rename plots to beds everywhere", "ago": 60 * 30,
     "prompts": ["We call them beds, not plots. Rename it everywhere."]},
    {"id": "d0000000-0000-4000-8000-000000000008", "project": "tide-tables", "state": "hidden", "window": "tide-csv",
     "title": "Try a different CSV reader", "ago": 60 * 50,
     "prompts": ["Is there a faster way to read the CSV than DictReader?"]},
]

LIVE = {"busy": "busy", "idle": "idle", "waiting": "waiting", "shell": "shell"}

SCREENS = {
    "busy": "\n> Put the opening hours in the footer: Tuesday to Saturday 7 to 3, Sundays 8 to noon.\n\n"
            "  Read index.html\n  Update index.html (+3 -1)\n\n"
            "* Checking the footer on a narrow screen...  (esc to interrupt)\n",
    "idle": "\n> Show me the table for beans.\n\n"
            "  crop    sow indoors   plant out\n  beans   10 April      15 May\n\n"
            "  Beans go out a week after the last frost.\n\n> ",
    "waiting": "\n> Read harbour.csv and write one table per day with high and low water.\n\n"
               "  Bash(python3 tides.py harbour.csv)\n\n"
               "  Do you want to proceed?\n  > 1. Yes\n    2. Yes, and don't ask again for python3 commands\n    3. No\n",
    "shell": "\n> Run the test suite and fix anything that fails.\n\n  Bash(python3 -m pytest -q)\n"
             "  Running...\n",
    "starting": "\n  Do you trust the files in this folder?\n\n  > 1. Yes, proceed\n    2. No, exit\n",
}


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _slug(path: Path) -> str:
    return str(path).replace("/", "-").replace(".", "-")


def _git(cwd: Path, *args: str, when: datetime | None = None) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "Demo", "GIT_AUTHOR_EMAIL": "demo@example.com",
           "GIT_COMMITTER_NAME": "Demo", "GIT_COMMITTER_EMAIL": "demo@example.com"}
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when.isoformat()
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=env)


def _transcript(s: dict, cwd: Path, now: datetime) -> str:
    """Claude Code's transcript lines, only the kinds the board and the side panel read."""
    t = now - timedelta(minutes=s["ago"]) - timedelta(minutes=4 * len(s["prompts"]))
    base = {"cwd": str(cwd), "sessionId": s["id"], "entrypoint": "cli", "version": "2.1.325"}
    lines, n = [], 0
    for i, prompt in enumerate(s["prompts"]):
        lines.append({**base, "type": "user", "timestamp": _iso(t), "message": {"role": "user", "content": prompt}})
        t += timedelta(minutes=1)
        if s["state"] == "busy" and i == 0:
            for tool, given in (("Read", {"file_path": str(cwd / "index.html")}),
                                ("Edit", {"file_path": str(cwd / "index.html"), "old_string": CHANGE[2], "new_string": CHANGE[3]})):
                n += 1
                lines.append({**base, "type": "assistant", "timestamp": _iso(t), "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": f"toolu_demo{n}", "name": tool, "input": given}]}})
                lines.append({**base, "type": "user", "timestamp": _iso(t), "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": f"toolu_demo{n}", "content": "ok"}]}})
        lines.append({**base, "type": "assistant", "timestamp": _iso(t),
                      "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}})
        t += timedelta(minutes=3)
    lines.append({"type": "ai-title", "aiTitle": s["title"], "sessionId": s["id"]})
    lines.append({"type": "cost-state", "totalCostUSD": round(0.15 * len(s["prompts"]) + 0.04 * s["ago"] % 1, 2),
                  "totalLinesAdded": 3 * len(s["prompts"]), "totalLinesRemoved": len(s["prompts"])})
    return "".join(json.dumps(line) + "\n" for line in lines)


def build(root: Path, now: datetime | None = None) -> dict:
    """Write the made-up home under `root` (wiped first). Returns its paths."""
    root = Path(root).resolve()
    if (root / "tmux").exists():
        stop_live(root)
    shutil.rmtree(root, ignore_errors=True)
    now = now or datetime.now(timezone.utc)
    home, data = root / "home", root / "data"
    code, claude = home / "code", home / ".claude"
    for d in (claude / "sessions", claude / "projects", data, root / "tmux"):
        d.mkdir(parents=True)
    (root / "tmux").chmod(0o700)
    (root / "tmux.conf").write_text("set -g status off\n", encoding="utf-8")  # its bar shows the real host name

    for name, files in PROJECTS.items():
        p = code / name
        p.mkdir(parents=True)
        for f, text in files.items():
            (p / f).write_text(text, encoding="utf-8")
        _git(p, "init", "-q", "-b", "main")
        _git(p, "add", "-A")
        _git(p, "commit", "-q", "-m", "First version", when=now - timedelta(days=3))
    project, fname, old, new = CHANGE
    f = code / project / fname
    f.write_text(f.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")

    for s in SESSIONS:
        cwd = code / s["project"]
        pdir = claude / "projects" / _slug(cwd)
        pdir.mkdir(exist_ok=True)
        path = pdir / f"{s['id']}.jsonl"
        path.write_text(_transcript(s, cwd, now), encoding="utf-8")
        mtime = (now - timedelta(minutes=s["ago"])).timestamp()
        os.utime(path, (mtime, mtime))

    db_path = data / "board.db"
    conn = db.connect(db_path)
    db.migrate(conn, REPO / "migrations")
    for s in SESSIONS:
        at = _iso(now - timedelta(minutes=s["ago"]))
        if s["state"] in ("ended", "auto_closed", "hidden"):
            conn.execute("INSERT INTO tmux_names (session_id, name, seen_at) VALUES (?, ?, ?)", (s["id"], s["window"], at))
        if s["state"] == "hidden":
            conn.execute("INSERT INTO hidden (session_id, hidden_at) VALUES (?, ?)", (s["id"], at))
        if s["state"] == "auto_closed":
            conn.execute("INSERT INTO auto_closed (session_id, closed_at, window, idle_minutes) VALUES (?, ?, ?, 60)",
                         (s["id"], at, s["window"]))
    conn.commit()
    conn.close()

    password = secrets.token_urlsafe(18)
    keys = home / ".config" / "claude-sessions" / "keys.env"
    keys.parent.mkdir(parents=True)
    keys.write_text(f"BOARD_USER=demo\nBOARD_PASS={password}\n", encoding="utf-8")
    keys.chmod(0o600)
    env = {
        "HOME": home, "XDG_CONFIG_HOME": home / ".config", "TMUX_TMPDIR": root / "tmux", "CLAUDE_DIR": claude,
        "PROJECTS_DIR": code, "DB_PATH": db_path, "BIND_ADDR": "127.0.0.1", "PORT": "8131",
        "BOARD_USER": "demo", "BOARD_PASS": password, "BOARD_HOSTNAME": "workbench", "USER": "demo", "LOGNAME": "demo", "IDLE_CLOSE_MINUTES": "0", "NOTIFY_PUSH": "0",
        "TERMINAL_URL": "", "ALLOW_NETWORK": "", "PUBLIC_URL": "", "ALLOWED_HOSTS": "",  # blank beats a .env beside app.py
        "LIMITS_FILE": root / "limits.json", "TERMINAL_SOCKET": root / "ttyd.sock", "PASTE_DIR": root / "uploads",
    }
    env_file = root / "demo.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    env_file.chmod(0o600)
    return {"root": root, "home": home, "code": code, "claude": claude, "db": db_path, "env": env_file}


def _tmux_env(root: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    env.update(TMUX_TMPDIR=str(root / "tmux"), HOME=str(root / "home"))
    return env


def start_live(root: Path, wait: float = 10.0) -> None:
    """Start the demo tmux server: one window per live session, each running scripts/demo_claude.py as `claude`."""
    root = Path(root).resolve()
    specs = root / "specs"
    specs.mkdir(exist_ok=True)
    env = _tmux_env(root)
    expect = 0
    for s in SESSIONS:
        if s["state"] not in LIVE and s["state"] != "starting":
            continue
        cwd = root / "home" / "code" / s["project"]
        ago = s["ago"] * 60000
        spec = {"id": s["id"], "cwd": str(cwd), "window": s["window"], "screen": SCREENS[s["state"]].replace("\n", "\r\n"),
                "register": s["state"] in LIVE, "status": LIVE.get(s["state"]), "registry": str(root / "home" / ".claude" / "sessions"),
                "age_ms": ago + 600000, "since_ms": 0 if s["state"] == "busy" else ago}
        spec_path = specs / f"{s['window']}.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        resume = f" --resume {s['id']}" if s["state"] == "starting" else ""
        command = f"exec -a claude {sys.executable} {HERE / 'demo_claude.py'} {spec_path}{resume}"
        subprocess.run(["tmux", "-f", str(root / "tmux.conf"), "new-session", "-d", "-s", s["window"], "-c", str(cwd), "-x", "110", "-y", "30",
                        "bash", "--norc", "-c", command], check=True, env=env, capture_output=True)
        expect += spec["register"]
    registry = root / "home" / ".claude" / "sessions"
    deadline = time.time() + wait
    while len(list(registry.glob("*.json"))) < expect or not _all_panes_claude(env):
        if time.time() > deadline:
            raise RuntimeError(f"only {len(list(registry.glob('*.json')))} of {expect} demo sessions registered")
        time.sleep(0.05)


def _all_panes_claude(env: dict) -> bool:
    """Every demo window's pane process has exec'd into the stand-in (named claude), so the board can see it."""
    res = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_pid}"], env=env, capture_output=True, text=True, check=False)
    for pid in res.stdout.split():
        try:
            argv0 = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0]
        except OSError:
            return False
        if argv0 != b"claude":
            return False
    return bool(res.stdout.split())


def stop_live(root: Path) -> None:
    """Kill the demo tmux server and forget its registry entries. Safe when nothing is running."""
    root = Path(root).resolve()
    subprocess.run(["tmux", "kill-server"], env=_tmux_env(root), capture_output=True, check=False)
    for f in (root / "home" / ".claude" / "sessions").glob("*.json"):
        f.unlink()


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__.strip())
        return 2
    root = Path(argv[0]).resolve()
    if "--stop" in argv:
        stop_live(root)
        return 0
    paths = build(root)
    if "--live" in argv:
        start_live(root)
    print(f"made-up home in {paths['home']}\nboard settings in {paths['env']} (sign in as demo, password inside)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
