# ai-sessions

A web page for the Claude Code sessions running on one Linux computer. It lists every session, live or ended, across
all your projects. You can open a live one in a terminal in the browser, resume an ended one, start a new one, type a
prompt, or see what a session changed. It works like `claude --resume` and `tmux ls` together, in a browser tab.

**Unofficial. Not made or endorsed by Anthropic.** It works with Claude Code but is not part of it.

![The workspace: projects and sessions on the left, the selected session's terminal in the middle](docs/pictures/workspace.png)

## What it is for

I run Claude Code on a home server, in tmux, several sessions at a time, and I reach them from a laptop and a phone.
Keeping track meant SSH, `tmux ls` and `claude --resume` in each folder. This page does that in one place:

- **Workspace** (`/`): projects and their sessions on the left, the selected session's terminal in the middle, and a
  prompt box under it. "Needs you" lists sessions that are asking a question.
- **Board** (`/board`): every session as one list, with Resume, Open, End and Hide.
- **Changes**: what a session changed in its folder, read from git (uncommitted changes and commits since it started).
- **Preview**: links to ports a live session's processes are listening on, such as a dev server.
- **Shown**: the Markdown files and pages a session made, rendered beside the terminal. Click a Markdown path in the
  terminal to open it there.
- **Paste**: drop an image and get a path to hand to Claude, since a web terminal carries only text.

| Board | Changes | Phone |
|---|---|---|
| ![Every session as one list](docs/pictures/board.png) | ![A session's changes from git](docs/pictures/changes.png) | ![The workspace at phone width](docs/pictures/phone.png) |

The pictures come from a made-up home (`scripts/demo_home.py`), not real sessions.

## Read this first: it gives a shell

**Whoever signs in to the board has a shell as you.** The terminal is a writable tmux window running as your user, and
the prompt box types into Claude Code sessions that can run commands. Treat the board's password like your SSH key.

So by default it listens on 127.0.0.1 only, and it refuses to start on any other address unless you set
`ALLOW_NETWORK=1`. It also refuses to start without a password of at least 12 characters. [SECURITY.md](SECURITY.md)
says what it protects against and what it does not.

## Install

Needs Linux with systemd user services, Python 3.12 or newer, `jinja2`, `markdown-it-py`, `tmux` and `curl`, and
Claude Code (`claude`) on your PATH. On Debian or Ubuntu:

```
sudo apt install python3-jinja2 python3-markdown-it tmux curl
```

On Fedora: `sudo dnf install python3-jinja2 python3-markdown-it-py tmux curl`.

Then, as the user who runs Claude Code:

```
git clone https://github.com/Oprych22/ai-sessions.git ~/ai-sessions
cd ~/ai-sessions
./setup.sh
```

`setup.sh` uses no sudo and writes only in your home folder. It lists what it will do and asks first:

- writes a random password to `~/.config/claude-sessions/keys.env` (readable by you only);
- downloads [ttyd](https://github.com/tsl0922/ttyd) 1.7.7 (x86_64), checks its SHA-256, and puts it in `~/.local/bin`
  (on other machines, install ttyd 1.7.7 there yourself first);
- copies `.env.example` to `.env`;
- installs and starts two user services, `claude-sessions` (the board) and `claude-terminal` (ttyd on a Unix socket only
  you can open, reached through the board).

At the end it prints the address, normally http://127.0.0.1:8101. The user name is yours and the password is the
`BOARD_PASS` line in `keys.env`. The browser asks once.

User services stop when you log out. To keep the board running on a server: `loginctl enable-linger $USER`.

Sessions you start from the board run in tmux, so they appear on it. Sessions you started yourself appear too: live
ones show as live, and you can open their terminal if they run in tmux.

### Remove it

```
./setup.sh --uninstall
```

It stops and removes the two services. It leaves your password file, the database (`data/`, which holds each
session's first and last prompt) and `~/.local/bin/ttyd`, and tells you where they are.

## Use it from another computer

Keep it on 127.0.0.1 and go through SSH:

```
ssh -L 8101:127.0.0.1:8101 you@server
```

Then open http://127.0.0.1:8101 on your own computer.

Or use a VPN such as Tailscale or WireGuard. To listen on the VPN address, set these in `.env` and restart
(`systemctl --user restart claude-sessions`):

```
BIND_ADDR=100.64.0.5
ALLOW_NETWORK=1
PUBLIC_URL=http://100.64.0.5:8101
```

The board speaks plain HTTP, so on any network you do not trust, put HTTPS in front of it (a reverse proxy that keeps
the `Host` header). Requests for any other host name get 403. List other names you use in `ALLOWED_HOSTS`.

## Settings

In `.env` (see `.env.example` for all of them). Restart the board after a change.

| Setting | Default | What |
|---|---|---|
| `BIND_ADDR`, `PORT` | `127.0.0.1`, `8101` | where the board listens |
| `ALLOW_NETWORK` | off | needed for any address but loopback |
| `PUBLIC_URL` | `http://BIND_ADDR:PORT` | the address you open; links and pushes use it |
| `ALLOWED_HOSTS` | none | more host names the board answers to |
| `PROJECTS_DIR` | `~/code` | each folder in it is a project; sessions are grouped by it |
| `NEW_PROJECT_TEMPLATE` | none | a CLAUDE.md that a new project's first session is told to copy |
| `IDLE_CLOSE_MINUTES` | `60` | close a session's tmux window after it has waited this long with no terminal attached (it can be resumed); `0` = never |
| `PASTE_DIR` | `~/uploads/claude` | where pasted images go; older than 30 days are deleted |
| `NTFY_SESSIONS_URL` | none | an [ntfy](https://ntfy.sh) topic for "a session is waiting" pushes |
| `BOARD_HOSTNAME` | the computer's name | the name in each page's header |
| `CLAUDE_DIR` | `~/.claude` | where Claude Code keeps its files |

`BOARD_USER` and `BOARD_PASS` live in `~/.config/claude-sessions/keys.env`, not in `.env`.

New sessions start in a folder under `PROJECTS_DIR`, so make that folder first if you do not have one
(`mkdir ~/code`). "New project" starts Claude Code in `PROJECTS_DIR` itself and tells it to create the project's folder
when there is something worth keeping.

### Terminal on its own port

By default ttyd listens on a Unix socket and the board passes the terminal through at `/term/`, so there is one
address and one password. To run ttyd on a network port of its own instead, set `TERMINAL_URL=http://HOST:PORT` and
write your own ttyd unit with `--port`, `--interface` and `--credential user:password`. The board then links there.
Other users of the computer can read a password given on ttyd's command line, which is why this is not the default.

## Limits

- **It reads Claude Code's own files**: the session registry in `~/.claude/sessions` and the transcripts in
  `~/.claude/projects`. They are not a public interface, and a Claude Code update can change them. In daily use with
  Claude Code 2.1.353 (December 2026); the install was tested on Ubuntu 24.04. If the list goes empty after an update, that is the likely cause.
- **Before Claude Code has run once** there is no `~/.claude/projects`: the board is empty and `/health` says
  unhealthy until there is.
- **One computer, one user.** It shows the sessions of the user who runs it, on that computer.
- **Sessions outside tmux** can be listed and ended, but not opened in the browser.
- **"Needs you" and pushes** come from Claude Code's own registry. A Claude Code hook that posts `Notification` events to
  `POST /api/hook` makes them quicker; that hook is not included.
- **The plan usage bar** shows only if a Claude Code status line writes the limits to `LIMITS_FILE`; that script is not
  included either.
- **Not included:** an Android launcher and support for other agents, which the private version has.

## Develop

```
make run       # the board in the foreground, with .env
make test      # Python tests; they also run the JavaScript tests if node is installed
make test-js   # only the JavaScript tests
python3 scripts/demo_home.py --help   # a made-up home to run a demo board on
```

The tests need neither Claude Code nor a network. Two of them need PyYAML and are skipped without it. CI runs them on every push.

The server is the Python standard library (`http.server`, `sqlite3`) with Jinja2 templates. The pages are plain
JavaScript with no build step. The data is a small SQLite file in `data/`.

## How AI was used

I built this with Claude Code. I decided what it does, the safety defaults and the design, and I reviewed and
tested the changes. Claude Code wrote most of the code and tests. A separate Claude session, given the code and a list of
attacks to try but not my conclusions, reviewed the security. What it led to is described in
[SECURITY.md](SECURITY.md).

## Credits

[ttyd](https://github.com/tsl0922/ttyd) (MIT) is the web terminal; `setup.sh` downloads it and nothing of it is copied
here. [markdown-it-py](https://github.com/executablebooks/markdown-it-py) (MIT) renders Markdown files a session made,
and [Jinja2](https://palletsprojects.com/p/jinja/) (BSD-3-Clause) renders the pages. Both are installed from your package
manager, not bundled.

## Licence

MIT. See [LICENSE](LICENSE).
