"""safefs: table-driven checks of the hardened read/write primitives."""
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import safefs  # noqa: E402


class SafefsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.d = Path(self._tmp.name)

    def _make(self, kind: str) -> Path:
        p = self.d / f"f_{kind}"
        if os.path.lexists(p):
            return p
        if kind == "regular":
            p.write_bytes(b'{"a":1}')
        elif kind == "symlink":
            (self.d / "target").write_bytes(b"x")
            p.symlink_to(self.d / "target")
        elif kind == "hardlink":
            (self.d / "orig").write_bytes(b"x")
            os.link(self.d / "orig", p)
        elif kind == "fifo":
            os.mkfifo(p)
        elif kind == "directory":
            p.mkdir()
        elif kind == "missing":
            pass
        return p

    def test_read_small_table(self):
        # (kind, kwargs, expected bytes or None)
        table = [
            ("regular", {}, b'{"a":1}'),
            ("missing", {}, None),
            ("symlink", {}, None),
            ("fifo", {}, None),
            ("directory", {}, None),
            ("hardlink", {}, b"x"),                     # nlink is only refused when the caller asks
            ("hardlink", {"max_nlink": 1}, None),
            ("regular", {"max_nlink": 1}, b'{"a":1}'),
        ]
        for kind, kw, want in table:
            with self.subTest(kind=kind, kw=kw):
                self.assertEqual(safefs.read_small(self._make(kind), 4096, **kw), want)

    def test_oversize_modes(self):
        p = self.d / "big"
        p.write_bytes(b"x" * 100)
        self.assertIsNone(safefs.read_small(p, 99))
        self.assertEqual(safefs.read_small(p, 100), b"x" * 100)
        self.assertEqual(len(safefs.read_small(p, 99, oversize="truncate")), 100)    # cap + 1: the caller can tell "more"
        self.assertEqual(len(safefs.read_small(p, 10, oversize="truncate")), 11)

    def test_wrong_owner(self):
        p = self._make("regular")
        with mock.patch("os.getuid", return_value=os.getuid() + 1):
            self.assertIsNone(safefs.read_small(p, 4096))
            self.assertEqual(safefs.read_small(p, 4096, own_uid=False), b'{"a":1}')
            with self.assertRaises(safefs.UnsafeFile) as cm:
                safefs.open_regular(p)
            self.assertEqual(cm.exception.reason, safefs.UnsafeFile.FOREIGN_OWNER)

    def test_open_regular_reasons(self):
        for kind, reason in (("fifo", safefs.UnsafeFile.NOT_REGULAR), ("directory", safefs.UnsafeFile.NOT_REGULAR),
                             ("hardlink", safefs.UnsafeFile.HARDLINK)):
            with self.subTest(kind=kind), self.assertRaises(safefs.UnsafeFile) as cm:
                safefs.open_regular(self._make(kind), max_nlink=1)
            self.assertEqual(cm.exception.reason, reason)
        with self.assertRaises(FileNotFoundError):
            safefs.open_regular(self._make("missing"))
        with self.assertRaises(OSError) as cm:                  # a symlink is a plain open error (ELOOP), not UnsafeFile
            safefs.open_regular(self._make("symlink"))
        self.assertNotIsInstance(cm.exception, safefs.UnsafeFile)

    def test_dir_fd_variant(self):
        (self.d / "n.json").write_bytes(b"ok")
        dfd = os.open(self.d, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.assertEqual(safefs.read_small("n.json", 10, dir_fd=dfd), b"ok")
            safefs.write_atomic("m.json", b"new", dir_fd=dfd, token_bytes=6, fsync_dir=True)
        finally:
            os.close(dfd)
        self.assertEqual((self.d / "m.json").read_bytes(), b"new")

    def test_read_capped(self):
        p = self.d / "c"
        p.write_bytes(b"y" * 70000)
        fd = os.open(p, os.O_RDONLY)
        try:
            self.assertEqual(len(safefs.read_capped(fd, 70000)), 70000)
            os.lseek(fd, 0, os.SEEK_SET)
            with self.assertRaises(safefs.TooLarge):
                safefs.read_capped(fd, 69999)
        finally:
            os.close(fd)

    def test_write_atomic_replaces_and_leaves_no_temp(self):
        dest = self.d / "job.json"
        dest.write_bytes(b"old")
        safefs.write_atomic(dest, b"new")
        self.assertEqual(dest.read_bytes(), b"new")
        self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o600)
        self.assertEqual([p.name for p in self.d.iterdir()], ["job.json"])

    def test_write_atomic_failure_removes_temp_and_keeps_old(self):
        dest = self.d / "job.json"
        dest.write_bytes(b"old")
        with mock.patch("os.replace", side_effect=OSError("boom")), self.assertRaises(OSError):
            safefs.write_atomic(dest, b"new")
        self.assertEqual(dest.read_bytes(), b"old")
        self.assertEqual([p.name for p in self.d.iterdir()], ["job.json"])

    def test_write_atomic_refuses_planted_temp_symlink(self):
        # O_EXCL|O_NOFOLLOW: a predictable temp name cannot be pre-planted as a link; simulate by fixing the token.
        victim = self.d / "victim"
        victim.write_bytes(b"keep")
        (self.d / ".job.json.00000000.tmp").symlink_to(victim)
        with mock.patch("secrets.token_hex", return_value="00000000"), self.assertRaises(FileExistsError):
            safefs.write_atomic(self.d / "job.json", b"new")
        self.assertEqual(victim.read_bytes(), b"keep")

    def test_create_exclusive(self):
        p = self.d / "new"
        safefs.create_exclusive(p, b"abc")
        self.assertEqual(p.read_bytes(), b"abc")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        with self.assertRaises(FileExistsError):
            safefs.create_exclusive(p, b"zzz")
        self.assertEqual(p.read_bytes(), b"abc")
        link = self.d / "lnk"
        link.symlink_to(self.d / "elsewhere")
        with self.assertRaises(OSError):
            safefs.create_exclusive(link, b"x")
        self.assertFalse((self.d / "elsewhere").exists())


if __name__ == "__main__":
    unittest.main()
