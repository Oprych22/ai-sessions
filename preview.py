"""Preview links for a live session: what its project serves. Known URLs come from the server's registers
(site-monitor/sites.yaml and the port table in SERVICES.md); detected ones are ports a process under the session's
tmux pane is listening on. Read-only; every failure gives an empty list, never an exception."""

import http.client
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import board
import settings
from svc import config

def host() -> str:
    """The host people reach this server by (PUBLIC_URL); preview links use it."""
    return settings.public_host()


def skip_ports() -> set[int]:
    """This board and its terminal: never offered as a preview."""
    ports = {config.port(settings.DEFAULT_PORT)}
    terminal = settings.terminal_url()
    if terminal and urlparse(terminal).port:
        ports.add(urlparse(terminal).port)
    return ports
LOOPBACK = {"127.0.0.1", "::1", "[::1]", "localhost"}


def sites_path() -> Path:
    return Path(os.environ.get("SITES_YAML") or "~/code/site-monitor/sites.yaml").expanduser()


def services_path() -> Path:
    return Path(os.environ.get("SERVICES_MD") or "~/code/SERVICES.md").expanduser()


_cache: dict[tuple[str, str], tuple[float, list]] = {}


def _cached(path: Path, kind: str, parse):
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    hit = _cache.get((str(path), kind))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        value = parse(path.read_text(errors="replace"))
    except Exception:  # a malformed register must not break the board
        value = []
    _cache[(str(path), kind)] = (mtime, value)
    return value


def _parse_sites(text: str) -> list[dict]:
    import yaml

    data = yaml.safe_load(text) or {}
    return [s for s in (data.get("sites") or []) if isinstance(s, dict)]


def _parse_services(text: str) -> list[dict]:
    """Rows of the port tables whose header starts `| Port | Project`: ports, project names, bind address."""
    out = []
    in_table = False
    for line in text.splitlines():
        if not line.startswith("|"):
            in_table = False
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[0].lower() == "port" and cells[1].lower() == "project":
            in_table = True
            continue
        if not in_table or len(cells) < 4 or set(cells[0]) <= set("-: "):
            continue
        ports = [int(p) for p in re.findall(r"\d+", cells[0])]
        names = {n.lower() for n in re.findall(r"[\w.-]+", cells[1].replace("~/code/", ""))}
        names |= {cells[1].split(" (")[0].strip().lower(), cells[1].split("/")[-1].split(" (")[0].strip().lower()}
        for p in ports:
            out.append({"port": p, "names": names, "bind": cells[3], "what": cells[2]})
    return out


def _link(url: str, label: str, source: str, loopback: bool = False) -> dict:
    return {"url": url, "label": label, "source": source, "loopback": loopback}


def lan_url(port: int) -> str:
    return f"http://{host()}:{port}/"


def known(folder: str, sites: Path | None = None, services: Path | None = None) -> list[dict]:
    base = os.path.basename((folder or "").rstrip("/")).lower()
    if not base:
        return []
    links: list[dict] = []
    for s in _cached(sites or sites_path(), "sites", _parse_sites):
        repo = str(s.get("repo") or "").rstrip("/").split("/")[-1].removesuffix(".git").lower()
        if repo != base:
            continue
        url = str(s.get("link") or s.get("url") or "")
        if not url:
            continue
        u = urlparse(url)
        if not s.get("link") and u.hostname in LOOPBACK and u.port:
            url = lan_url(u.port)  # the board works home links out from the port
        u = urlparse(url)
        if u.port in skip_ports() and (u.hostname in LOOPBACK or u.hostname == host()):
            continue
        links.append(_link(url, str(s.get("name") or url), "sites"))
    for r in _cached(services or services_path(), "services", _parse_services):
        if base in r["names"] and r["port"] not in skip_ports():
            links.append(_link(lan_url(r["port"]), f"{r['what'][:40]} :{r['port']}", "services",
                               r["bind"].strip() in LOOPBACK))
    return links


def _descendants(pid: int, depth: int = 6) -> set[int]:
    seen = {pid}
    frontier = [pid]
    for _ in range(depth):
        frontier = [c for p in frontier for c in board._children(p) if c not in seen]
        if not frontier:
            break
        seen.update(frontier)
    return seen


