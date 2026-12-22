# Security

**Whoever signs in to the board has a shell as you.** The terminal is a writable tmux window running as the user who
runs the board, and the prompt box types into Claude Code sessions that can run commands. Treat the board's password
like your SSH key.

## What it protects against

- **Other computers.** It listens on 127.0.0.1 by default and refuses to start on any other address unless you set
  `ALLOW_NETWORK=1`. To use it from another computer, go through SSH (`ssh -L 8101:127.0.0.1:8101 you@host`) or a VPN.
- **Guessing.** HTTP Basic auth on every page, compared in constant time. The board will not start without a password of
  at least 12 characters (`setup.sh` writes a random one), and all requests share a per-address rate limit.
- **Other web pages in your browser.** Every request that changes something must carry an `Origin` or `Referer` that
  matches the board's own host, so cross-site forms and `fetch` calls are refused. The websocket checks the origin too.
  Requests whose `Host` is not the board's own name get 403, which stops DNS rebinding. No other site may frame a page.
- **Text from sessions.** Titles, prompts, file names and diffs are escaped and never run as code. Files a session made
  are served only if its transcript names them, only of a few known types, only from inside your projects folder (no
  dot-folders, no symlinks out, at most 20 MB), under a `sandbox` Content-Security-Policy with no scripts and nothing
  loaded from the internet. Markdown is rendered without raw HTML.
- **Other users of the same computer.** The terminal is reached through a Unix socket in a folder only you can open,
  never a network port, and gets no password on its command line. The database (which holds every session's first and
  last prompt), uploaded images and the password file are readable by you only.

## What it does not protect against

- **Anyone who signs in.** See the first line.
- **Anything already running as you.** A process running as your user, including a Claude Code session that read
  something hostile, can read the board's files and type into tmux without the board.
- **A network you opened it to.** With `ALLOW_NETWORK=1` the board speaks plain HTTP, so the password crosses the network
  readable by anyone on the path. Put it behind HTTPS (a reverse proxy that keeps the `Host` header) or a VPN.
- **`TRUST_PROXY=1` without a proxy.** It makes the board believe `X-Forwarded-For`. Set it only when a reverse proxy in
  front of the board overwrites that header; reachable directly, a client could pick its own address and dodge the rate
  limit.
- **The opening message of a new session** is passed to `claude` on its command line, so other users of the computer
  can see it in `ps` while that session runs, unless `/proc` is mounted with `hidepid`. Prompts typed in the prompt box
  do not have this problem.
- **Claude Code itself.** The board only reads Claude Code's files (`~/.claude/sessions`, `~/.claude/projects`); their
  format is not a public interface and can change.

## Reporting a problem

Open a GitHub issue that says only that you have a security problem to report and how to reach you, without the
details, or use GitHub's private vulnerability reporting on this repository if it is turned on. Expect an answer within a
week. This is a personal project: there is no bounty.
