"""SQLite, configured the same way everywhere.

WAL, a busy timeout, foreign keys on, numbered .sql migrations, and add_column_if_missing for old databases.
"""

import datetime
import re
import os
import sqlite3
from pathlib import Path

_MIGRATION = re.compile(r"^(\d{3,})_([A-Za-z0-9_-]+)\.sql$")


def now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


def connect(path, *, timeout: float = 5.0) -> sqlite3.Connection:
    """WAL, 5 s busy timeout, foreign keys on, rows addressable by name. Safe to share between the server threads
    (the sqlite library serialises access to one connection); open one per thread for heavy writers."""
    if str(path) != ":memory:":
        p = Path(path)
        if not p.parent.exists():
            p.parent.mkdir(mode=0o700, parents=True)  # only a folder made here; an existing one is the owner's choice
        os.close(os.open(p, os.O_CREAT | os.O_WRONLY, 0o600))  # SQLite gives -wal and -shm the same mode as this file
        for f in (p, Path(f"{p}-wal"), Path(f"{p}-shm")):  # side files left from before keep their old mode
            try:
                if f.stat().st_mode & 0o077:
                    f.chmod(0o600)
            except FileNotFoundError:
                pass
    conn = sqlite3.connect(str(path), timeout=timeout, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def migrate(conn: sqlite3.Connection, migrations_dir) -> list[str]:
    """Apply migrations/NNN_name.sql in order, once each, recorded in schema_version. Each file runs in one
    transaction, so a failing file leaves nothing behind. Returns the names applied this run."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    conn.commit()
    done = {row[0] for row in conn.execute("SELECT version FROM schema_version")}
    applied = []
    for path in sorted(Path(migrations_dir).glob("*.sql")):
        m = _MIGRATION.match(path.name)
        if not m or int(m.group(1)) in done:
            continue
        version, name = int(m.group(1)), m.group(2)
        sql = path.read_text(encoding="utf-8").strip().rstrip(";")
        script = (
            f"BEGIN;\n{sql};\n"
            f"INSERT INTO schema_version (version, name, applied_at) VALUES ({version}, '{name}', '{now_iso()}');\n"
            "COMMIT;"
        )
        try:
            conn.executescript(script)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        applied.append(path.stem)
    return applied


def add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> bool:
    """For databases created before a column existed (the platform-changes pattern). Prefer a migration file for
    anything new; this is for data files you cannot recreate."""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column in existing:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    conn.commit()
    return True


def backup(conn: sqlite3.Connection, dest) -> Path:
    """Consistent copy via the backup API (never cp a live WAL database), then PRAGMA integrity_check on the copy.
    Writes to dest.tmp and renames, so a failed backup never replaces a good one."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    out = sqlite3.connect(str(tmp))
    try:
        conn.backup(out)
        result = out.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        out.close()
    if result != "ok":
        tmp.unlink()
        raise RuntimeError(f"backup to {dest} failed integrity_check: {result}")
    tmp.replace(dest)
    return dest