def ss_output() -> str | None:
    try:
        res = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def listening(pane_pid: int, ss_text: str | None = None) -> list[dict]:
    if not pane_pid:
        return []
    if ss_text is None:
        ss_text = ss_output()
    if not ss_text:
        return []
    mine = _descendants(pane_pid)
    out: dict[int, dict] = {}
    for line in ss_text.splitlines():
        cols = line.split()
        if len(cols) < 4:
            continue
        host, _, port_s = cols[3].rpartition(":")
        if not port_s.isdigit() or int(port_s) in skip_ports():
            continue
        procs = re.findall(r'\("([^"]*)",pid=(\d+)', line)
        if not any(int(pid) in mine for _, pid in procs) or any(n == "claude" for n, _ in procs):
            continue
        port = int(port_s)
        loop = host.strip("[]") in {"127.0.0.1", "::1"} or host.startswith("127.")
        prev = out.get(port)
        if prev is None or (prev["loopback"] and not loop):
            name = next((n for n, pid in procs if int(pid) in mine), "process")
            out[port] = _link(lan_url(port), f"{name} :{port}", "detected", loop)
    return sorted(out.values(), key=lambda link: link["url"])


def _port(link: dict) -> int | None:
    u = urlparse(link["url"])
    return u.port if u.hostname == host() else None


def for_row(cwd: str, pane_pid: int | None, ss_text: str | None = None) -> list[dict]:
    """Known plus detected links, one per LAN port. A listening socket is live truth, so it settles loopback."""
    out: list[dict] = []
    seen: dict[int, dict] = {}
    for link in listening(pane_pid or 0, ss_text) + known(cwd or ""):
        port = _port(link)
        if port is None:
            out.append(link)
        elif port not in seen:
            seen[port] = link
            out.append(link)
        elif link["source"] != "detected" and seen[port]["source"] == "detected":
            seen[port]["label"] = link["label"]  # keep the register's friendlier name
    return out


# ---- can it be shown in a frame ----

REFUSED = "This page does not allow being shown here."
DEFAULT_PORTS = {"http": 80, "https": 443}


def _matches(source: str, board_origin: str, page_url: str) -> bool:
    """One frame-ancestors source against the board's origin, as browsers match it."""
    source, board, page = source.lower(), urlparse(board_origin), urlparse(page_url)
    board_port = board.port or DEFAULT_PORTS.get(board.scheme)
    if source == "*":
        return True
    if source == "'self'":
        return (page.scheme, page.hostname, page.port or DEFAULT_PORTS.get(page.scheme)) == (board.scheme, board.hostname, board_port)
    if source.startswith("'"):
        return False
    if re.fullmatch(r"[a-z][a-z0-9+.-]*:", source):
        return board.scheme == source[:-1] or (source, board.scheme) == ("http:", "https")
    scheme, sep, rest = source.rpartition("://")
    host, _, port = rest.split("/", 1)[0].partition(":")
    if board.scheme not in ((scheme or page.scheme), "https"):
        return False
    if host != "*" and host != board.hostname and not (host.startswith("*.") and (board.hostname or "").endswith(host[1:])):
        return False
    return port == "*" or (int(port) if port.isdigit() else DEFAULT_PORTS.get(board.scheme)) == board_port


def framing(url: str, board_origin: str) -> str:
    """Why a frame on the board would stay empty, or "" when the page can be shown. A browser does not say."""
    if not url.startswith(("http://", "https://")):
        return "This page is not answering."
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "text/html"}), timeout=3) as page:
            headers, final = page.headers, page.url
    except urllib.error.HTTPError as e:
        with e:
            if e.code == 401:
                return "This page asks for a login."
            headers, final = e.headers, e.url
    except (OSError, ValueError, http.client.HTTPException):
        return "This page is not answering."
    ancestors = []
    for policy in ",".join(headers.get_all("Content-Security-Policy") or []).split(","):
        for directive in policy.split(";"):
            name, *sources = directive.split() or [""]
            if name.lower() == "frame-ancestors":
                ancestors.append(sources)
                break  # only the first one in a policy counts
    if ancestors:  # X-Frame-Options is ignored then
        ok = all(any(_matches(s, board_origin, final) for s in sources) for sources in ancestors)
    else:
        ok = (headers.get("X-Frame-Options") or "").strip().lower() not in ("deny", "sameorigin")
    return "" if ok else REFUSED
