"""Images pasted on the board's /paste page, saved under PASTE_DIR so Claude can read them by path.

No HTTP here: app.py wraps these with Basic auth and the strict Origin check. Type is decided by magic bytes only
(PNG, JPEG, GIF, WebP). Names are YYYY-MM-DD-HHMMSS.<ext> in local time, with -2, -3... on a clash; files mode 600,
folder 700. Each save first prunes saved-name files older than 30 days; nothing else in the folder is touched.
"""

import datetime
import os
import re
import time
from pathlib import Path

MAX_BYTES = 10 * 1024 * 1024
NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{6}(-\d+)?\.(png|jpg|gif|webp)\Z")
CONTENT_TYPES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


def sniff(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def save(folder: Path, data: bytes, now: datetime.datetime | None = None) -> Path:
    if not data:
        raise ValueError("empty")
    if len(data) > MAX_BYTES:
        raise ValueError("too big")
    ext = sniff(data)
    if ext is None:
        raise ValueError("not an image")
    folder = Path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    prune(folder)
    stem = (now or datetime.datetime.now()).strftime("%Y-%m-%d-%H%M%S")
    n = 1
    while True:
        path = folder / (f"{stem}.{ext}" if n == 1 else f"{stem}-{n}.{ext}")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            n += 1
            continue
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return path


def prune(folder: Path, days: int = 30, now: float | None = None) -> int:
    cutoff = (now if now is not None else time.time()) - days * 86400
    removed = 0
    try:
        entries = list(os.scandir(folder))
    except FileNotFoundError:
        return 0
    for e in entries:
        if NAME_RE.match(e.name) and e.is_file(follow_symlinks=False) and e.stat(follow_symlinks=False).st_mtime < cutoff:
            try:
                os.unlink(e.path)
                removed += 1
            except FileNotFoundError:
                pass
    return removed


def recent(folder: Path, n: int = 10) -> list[Path]:
    try:
        entries = [e for e in os.scandir(folder) if NAME_RE.match(e.name) and e.is_file(follow_symlinks=False)]
    except FileNotFoundError:
        return []
    entries.sort(key=lambda e: e.stat(follow_symlinks=False).st_mtime, reverse=True)
    return [Path(e.path) for e in entries[:n]]
