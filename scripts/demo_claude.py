"""Stand-in for a Claude Code process in the made-up home (scripts/demo_home.py).

Started as `exec -a claude python3 demo_claude.py SPEC.json` inside a demo tmux window, so the board sees a process
named claude. It prints a pretend screen, writes the registry entry Claude Code would write (unless the spec says
the session is still starting), then sleeps until the demo tmux server is killed. Never runs Claude.
`--resume <id>` may follow the spec path: the board reads it from the command line to spot a starting session.
"""

import json
import os
import sys
import time
from pathlib import Path


def proc_start(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def main() -> None:
    spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    sys.stdout.write(spec["screen"])
    sys.stdout.flush()
    if spec.get("register"):
        pid = os.getpid()
        now = int(time.time() * 1000)
        entry = {
            "pid": pid, "sessionId": spec["id"], "cwd": spec["cwd"], "startedAt": now - spec["age_ms"],
            "procStart": proc_start(pid), "version": "2.1.325", "kind": "interactive", "entrypoint": "cli",
            "tmux": f"{spec['window']}:@0.{os.environ.get('TMUX_PANE', '%0')}", "name": spec["window"],
            "updatedAt": now - spec["since_ms"], "status": spec["status"], "statusUpdatedAt": now - spec["since_ms"],
        }
        reg = Path(spec["registry"]) / f"{pid}.json"
        tmp = reg.with_suffix(".tmp")
        tmp.write_text(json.dumps(entry), encoding="utf-8")
        tmp.replace(reg)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
