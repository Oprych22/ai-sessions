#!/usr/bin/env bash
# Install or remove the board for the user who runs this. Nothing goes outside your home folder and no sudo is used.
#   ./setup.sh               say what it will do, ask, then do it
#   ./setup.sh --yes         the same without asking
#   ./setup.sh --uninstall   stop and remove the two user services (keeps your password file and database)
# Re-running is safe: an existing password and .env are kept.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
cfg="$HOME/.config/claude-sessions"
units="$HOME/.config/systemd/user"
TTYD_VERSION=1.7.7
TTYD_SHA256=8a217c968aba172e0dbf3f34447218dc015bc4d5e59bf51db2f2cd12b7be4f55   # ttyd.x86_64 from the 1.7.7 release
case "${1:-}" in
  ""|--yes|--uninstall) ;;
  *) sed -n '2,6s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac

if [[ "${1:-}" == "--uninstall" ]]; then
  systemctl --user disable --now claude-sessions.service claude-terminal.service 2>/dev/null || true
  rm -f "$units/claude-sessions.service" "$units/claude-terminal.service"
  systemctl --user daemon-reload
  echo "Removed the two user services. Left in place, delete them yourself if you want:"
  echo "  $cfg  (your board password)"
  echo "  $here/data  (the database: every session's first and last prompt)"
  echo "  $HOME/.local/bin/ttyd"
  exit 0
fi

# Things it needs but does not install, since that would need sudo. The services run this same python3.
missing=()
py=$(command -v python3 || true)
if [[ -z "$py" ]]; then missing+=("Python 3.12 or newer")
else
  "$py" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null || missing+=("Python 3.12 or newer ($py is older)")
  "$py" -c 'import jinja2' 2>/dev/null || missing+=("jinja2 for $py (Debian/Ubuntu: python3-jinja2, Fedora: python3-jinja2)")
  "$py" -c 'import markdown_it' 2>/dev/null || missing+=("markdown-it-py for $py (Debian/Ubuntu: python3-markdown-it, Fedora: python3-markdown-it-py)")
fi
command -v tmux >/dev/null || missing+=("tmux")
command -v curl >/dev/null || missing+=("curl")
command -v systemctl >/dev/null || missing+=("systemd (user services)")
command -v claude >/dev/null || echo "note: Claude Code (claude) is not on PATH; the board starts, but can only start sessions once it is."
if [[ ${#missing[@]} -gt 0 ]]; then
  echo "Install these first, then run ./setup.sh again:" >&2; printf '  - %s\n' "${missing[@]}" >&2; exit 1
fi
case "$here$py" in *[[:space:]\&#%\\]*)
  echo "Move this folder (and python3) to a path without spaces or & # % \\ first; the systemd units name it: $here" >&2; exit 1 ;;
esac

need_ttyd=1
have=$("$HOME/.local/bin/ttyd" --version 2>/dev/null || true)
[[ "$have " == *"version $TTYD_VERSION"[!0-9]* ]] && need_ttyd=0
if [[ $need_ttyd == 1 && "$(uname -m)" != x86_64 ]]; then
  echo "Only the x86_64 ttyd download is checked here. Put ttyd $TTYD_VERSION in ~/.local/bin yourself, then run this again." >&2
  exit 1
fi

echo "This will:"
[[ -f "$cfg/keys.env" ]] && echo "  - keep your password in $cfg/keys.env" \
  || echo "  - write a random board password to $cfg/keys.env (readable by you only)"
if [[ $need_ttyd == 1 ]]; then
  echo "  - download ttyd $TTYD_VERSION from github.com/tsl0922/ttyd, check its SHA-256, put it in ~/.local/bin"
  [[ -e "$HOME/.local/bin/ttyd" ]] && echo "    (replacing the other ttyd version there)"
fi
[[ -f "$here/.env" ]] || echo "  - copy .env.example to .env (settings; the board listens on 127.0.0.1:8101)"
echo "  - install (or replace) and start two user services in $units, run with $py:"
echo "      claude-sessions (the board) and claude-terminal (ttyd on a private socket, behind the board)"
echo "Whoever signs in to the board gets a shell as $(id -un). Read SECURITY.md."
if [[ "${1:-}" != "--yes" ]]; then
  ok=; read -r -p "Go ahead? [y/N] " ok || true
  [[ "$ok" == [yY]* ]] || { echo; echo "Nothing done. (./setup.sh --yes skips this question.)"; exit 1; }
fi

umask 077
mkdir -p "$cfg" "$here/data"
if [[ ! -f "$cfg/keys.env" ]]; then
  pass=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
  printf 'BOARD_USER=%s\nBOARD_PASS=%s\n' "$(id -un)" "$pass" > "$cfg/keys.env"
  echo "wrote $cfg/keys.env"
fi
umask 022

if [[ $need_ttyd == 1 ]]; then
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  curl -fsSL -o "$tmp/ttyd" "https://github.com/tsl0922/ttyd/releases/download/$TTYD_VERSION/ttyd.x86_64"
  echo "$TTYD_SHA256  $tmp/ttyd" | sha256sum -c --quiet -
  mkdir -p "$HOME/.local/bin"
  install -m 755 "$tmp/ttyd" "$HOME/.local/bin/ttyd"
  rm -rf "$tmp"
  echo "installed ttyd $TTYD_VERSION to ~/.local/bin/ttyd"
fi

[[ -f "$here/.env" ]] || cp "$here/.env.example" "$here/.env"

mkdir -p "$units"
for unit in claude-sessions claude-terminal; do  # the units name this folder; point them at wherever it is
  sed -e "s#%h/code/claude-sessions#$here#g" -e "s#/usr/bin/python3 #$py #g" "$here/deploy/$unit.service" > "$units/$unit.service"
done
systemctl --user daemon-reload
systemctl --user enable claude-sessions.service claude-terminal.service
systemctl --user restart claude-sessions.service claude-terminal.service
sleep 2
if systemctl --user is-active --quiet claude-sessions.service && systemctl --user is-active --quiet claude-terminal.service; then
  url=$(cd "$here" && "$py" -c 'from svc import config; config.load_env("claude-sessions", "."); import settings; print(settings.public_url())')
  echo
  echo "Running. Open $url"
  echo "User: $(sed -n 's/^BOARD_USER=//p' "$cfg/keys.env")   Password: the BOARD_PASS line in $cfg/keys.env"
  echo "To keep it running after you log out: loginctl enable-linger $(id -un)"
else
  echo "A service did not start. See: journalctl --user -u claude-sessions -u claude-terminal -n 50" >&2
  exit 1
fi
