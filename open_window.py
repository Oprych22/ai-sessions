#!/usr/bin/env python3
"""Open tmux window NAME for a person sitting at a terminal: attach if it exists, otherwise resume the Claude session
that last ran there (the idle closer or End may have closed it), otherwise say so. The ttyd unit runs this with the
?arg= from the board; the laptop's `cs` helper can run it over ssh: ssh -t srv ~/code/claude-sessions/open_window.py NAME

Usage: open_window.py NAME
"""

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from svc import config, db  # noqa: E402

config.load_env("claude-sessions", __file__)

import board  # noqa: E402


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not board.TMUX_NAME.match(argv[1]):
        print("usage: open_window.py NAME   (a tmux window name from the board)")
        return 2
    name = argv[1]
    conn = db.connect(Path(config.get("DB_PATH") or HERE / "data" / "board.db"))
    db.migrate(conn, HERE / "migrations")
    plan = board.plan_open(conn, name)
    if plan[0] == "attach":
        os.execvp("tmux", ["tmux", "attach-session", "-t", f"={plan[1]}"])
    if plan[0] == "resume":
        _, sid, cwd, title, window = plan
        print(f"Window '{window}' had been closed. Resuming \"{title}\" in it...", flush=True)
        board.start_window(window, cwd, board.claude_command(window, "--resume", sid))
        os.execvp("tmux", ["tmux", "attach-session", "-t", f"={window}"])
    other = board.provider_of_window(name)
    if other:
        print(f"The {board.others().PROVIDERS[other]['label']} session in this window has ended.")
        print("Go back to the board and start a new one there; its conversations stay in OpenCode.")
    else:
        print(f"There is no tmux window called '{name}' and no Claude session is remembered for it.")
        print("Go back to the board and use Resume or Start there.")
    try:
        input("Press Enter to close. ")
    except EOFError:
        pass
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
