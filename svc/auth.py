"""The magic-link primitive and the session cookie.

Tokens are 32 random bytes; only the SHA-256 hex is stored, so a leaked database
cannot be replayed. A token is bound to a purpose ("login", "unsubscribe", "session") and a subject (usually an
email address or user id).
"""

import hashlib
import hmac
import secrets
import sqlite3
import time
from http.cookies import SimpleCookie

from . import config, db

SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS tokens ("
    " hash TEXT PRIMARY KEY, purpose TEXT NOT NULL, subject TEXT NOT NULL,"
    " created_at TEXT NOT NULL, expires_at REAL NOT NULL, used_at TEXT)"
)
SESSION_TTL = 30 * 24 * 3600


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def ensure(conn: sqlite3.Connection) -> None:
    conn.execute(SCHEMA_SQL)


def issue(conn: sqlite3.Connection, purpose: str, subject: str, ttl: int = 900) -> str:
    """Create a token for subject; returns the plaintext to put in the link or cookie (never stored)."""
    ensure(conn)
    token = new_token()
    conn.execute(
        "INSERT INTO tokens (hash, purpose, subject, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
        (hash_token(token), purpose, subject, db.now_iso(), time.time() + ttl),
    )
    conn.commit()
    return token


def redeem(conn: sqlite3.Connection, token: str, purpose: str) -> str | None:
    """Single use: marks the token used and returns its subject, or None if unknown, used, expired or wrong purpose.
    The UPDATE ... RETURNING makes the check-and-burn atomic."""
    ensure(conn)
    row = conn.execute(
        "UPDATE tokens SET used_at = ? WHERE hash = ? AND purpose = ? AND used_at IS NULL AND expires_at > ?"
        " RETURNING subject",
        (db.now_iso(), hash_token(token or ""), purpose, time.time()),
    ).fetchone()
    conn.commit()
    return row[0] if row else None


def check(conn: sqlite3.Connection, token: str, purpose: str) -> str | None:
    """Multi-use lookup (sessions): subject if the token is live, else None."""
    ensure(conn)
    row = conn.execute(
        "SELECT subject FROM tokens WHERE hash = ? AND purpose = ? AND used_at IS NULL AND expires_at > ?",
        (hash_token(token or ""), purpose, time.time()),
    ).fetchone()
    return row[0] if row else None


def revoke(
    conn: sqlite3.Connection, token: str | None = None, *, subject: str | None = None, purpose: str | None = None
) -> int:
    """Delete one token, or every token for a subject (optionally one purpose). Returns rows removed."""
    ensure(conn)
    clauses, params = [], []
    if token:
        clauses.append("hash = ?")
        params.append(hash_token(token))
    if subject:
        clauses.append("subject = ?")
        params.append(subject)
    if purpose:
        clauses.append("purpose = ?")
        params.append(purpose)
    if not clauses:
        raise ValueError("revoke() needs a token, a subject or a purpose")
    cur = conn.execute("DELETE FROM tokens WHERE " + " AND ".join(clauses), params)
    conn.commit()
    return cur.rowcount


def purge_expired(conn: sqlite3.Connection) -> int:
    ensure(conn)
    cur = conn.execute("DELETE FROM tokens WHERE expires_at <= ? OR used_at IS NOT NULL", (time.time() - 86400,))
    conn.commit()
    return cur.rowcount


# ---- sessions: a long-lived multi-use token in an HttpOnly cookie ----


def start_session(conn: sqlite3.Connection, subject: str, ttl: int = SESSION_TTL) -> str:
    return issue(conn, "session", subject, ttl)


def session_subject(conn: sqlite3.Connection, token: str | None) -> str | None:
    return check(conn, token, "session") if token else None


def end_session(conn: sqlite3.Connection, token: str | None) -> int:
    return revoke(conn, token) if token else 0


def is_tls(headers) -> bool:
    """True behind a TLS-terminating proxy (Caddy, cloudflared set X-Forwarded-Proto) or when COOKIE_SECURE=1."""
    return config.flag("COOKIE_SECURE") or (headers.get("X-Forwarded-Proto") or "").lower() == "https"


def set_cookie(name: str, value: str, *, max_age: int = SESSION_TTL, secure: bool, path: str = "/") -> str:
    """Value for a Set-Cookie header: HttpOnly, SameSite=Lax, Secure when behind TLS."""
    parts = [f"{name}={value}", f"Path={path}", f"Max-Age={max_age}", "HttpOnly", "SameSite=Lax"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_cookie(name: str, path: str = "/") -> str:
    return f"{name}=; Path={path}; Max-Age=0; HttpOnly; SameSite=Lax"


def read_cookie(headers, name: str) -> str | None:
    jar = SimpleCookie()
    try:
        jar.load(headers.get("Cookie") or "")
    except Exception:  # noqa: BLE001 - a malformed cookie header is just "no cookie"
        return None
    return jar[name].value if name in jar else None


def constant_time_equal(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())
