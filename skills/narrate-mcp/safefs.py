"""Hardened file primitives shared by the server modules and the supervisor (stdlib only, no package imports).

Two idioms recur across narrate-mcp and used to be copied by hand:

  * reading a small file safely: `O_NOFOLLOW|O_NONBLOCK` open (a planted FIFO fails instead of hanging; a symlink is
    refused), then `fstat` on the OPEN fd: regular file, optionally our uid, optionally not hardlinked, optionally capped.
  * replacing a file atomically: an `O_EXCL|O_NOFOLLOW` 0600 temp file in the destination directory, write, fsync,
    `os.replace`, with the temp removed on any failure.

Each caller keeps its own policy through explicit parameters (`own_uid`, `max_nlink`, `oversize`); nothing here decides
for them. jobsup.py runs under `python -I` and adds this directory to `sys.path` itself before importing it.
"""
from __future__ import annotations

import contextlib
import os
import secrets
import stat

READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class UnsafeFile(OSError):
    """The path opened, but is not an acceptable file. `reason` is one of NOT_REGULAR, FOREIGN_OWNER, HARDLINK."""

    NOT_REGULAR = "not_regular"
    FOREIGN_OWNER = "foreign_owner"
    HARDLINK = "hardlink"

    def __init__(self, reason: str, path: object = ""):
        super().__init__(f"unsafe file ({reason}): {path}")
        self.reason = reason


class TooLarge(OSError):
    """The file is larger than the caller's cap."""


def open_regular(path: str | os.PathLike, *, dir_fd: int | None = None, own_uid: bool = True, max_nlink: int | None = None) -> int:
    """Open `path` for reading without following a final symlink and without blocking, and fstat-check the open fd:
    a regular file (else UnsafeFile NOT_REGULAR), owned by us when `own_uid` (FOREIGN_OWNER), with at most `max_nlink`
    links when given (HARDLINK). Checks run in that order. Open errors (ENOENT, ELOOP for a symlink, ...) propagate
    as plain OSError. The caller closes the returned fd; the O_NONBLOCK flag stays set on it."""
    fd = os.open(path, READ_FLAGS, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFile(UnsafeFile.NOT_REGULAR, path)
        if own_uid and st.st_uid != os.getuid():
            raise UnsafeFile(UnsafeFile.FOREIGN_OWNER, path)
        if max_nlink is not None and st.st_nlink > max_nlink:
            raise UnsafeFile(UnsafeFile.HARDLINK, path)
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_capped(fd: int, cap: int) -> bytes:
    """Everything from `fd`, raising TooLarge as soon as more than `cap` bytes have been seen."""
    chunks, total = [], 0
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > cap:
            raise TooLarge(f"more than {cap} bytes")
        chunks.append(chunk)


def read_small(path: str | os.PathLike, cap: int, *, dir_fd: int | None = None, own_uid: bool = True,
               max_nlink: int | None = None, oversize: str = "reject") -> bytes | None:
    """The file's bytes, or None when it is missing, a symlink/FIFO/foreign/hardlinked (per the parameters), unreadable or
    larger than `cap`. `oversize="reject"` (the default) refuses a file whose size exceeds `cap` (also checked on the bytes
    read, in case it grew); `oversize="truncate"` skips the size check and returns at most `cap + 1` bytes, so the caller
    can tell 'exactly cap' from 'more'."""
    try:
        fd = open_regular(path, dir_fd=dir_fd, own_uid=own_uid, max_nlink=max_nlink)
    except OSError:
        return None
    try:
        if oversize == "reject" and os.fstat(fd).st_size > cap:
            return None
        raw = os.read(fd, cap + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if oversize == "reject" and len(raw) > cap:
        return None
    return raw


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def create_exclusive(path: str | os.PathLike, data: bytes = b"", *, dir_fd: int | None = None) -> None:
    """Create a new 0600 file (never over an existing path, never through a symlink) holding `data`. No fsync, no rename."""
    fd = os.open(path, CREATE_FLAGS, 0o600, dir_fd=dir_fd)
    try:
        write_all(fd, data)
    finally:
        os.close(fd)


def write_atomic(path: str | os.PathLike, data: bytes, *, dir_fd: int | None = None, token_bytes: int = 4, fsync_dir: bool = False) -> None:
    """Atomically replace `path` with `data`: `.<name>.<random>.tmp` beside it (O_EXCL, 0600), write, fsync, os.replace; the
    temp is unlinked if anything fails before the rename. With `dir_fd`, `path` is a bare name relative to that directory
    fd (temp and rename both happen there); `fsync_dir` then also fsyncs the directory after the rename."""
    base = os.path.basename(os.fspath(path))
    tmp_name = f".{base}.{secrets.token_hex(token_bytes)}.tmp"
    tmp = tmp_name if dir_fd is not None else os.path.join(os.path.dirname(os.fspath(path)), tmp_name)
    fd = os.open(tmp, CREATE_FLAGS, 0o600, dir_fd=dir_fd)
    renamed = False
    try:
        try:
            write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        renamed = True
        if fsync_dir and dir_fd is not None:
            os.fsync(dir_fd)
    finally:
        if not renamed:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=dir_fd)
