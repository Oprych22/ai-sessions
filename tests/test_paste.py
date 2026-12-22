"""Paste storage: type by magic bytes, saved names that never clash, prune only our own old files."""

import datetime
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import paste  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
NOW = datetime.datetime(2026, 11, 29, 14, 32, 5)


class PasteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "uploads"

    def test_sniff(self):
        self.assertEqual(paste.sniff(PNG), "png")
        self.assertEqual(paste.sniff(b"\xff\xd8\xff\xe0rest"), "jpg")
        self.assertEqual(paste.sniff(b"GIF89a...."), "gif")
        self.assertEqual(paste.sniff(b"GIF87a...."), "gif")
        self.assertEqual(paste.sniff(b"RIFF\x10\x00\x00\x00WEBPVP8 "), "webp")
        self.assertIsNone(paste.sniff(b"RIFF\x10\x00\x00\x00WAVEfmt "))
        self.assertIsNone(paste.sniff(b"<svg xmlns='x'>"))
        self.assertIsNone(paste.sniff(b"%PDF-1.7"))
        self.assertIsNone(paste.sniff(b""))

    def test_save_names_and_mode(self):
        p = paste.save(self.dir, PNG, now=NOW)
        self.assertEqual(p, self.dir / "2026-11-29-143205.png")
        self.assertEqual(p.read_bytes(), PNG)
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.dir.stat().st_mode & 0o777, 0o700)

    def test_save_same_second_gets_suffix(self):
        a = paste.save(self.dir, PNG, now=NOW)
        b = paste.save(self.dir, PNG + b"x", now=NOW)
        c = paste.save(self.dir, PNG + b"y", now=NOW)
        self.assertEqual([a.name, b.name, c.name],
                         ["2026-11-29-143205.png", "2026-11-29-143205-2.png", "2026-11-29-143205-3.png"])
        self.assertEqual(a.read_bytes(), PNG)
        self.assertEqual(b.read_bytes(), PNG + b"x")

    def test_save_rejects(self):
        for data, msg in ((b"", "empty"), (b"hello", "not an image"), (PNG + b"\x00" * paste.MAX_BYTES, "too big")):
            with self.assertRaises(ValueError) as cm:
                paste.save(self.dir, data, now=NOW)
            self.assertEqual(str(cm.exception), msg)
        self.assertFalse(self.dir.exists() and any(self.dir.iterdir()))

    def test_prune_only_old_matching_files(self):
        self.dir.mkdir()
        old_time = time.time() - 31 * 86400
        old = self.dir / "2026-10-01-120000.png"
        new = self.dir / "2026-11-28-120000.png"
        notes = self.dir / "notes.txt"
        for f in (old, new, notes):
            f.write_bytes(b"x")
        os.utime(old, (old_time, old_time))
        os.utime(notes, (old_time, old_time))
        self.assertEqual(paste.prune(self.dir), 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertTrue(notes.exists())

    def test_save_prunes(self):
        self.dir.mkdir(mode=0o700)
        old = self.dir / "2026-10-01-120000.png"
        old.write_bytes(b"x")
        t = time.time() - 31 * 86400
        os.utime(old, (t, t))
        paste.save(self.dir, PNG, now=NOW)
        self.assertFalse(old.exists())

    def test_recent_order_and_filter(self):
        self.assertEqual(paste.recent(self.dir), [])
        self.dir.mkdir()
        names = ["2026-11-29-100000.png", "2026-11-29-110000.jpg", "2026-11-29-120000.webp"]
        for i, n in enumerate(names):
            f = self.dir / n
            f.write_bytes(b"x")
            os.utime(f, (1000 + i, 1000 + i))
        (self.dir / "notes.txt").write_bytes(b"x")
        self.assertEqual([p.name for p in paste.recent(self.dir)], list(reversed(names)))
        self.assertEqual(len(paste.recent(self.dir, n=2)), 2)

    def test_name_re(self):
        self.assertTrue(paste.NAME_RE.match("2026-11-29-143205.png"))
        self.assertTrue(paste.NAME_RE.match("2026-11-29-143205-12.webp"))
        for bad in ("../2026-11-29-143205.png", "2026-11-29-143205.svg", "notes.txt", "2026-11-29-143205.png/x"):
            self.assertFalse(paste.NAME_RE.match(bad), bad)


if __name__ == "__main__":
    unittest.main()
