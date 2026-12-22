"""Settings that were once fixed values in the code. Read from the environment on every call, so tests and the
app see the same thing (svc.config.load_env fills the environment from .env next to app.py and from keys.env first;
the systemd units also pass .env in).

- BIND_ADDR: where the board listens (default 127.0.0.1; svc.config.bind_addr).
- PORT: the board's port (default 8101).
- PUBLIC_URL: the address people open, used in every link and push. Default http://BIND_ADDR:PORT, with loopback
  in place of 0.0.0.0 (a place to listen, not an address to send anyone to).
- TERMINAL_SOCKET: where ttyd listens (default $XDG_RUNTIME_DIR/claude-sessions/ttyd.sock, a folder only this user
  can open). The board passes the terminal through at /term/, the only way in.
- TERMINAL_URL: set it only to keep ttyd on a network port of its own instead (with its own login); then the board
  talks to it there and links point at it.
- PROJECTS_DIR: the folder whose sub-folders are projects (default ~/code).
- BOARD_USER: the sign-in name (default: the user running the board).
- NEW_PROJECT_TEMPLATE: a CLAUDE.md that a new project's first session is told to copy (default: none).
"""

import getpass
import ipaddress
import os
from pathlib import Path
from urllib.parse import urlsplit

from svc import config

DEFAULT_PORT = 8101
_ANY = {"0.0.0.0", "::", "[::]"}


def public_url() -> str:
    url = config.get("PUBLIC_URL")
    if url:
        return url.rstrip("/")
    host = config.bind_addr()
    if host in _ANY:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{config.port(DEFAULT_PORT)}"


def public_host() -> str:
    return urlsplit(public_url()).hostname or "127.0.0.1"


def terminal_url() -> str | None:
    """ttyd's own network address, only when TERMINAL_URL keeps it on a port of its own."""
    url = config.get("TERMINAL_URL")
    return url.rstrip("/") if url else None


def terminal_socket() -> str:
    runtime = config.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return config.get("TERMINAL_SOCKET") or os.path.join(runtime, "claude-sessions", "ttyd.sock")


def terminal_target() -> str:
    """Where the board reaches ttyd: its URL, or unix:<socket path>."""
    return terminal_url() or "unix:" + terminal_socket()


def terminal_link_base() -> str:
    """What links to a terminal start with; add /?arg=<window>."""
    return terminal_url() or public_url() + "/term"


def projects_dir() -> Path:
    return Path(config.get("PROJECTS_DIR") or "~/code").expanduser()


def new_project_template() -> str:
    return config.get("NEW_PROJECT_TEMPLATE") or ""


def board_user() -> str:
    return config.get("BOARD_USER") or getpass.getuser()


MIN_PASSWORD = 12
_LOOPBACK_NAMES = {"127.0.0.1", "localhost", "::1"}


def is_loopback(host: str) -> bool:
    """A loopback IP address, or the name localhost. Any other name counts as the network: it may resolve anywhere."""
    host = host.strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_loopback


def startup_problems() -> list[str]:
    """Reasons not to start. Whoever signs in gets a shell as you, so the defaults must be safe on their own."""
    problems = []
    password = config.get("BOARD_PASS") or ""
    if not password:
        problems.append("BOARD_PASS is not set. Run setup.sh once: it writes a long random password to "
                        "~/.config/claude-sessions/keys.env.")
    elif len(password) < MIN_PASSWORD:
        problems.append(f"BOARD_PASS is shorter than {MIN_PASSWORD} characters. Whoever signs in has a shell as you: "
                        "use a long random one (setup.sh makes one).")
    bind = config.bind_addr()
    if not is_loopback(bind) and not config.flag("ALLOW_NETWORK"):
        problems.append(f"BIND_ADDR is {bind}, which other computers can reach. Whoever signs in there has a shell as "
                        "you, and over plain HTTP the password crosses the network unencrypted. Keep 127.0.0.1 and use "
                        "SSH or a VPN from other computers, or set ALLOW_NETWORK=1 if you accept that risk.")
    elif bind.strip() in _ANY and not config.get("PUBLIC_URL"):
        problems.append(f"BIND_ADDR is {bind}, every address of this computer, but PUBLIC_URL is not set. Requests are "
                        "only answered for the host in PUBLIC_URL (against DNS rebinding), so set it to the address "
                        "people open, e.g. PUBLIC_URL=http://192.0.2.10:8101.")
    return problems


def allowed_hosts() -> set[str]:
    """Host names a request may carry (ports aside): the PUBLIC_URL host, the loopback names when that host is
    loopback, and ALLOWED_HOSTS (comma-separated). Anything else is refused, against DNS rebinding."""
    host = public_host().lower()
    hosts = {host} | (_LOOPBACK_NAMES if is_loopback(host) else set())
    hosts |= {h.strip().lower() for h in (config.get("ALLOWED_HOSTS") or "").split(",") if h.strip()}
    return hosts
