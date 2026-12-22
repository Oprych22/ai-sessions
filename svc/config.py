"""Settings and secrets, loaded one way.

Precedence, first hit wins: the real environment, then .env next to the app, then
~/.config/<project>/keys.env. Per-app settings live in .env (git-ignored); personal API keys and
tokens live in keys.env so they are never inside a repo.
"""

import os
import re
import sys
from pathlib import Path

_used: set[str] = set()  # every name asked for via get()/require(), for check_env_example()
_app_dir: Path | None = None
_NAME_IN_EXAMPLE = re.compile(r"^\s*#?\s*([A-Za-z_][A-Za-z0-9_]*)=")


def app_dir() -> Path:
    """Directory of the running script (or the one given to load_env). Prompts, templates and .env sit next to it."""
    if _app_dir:
        return _app_dir
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    return Path(main_file).resolve().parent if main_file else Path.cwd()


def parse_env_file(path) -> dict[str, str]:
    """KEY=VALUE lines; ignores blanks, comments and a leading `export`; strips matching quotes."""
    out: dict[str, str] = {}
    p = Path(path)
    if not p.is_file():
        return out
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:]
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif " #" in value:  # trailing comment on an unquoted value
            value = value.split(" #", 1)[0].rstrip()
        out[key.strip()] = value
    return out


def load_env(project: str, app_path: str | Path | None = None) -> list[str]:
    """Load .env (next to the app: app_path is its folder or the script itself) then ~/.config/<project>/keys.env into os.environ without overriding anything
    already set. Returns the files that were read."""
    global _app_dir
    if app_path:
        path = Path(app_path).resolve()
        _app_dir = path.parent if path.is_file() or path.suffix == ".py" else path  # __file__ or a folder
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    loaded = []
    for path in (app_dir() / ".env", config_home / project / "keys.env"):
        values = parse_env_file(path)
        for key, value in values.items():
            os.environ.setdefault(key, value)
        if values or path.is_file():
            loaded.append(str(path))
    return loaded


def get(name: str, default=None):
    """Value of an env var, or default when unset or empty."""
    _used.add(name)
    value = os.environ.get(name)
    return default if value in (None, "") else value


def require(name: str) -> str:
    value = get(name)
    if value is None:
        raise SystemExit(f"{name} is not set. Add it to .env next to the app or to ~/.config/<project>/keys.env.")
    return value


def flag(name: str, default: bool = False) -> bool:
    value = get(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


def bind_addr() -> str:
    """Loopback unless told otherwise. 0.0.0.0 is a decision, not a default (see README, exposure rules)."""
    return get("BIND_ADDR", "127.0.0.1")


def port(default: int = 8000) -> int:
    return int(get("PORT", default))


def used() -> list[str]:
    return sorted(_used)


def check_env_example(path: str | Path | None = None) -> list[str]:
    """Fail if a name read via get()/require() is missing from .env.example (commented-out names count).
    Call it from a test after importing the app so the example file stays complete."""
    path = Path(path) if path else app_dir() / ".env.example"
    documented = set()
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            m = _NAME_IN_EXAMPLE.match(line)
            if m:
                documented.add(m.group(1))
    missing = sorted(n for n in _used if n not in documented)
    if missing:
        raise AssertionError(f"{path.name} is missing: {', '.join(missing)}")
    return used()
