"""Cross-process lock for heavy work (TTS, Chrome renders, stills, golden runs). Standard library only.

Renders use up to 8 headless Chrome tabs and TTS uses the GPU, so they must never overlap. One lock file,
`$NARRATE_LOCK_DIR/heavy.lock` (default `~/.cache/narrate-mlx/heavy.lock`, directory 0700, file 0600), is held
with `fcntl.flock` for the whole heavy command. The path never depends on a script, workdir or any other input.
`NARRATE_LOCK_DIR` exists so tests can use a private directory.

* Waiting: the default is to wait (polling every 0.25 s, so there is no strict FIFO order) and to print one notice
  on stderr naming the holder. `--no-wait` / `NARRATE_LOCK_NOWAIT` (1, true, yes or on; anything else waits) raises `LockBusy` instead (`acquire_or_die`
  turns that into an `explainer:` error).
* Holder info: after acquiring, the holder writes `{"pid", "label", "started"}` into the lock file. Waiters only
  read it for the notice, so a torn read just shows "unknown".
* Crashes: flock is tied to the open file description, so the kernel drops it when the holder dies, including on
  SIGKILL; there is never a stale lock to clean up. Caveat: children the dead holder spawned (uv, Chrome, a TTS
  process) are not killed by SIGKILL and keep working without the lock until they exit; Python opens the lock fd
  non-inheritable, so they do not keep the lock itself alive either.
* Re-entrancy: the holder exports `NARRATE_LOCK_HELD=<its pid>`. A process skips acquisition only if that pid is
  alive, is one of its own ancestors, is the pid recorded in the lock file, and the lock is really held. An
  unrelated process with a copied or stale env value fails the ancestor check and queues like everyone else. So does a
  process orphaned from its holder (an intermediate parent died): by design it queues behind the holder. The ancestor
  walk calls `/bin/ps` by absolute path with a 1 s timeout per hop, so neither PATH nor a slow `ps` can change it.

`skills/speak/heavylock.py` is a deliberate, smaller copy of this protocol (speak's uv env cannot import this
module); `test_lock.py` checks that the two interoperate.
"""
from __future__ import annotations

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

ENV_DIR = "NARRATE_LOCK_DIR"
ENV_NOWAIT = "NARRATE_LOCK_NOWAIT"
ENV_HELD = "NARRATE_LOCK_HELD"
POLL_SECONDS = 0.25


class LockBusy(Exception):
    """The heavy lock is held by another process and we were told not to wait (or the timeout ran out)."""

    def __init__(self, message: str, holder: dict | None = None):
        super().__init__(message)
        self.holder = holder


def lock_path() -> Path:
    base = os.environ.get(ENV_DIR, "").strip()
    return (Path(base).expanduser() if base else Path.home() / ".cache/narrate-mlx") / "heavy.lock"


def nowait_from_env() -> bool:
    return os.environ.get(ENV_NOWAIT, "").strip().lower() in ("1", "true", "yes", "on")


def _open_lock() -> int:
    path = lock_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path.parent)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise OSError(f"{path.parent} is not a directory owned by you and closed to group/other writes; refusing to put the heavy lock there")
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)


def read_holder(fd: int) -> dict | None:
    try:
        raw = os.pread(fd, 4096, 0)
        info = json.loads(raw.decode("utf-8")) if raw.strip(b"\0 \n") else None
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) and isinstance(info.get("pid"), int) else None


def _ppid(pid: int) -> int | None:
    try:
        out = subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=1).stdout
        return int(out.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _is_ancestor(pid: int) -> bool:
    cur, seen = os.getpid(), set()
    while cur > 1 and cur not in seen:
        seen.add(cur)
        cur = _ppid(cur)
        if cur is None:
            return False
        if cur == pid:
            return True
    return False


def _held_by_ancestor(fd: int) -> bool:
    """True when the env token names a live ancestor that the lock file lists as holder while the lock is held."""
    raw = os.environ.get(ENV_HELD, "").strip()
    if not raw.isdigit():
        return False
    pid = int(raw)
    info = read_holder(fd)
    if pid == os.getpid() or not info or info["pid"] != pid or not _is_ancestor(pid):
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        return e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)   # held by someone: the ancestor
    fcntl.flock(fd, fcntl.LOCK_UN)   # nobody held it: the token is stale
    return False


_depth = 0


@contextlib.contextmanager
def heavy(label: str, wait: bool | None = None, timeout: float | None = None):
    """Hold the heavy lock for the block. Re-entrant within a process and inside a holder's child processes."""
    global _depth
    if _depth:
        _depth += 1
        try:
            yield
        finally:
            _depth -= 1
        return
    fd = _open_lock()
    try:
        if _held_by_ancestor(fd):
            yield
            return
        _flock(fd, label, not nowait_from_env() if wait is None else wait, timeout)
        prev = os.environ.get(ENV_HELD)
        os.environ[ENV_HELD] = str(os.getpid())
        _depth = 1
        try:
            yield
        finally:
            _depth = 0
            if prev is None:
                os.environ.pop(ENV_HELD, None)
            else:
                os.environ[ENV_HELD] = prev
            with contextlib.suppress(OSError):
                os.ftruncate(fd, 0)
    finally:
        os.close(fd)   # releases the flock


def _flock(fd: int, label: str, wait: bool, timeout: float | None) -> None:
    announced = False
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError as e:
            if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                raise
        holder = read_holder(fd)
        who = f"pid {holder['pid']} ({holder.get('label', '?')})" if holder else "another process"
        if not wait:
            raise LockBusy(f"heavy lock is held by {who}; wait for it to finish or run without --no-wait", holder)
        if deadline is not None and time.monotonic() >= deadline:
            raise LockBusy(f"timed out waiting for the heavy lock held by {who}", holder)
        if not announced:
            print(f"waiting for heavy lock held by {who}", file=sys.stderr, flush=True)
            announced = True
        time.sleep(POLL_SECONDS)
    os.ftruncate(fd, 0)
    os.pwrite(fd, json.dumps({"pid": os.getpid(), "label": label, "started": int(time.time())}).encode(), 0)


def acquire_or_die(label: str, no_wait: bool, die, die_code=None) -> None:
    """Take the heavy lock for the rest of this process (released at exit, even on SIGKILL). `die(msg)` reports busy.
    A caller that wants machine-readable codes passes `die_code(msg, code)` instead ("lock_busy" / "lock_unusable")."""
    if die_code is None:
        def die_code(msg, code):
            die(msg)
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(heavy(label, wait=False if no_wait else None))
    except LockBusy as e:
        die_code(str(e), "lock_busy")
    except OSError as e:
        die_code(f"cannot use the heavy lock: {e}", "lock_unusable")
    import atexit
    atexit.register(stack.close)
