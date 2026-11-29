"""The heavy-work lock: the one complete implementation (standard library only).

Cross-process lock for heavy work (TTS, Chrome renders, stills, golden runs). Renders use up to 8 headless Chrome tabs
and TTS uses the GPU, so they must never overlap. One lock file, `$NARRATE_LOCK_DIR/heavy.lock` (default
`~/.cache/narrate-mlx/heavy.lock`, directory 0700, file 0600), is held with `fcntl.flock` for the whole heavy command.
The path never depends on a script, workdir or any other input. `NARRATE_LOCK_DIR` exists so tests can use a private
directory. `speak.py` uses this module directly; `skills/explainer-video/lock.py` is a thin adapter that loads this file
by path (its uv env is the one that cannot import speak's dependencies, so this file stays free of any).

* Waiting: the default is to wait (polling every 0.25 s, so there is no strict FIFO order) and to print one notice on
  stderr naming the holder. `wait=False`, or `NARRATE_LOCK_NOWAIT` (1, true, yes or on; anything else waits) when `wait`
  is None, raises `LockBusy` instead; `timeout` bounds a wait the same way.
* Holder info: after acquiring, the holder writes `{"pid", "label", "started"}` into the lock file (unversioned; the MCP
  server reads it through `parse_holder`). Waiters only read it for the notice, so a torn read just shows "unknown".
* Crashes: flock is tied to the open file description, so the kernel drops it when the holder dies, including on
  SIGKILL; there is never a stale lock to clean up. Caveat: children the dead holder spawned (uv, Chrome, a TTS
  process) are not killed by SIGKILL and keep working without the lock until they exit; Python opens the lock fd
  non-inheritable, so they do not keep the lock itself alive either.
* Re-entrancy: within one process a nested `heavy()` just counts depth. Across processes the holder exports
  `NARRATE_LOCK_HELD=<its pid>`. A process skips acquisition only if that pid is alive, is one of its own ancestors, is
  the pid recorded in the lock file, and the lock is really held. An unrelated process with a copied or stale env value
  fails the ancestor check and queues like everyone else. So does a process orphaned from its holder (an intermediate
  parent died): by design it queues behind the holder. The ancestor walk calls `/bin/ps` by absolute path with a 1 s
  timeout per hop, so neither PATH nor a slow `ps` can change it.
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

ENV_DIR = "NARRATE_LOCK_DIR"
ENV_NOWAIT = "NARRATE_LOCK_NOWAIT"
ENV_HELD = "NARRATE_LOCK_HELD"
POLL_SECONDS = 0.25
HOLDER_READ_BYTES = 4096
_BUSY = (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)


class LockBusy(Exception):
    """The heavy lock is held by another process and we were told not to wait (or the timeout ran out)."""

    def __init__(self, message, holder=None):
        super().__init__(message)
        self.holder = holder


class LockUnavailable(OSError):
    """The lock directory or file cannot be used safely (symlink, wrong owner, group/other-writable, not writable)."""


def nowait_from_env():
    return os.environ.get(ENV_NOWAIT, "").strip().lower() in ("1", "true", "yes", "on")


def lock_path():
    base = os.environ.get(ENV_DIR, "").strip()
    return (Path(base).expanduser() if base else Path.home() / ".cache/narrate-mlx") / "heavy.lock"


def _open_lock():
    path = lock_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(path.parent)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise OSError(f"{path.parent} is not a directory owned by you and closed to group/other writes; refusing to put the heavy lock there")
        return os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        raise LockUnavailable(str(e)) from e


def parse_holder(raw):
    """The holder record from the first HOLDER_READ_BYTES of the lock file (`{"pid": int, "label": ..., "started": ...}`),
    or None when empty, torn or not a record. Pure: the single definition of the record's shape for readers."""
    try:
        info = json.loads(raw[:HOLDER_READ_BYTES].decode("utf-8")) if raw.strip(b"\0 \n") else None
    except ValueError:
        return None
    return info if isinstance(info, dict) and isinstance(info.get("pid"), int) else None


def read_holder(fd):
    try:
        return parse_holder(os.pread(fd, HOLDER_READ_BYTES, 0))
    except OSError:
        return None


def _ppid(pid):
    try:
        out = subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=1).stdout
        return int(out.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _is_ancestor(pid):
    cur, seen = os.getpid(), set()
    while cur > 1 and cur not in seen:
        seen.add(cur)
        cur = _ppid(cur)
        if cur is None:
            return False
        if cur == pid:
            return True
    return False


def _held_by_ancestor(fd):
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
        return e.errno in _BUSY   # held by someone: the ancestor
    fcntl.flock(fd, fcntl.LOCK_UN)   # nobody held it: the token is stale
    return False


_depth = 0


@contextlib.contextmanager
def heavy(label, wait=None, timeout=None):
    """Hold the heavy lock for the block. Re-entrant within a process and inside a holder's child processes.
    `wait=None` follows NARRATE_LOCK_NOWAIT. Raises LockBusy (busy / timed out) or LockUnavailable (unsafe directory)."""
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


def _flock(fd, label, wait, timeout):
    announced = False
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError as e:
            if e.errno not in _BUSY:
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
