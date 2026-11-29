"""Speak-side copy of the heavy-work lock (protocol documented in skills/explainer-video/lock.py). Standard library only.

Same file (`$NARRATE_LOCK_DIR` or `~/.cache/narrate-mlx`, `heavy.lock`), same JSON holder record, same
`NARRATE_LOCK_HELD` re-entrancy token. speak.py holds it only while synthesizing, never while the read-along
window waits on the user. flock is released by the kernel if the process dies, SIGKILL included.
"""
import contextlib
import errno
import fcntl
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

_BUSY = (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)


class LockBusy(Exception):
    pass


class LockUnavailable(Exception):
    """The lock directory or file cannot be used safely (symlink, wrong owner, group/other-writable, not writable)."""


def nowait_from_env():
    return os.environ.get("NARRATE_LOCK_NOWAIT", "").strip().lower() in ("1", "true", "yes", "on")


def lock_path() -> Path:
    base = os.environ.get("NARRATE_LOCK_DIR", "").strip()
    return (Path(base).expanduser() if base else Path.home() / ".cache/narrate-mlx") / "heavy.lock"


def _holder(fd):
    try:
        info = json.loads(os.pread(fd, 4096, 0).decode("utf-8"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) and isinstance(info.get("pid"), int) else None


def _is_ancestor(pid):
    cur, seen = os.getpid(), set()
    while cur > 1 and cur not in seen:
        seen.add(cur)
        try:
            cur = int(subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(cur)], capture_output=True, text=True, timeout=1).stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        if cur == pid:
            return True
    return False


def _held_by_ancestor(fd):
    raw = os.environ.get("NARRATE_LOCK_HELD", "").strip()
    info = _holder(fd)
    if not raw.isdigit() or not info or info["pid"] != int(raw) or int(raw) == os.getpid() or not _is_ancestor(int(raw)):
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        return e.errno in _BUSY
    fcntl.flock(fd, fcntl.LOCK_UN)
    return False


@contextlib.contextmanager
def heavy(label, wait=True):
    path = lock_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(path.parent)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise OSError(f"{path.parent} is not a directory owned by you and closed to group/other writes; refusing to put the heavy lock there")
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        raise LockUnavailable(str(e)) from e
    try:
        if _held_by_ancestor(fd):
            yield
            return
        announced = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in _BUSY:
                    raise
            h = _holder(fd)
            who = f"pid {h['pid']} ({h.get('label', '?')})" if h else "another process"
            if not wait:
                raise LockBusy(f"heavy lock is held by {who}; wait for it to finish or run without --no-wait")
            if not announced:
                print(f"waiting for heavy lock held by {who}", file=sys.stderr, flush=True)
                announced = True
            time.sleep(0.25)
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps({"pid": os.getpid(), "label": label, "started": int(time.time())}).encode(), 0)
        prev = os.environ.get("NARRATE_LOCK_HELD")
        os.environ["NARRATE_LOCK_HELD"] = str(os.getpid())
        try:
            yield
        finally:
            if prev is None:
                os.environ.pop("NARRATE_LOCK_HELD", None)
            else:
                os.environ["NARRATE_LOCK_HELD"] = prev
            with contextlib.suppress(OSError):
                os.ftruncate(fd, 0)
    finally:
        os.close(fd)
