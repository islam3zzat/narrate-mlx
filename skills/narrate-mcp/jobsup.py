"""Per-job supervisor: runs one already-built CLI command so that the job can outlive the process that started it.

    python -I jobsup.py <job_dir> <deadline_epoch> [--grace SECONDS] [--stdin-input] -- <argv...>

The server (runner.py) starts this with `start_new_session=True`; it forks once more and the launcher exits at once, so
the supervisor is reparented to launchd and never stays a child of the server. The surviving process makes itself the
leader of a new session and group (`setsid`: pgid == pid), writes `sup.json` (pid and group; the server reads the start time itself) into the job directory, and
then supervises. Everything it needs is in its arguments and the job directory; it never builds or changes a command
(policy.py builds `<argv...>`) and its environment is passed on to the command unchanged.

What it does, stdlib only:
  * stdin/stdout are /dev/null; stderr is the job's `stderr.log` (opened by the server, append mode). The command's
    stderr is a pipe into this process, copied into the log up to MAX_LOG_BYTES, so a dead server can never cause EPIPE.
  * `--stdin-input` makes `input.txt` of the job directory the command's stdin (a file, so no pipe to anybody).
  * The command runs in this process's group. Only this process signals the group: SIGTERM, then SIGKILL after the grace
    period, to every other member (never to itself, so `exit.json` is always written first).
  * The ABSOLUTE deadline (epoch seconds), SIGTERM/SIGINT to the supervisor, and a `cancel` marker file in the job
    directory (polled) all start that sequence. The deadline records `timed_out`, the others `cancelled`.
  * When the command exits it writes `exit.json` {v, code, signal, timed_out, cancelled, finished} atomically (temp file
    + os.replace, 0600), removes leftovers of the group, and exits with the command's code (128+N for signal N).
`read_small_json` / `parse_exit` / `parse_sup` are the hardened readers the server uses for those two files.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time

EXIT_FILE = "exit.json"
SUP_FILE = "sup.json"
CANCEL_FILE = "cancel"
INPUT_FILE = "input.txt"
MAX_LOG_BYTES = 1 << 20
MAX_JSON_BYTES = 4096
MAX_INPUT_BYTES = 64 * 1024     # = jobs.MAX_INPUT_BYTES
MAX_DEADLINE_AHEAD_S = 24 * 3600.0   # far above the longest job timeout (1 h); a larger deadline is a bug or an attack
DEFAULT_GRACE_S = 12.0
KILL_WAIT_S = 2.0
LEFTOVER_GRACE_S = 0.5
POLL_S = 0.1
MARKER_POLL_S = 0.5
PS = "/bin/ps"
PS_ENV = {"LC_ALL": "C", "TZ": "UTC", "PATH": "/usr/bin:/bin"}   # same pinned environment as runner.run_ps


# ---- hardened file reads (shared with runner.py; mirrors _EventsTailer.read) ----

def read_small_json(path: str | os.PathLike, cap: int = MAX_JSON_BYTES) -> dict | None:
    """A JSON object from a regular file we own, never through a symlink, never more than `cap` bytes; else None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > cap:
            return None
        raw = os.read(fd, cap + 1)
        if len(raw) > cap:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    return data if isinstance(data, dict) else None


def _int(v: object, lo: int, hi: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def parse_exit(d: dict | None) -> dict | None:
    """Validated exit info {code, signal, timed_out, cancelled, finished, spawn_error?, spawn_detail?}, or None."""
    if not isinstance(d, dict) or d.get("v") != 1:
        return None
    code, sig = d.get("code"), d.get("signal")
    if not (code is None or _int(code, 0, 255)) or not (sig is None or _int(sig, 1, 64)):
        return None
    if not isinstance(d.get("timed_out"), bool) or not isinstance(d.get("cancelled"), bool):
        return None
    fin = d.get("finished")
    if isinstance(fin, bool) or not isinstance(fin, (int, float)) or not math.isfinite(fin):
        return None
    out = {"code": code, "signal": sig, "timed_out": d["timed_out"], "cancelled": d["cancelled"], "finished": float(fin)}
    for key in ("spawn_error", "spawn_detail"):
        if d.get(key) is not None:
            if not isinstance(d[key], str) or len(d[key]) > 400:
                return None
            out[key] = d[key]
    if code is None and sig is None and "spawn_error" not in out:
        return None
    return out


def parse_sup(d: dict | None) -> dict | None:
    """Validated supervisor identity {pid, pgid, started}, or None. A supervisor always leads its own group."""
    if not isinstance(d, dict) or d.get("v") != 1:
        return None
    pid, pgid, started = d.get("pid"), d.get("pgid"), d.get("started")
    if not _int(pid, 2, 1 << 31) or pgid != pid:
        return None
    if started is not None and (not isinstance(started, str) or not 0 < len(started) <= 64):
        return None
    return {"pid": pid, "pgid": pgid, "started": started}


def read_exit(job_dir: str | os.PathLike) -> dict | None:
    return parse_exit(read_small_json(os.path.join(job_dir, EXIT_FILE)))


def read_sup(job_dir: str | os.PathLike) -> dict | None:
    return parse_sup(read_small_json(os.path.join(job_dir, SUP_FILE)))


def write_json_atomic(job_dir: str, name: str, obj: dict) -> None:
    tmp = os.path.join(job_dir, f".{name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps(obj, separators=(",", ":")).encode())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(job_dir, name))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---- process helpers ----

def group_others(pgid: int) -> list[int] | None:
    """Live (non-zombie) members of group `pgid` except this process, or None when `ps` cannot be read."""
    try:
        ps = subprocess.Popen([PS, "-A", "-o", "pid=,pgid=,stat="], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                              env=PS_ENV)
        out = ps.communicate(timeout=5)[0]
    except (OSError, subprocess.SubprocessError):
        return None
    me, pids = {os.getpid(), ps.pid}, []   # `ps` runs in our group too and lists itself
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
            pid, g = int(parts[0]), int(parts[1])
            if g == pgid and pid not in me and not parts[2].startswith("Z"):
                pids.append(pid)
    return pids


class _Group:
    """Signals the other members of our own group, each at most once per signal kind (a second SIGTERM can disturb a
    CLI that is already unwinding)."""

    def __init__(self, leader: subprocess.Popen):
        self.pgid, self.leader = os.getpgrp(), leader
        self.termed: set[int] = set()

    def signal_others(self, sig: int) -> list[int]:
        members = group_others(self.pgid)
        if members is None:  # cannot list: at least reach the command itself
            members = [self.leader.pid] if self.leader.poll() is None else []
        sent = []
        for pid in members:
            if sig == signal.SIGTERM:
                if pid in self.termed:
                    continue
                self.termed.add(pid)
            try:
                os.kill(pid, sig)
                sent.append(pid)
            except (ProcessLookupError, PermissionError):
                pass
        return sent

    def sweep(self, grace_s: float) -> None:
        """Leftovers of the group (e.g. Chromium started by the command): SIGTERM, grace, SIGKILL."""
        for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, KILL_WAIT_S)):
            if not group_others(self.pgid):
                return
            self.signal_others(sig)
            end = time.monotonic() + wait
            while time.monotonic() < end:
                time.sleep(0.1)
                if not group_others(self.pgid):
                    return


class _State:
    def __init__(self) -> None:
        self.cancel = threading.Event()


def _copy_log(src: int, cap_left: int) -> None:
    """Command stderr pipe -> fd 2 (the append-only log), capped; always reads to EOF so the command never blocks."""
    try:
        while True:
            chunk = os.read(src, 65536)
            if not chunk:
                return
            if cap_left > 0:
                part = chunk[:cap_left]
                try:
                    os.write(2, part)
                except OSError:
                    pass
                cap_left -= len(part)
    except OSError:
        return
    finally:
        try:
            os.close(src)
        except OSError:
            pass


def _open_input(job_dir: str) -> int:
    """input.txt as the command's stdin: never through a symlink, a regular file of ours, at most MAX_INPUT_BYTES. It is
    opened non-blocking so a FIFO planted in its place fails here instead of hanging the supervisor."""
    fd = os.open(os.path.join(job_dir, INPUT_FILE), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > MAX_INPUT_BYTES:
            raise OSError("input.txt is not a regular file of ours within the size limit")
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
    except BaseException:
        os.close(fd)
        raise
    return fd


def run(job_dir: str, deadline: float, cmd: list[str], grace_s: float = DEFAULT_GRACE_S, stdin_input: bool = False) -> int:
    """Supervise `cmd` in the calling process's own group (the caller is the group leader). Returns the exit status."""
    state = _State()
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, lambda *_: None)   # a handler, not SIG_IGN: handlers reset on exec, ignores would leak into the command
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: state.cancel.set())
    timed_out = cancelled = False
    if os.path.lexists(os.path.join(job_dir, CANCEL_FILE)):  # the server gave up on us while we were starting: run nothing
        write_json_atomic(job_dir, EXIT_FILE, {"v": 1, "code": None, "signal": None, "timed_out": False, "cancelled": True,
                                               "finished": time.time(), "spawn_error": "CancelledBeforeStart"})
        return 1
    stdin_fd = -1
    try:
        stdin_fd = _open_input(job_dir) if stdin_input else os.open(os.devnull, os.O_RDONLY)
        proc = subprocess.Popen(cmd, stdin=stdin_fd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=job_dir)
    except OSError as e:
        write_json_atomic(job_dir, EXIT_FILE, {"v": 1, "code": None, "signal": None, "timed_out": False, "cancelled": False,
                                               "finished": time.time(), "spawn_error": type(e).__name__, "spawn_detail": str(e)[:300]})
        return 127
    finally:
        if stdin_fd >= 0:
            os.close(stdin_fd)
    try:
        logged = os.fstat(2).st_size
    except OSError:
        logged = 0
    assert proc.stderr is not None
    drain = threading.Thread(target=_copy_log, args=(os.dup(proc.stderr.fileno()), max(0, MAX_LOG_BYTES - logged)), daemon=True)
    proc.stderr.close()
    drain.start()
    group = _Group(proc)
    next_marker = 0.0
    rc = None
    while rc is None:
        rc = proc.poll()
        if rc is not None:
            break
        now = time.time()
        if state.cancel.is_set():
            cancelled = True
        elif now >= next_marker:
            next_marker = now + MARKER_POLL_S
            cancelled = os.path.lexists(os.path.join(job_dir, CANCEL_FILE))
        if not cancelled and now >= deadline:
            timed_out = True
        if cancelled or timed_out:
            group.signal_others(signal.SIGTERM)
            end = time.monotonic() + grace_s
            while time.monotonic() < end and proc.poll() is None:
                time.sleep(0.05)
            if proc.poll() is None:
                group.signal_others(signal.SIGKILL)
                try:
                    proc.wait(KILL_WAIT_S)
                except subprocess.TimeoutExpired:
                    pass
            rc = proc.poll()
            if rc is None:  # unkillable (uninterruptible sleep): report what we know and stop supervising
                rc = -int(signal.SIGKILL)
            break
        time.sleep(POLL_S)
    code, sig = (rc, None) if rc >= 0 else (None, -rc)
    write_json_atomic(job_dir, EXIT_FILE, {"v": 1, "code": code, "signal": sig, "timed_out": timed_out, "cancelled": cancelled,
                                           "finished": time.time()})
    group.sweep(LEFTOVER_GRACE_S)
    drain.join(2.0)
    return rc if rc >= 0 else 128 + (-rc)


# ---- entry point ----

class UsageError(Exception):
    pass


def parse_args(argv: list[str]) -> tuple[str, float, float, bool, list[str]]:
    """Strict: <job_dir> <deadline> [--grace S] [--stdin-input] -- <cmd...>. Validates only the supervisor's own arguments."""
    if "--" not in argv:
        raise UsageError("missing '--' before the command")
    i = argv.index("--")
    head, cmd = argv[:i], argv[i + 1:]
    if len(head) < 2 or not cmd or not all(isinstance(c, str) and c and "\x00" not in c for c in cmd):
        raise UsageError("expected <job_dir> <deadline_epoch> [options] -- <command...>")
    job_dir = head[0]
    if not os.path.isabs(job_dir) or "\x00" in job_dir:
        raise UsageError("job_dir must be an absolute path")
    try:
        st = os.lstat(job_dir)
    except OSError as e:
        raise UsageError(f"job_dir: {e}") from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise UsageError("job_dir must be a real directory owned by you with mode 0700")
    try:
        deadline = float(head[1])
    except ValueError:
        raise UsageError("deadline_epoch is not a number") from None
    if not math.isfinite(deadline) or deadline <= 0:
        raise UsageError("deadline_epoch must be a positive finite number")
    if deadline > time.time() + MAX_DEADLINE_AHEAD_S:
        raise UsageError("deadline_epoch is more than 24 hours away")
    grace, stdin_input, rest = DEFAULT_GRACE_S, False, head[2:]
    while rest:
        opt = rest.pop(0)
        if opt == "--stdin-input":
            stdin_input = True
        elif opt == "--grace" and rest:
            try:
                grace = float(rest.pop(0))
            except ValueError:
                raise UsageError("--grace needs a number") from None
            if not math.isfinite(grace) or not 0 <= grace <= 600:
                raise UsageError("--grace must be between 0 and 600 seconds")
        else:
            raise UsageError(f"unknown option {opt!r}")
    return job_dir, deadline, grace, stdin_input, cmd


def main(argv: list[str]) -> int:
    try:
        job_dir, deadline, grace, stdin_input, cmd = parse_args(argv)
    except UsageError as e:
        print(f"jobsup: {e}", file=sys.stderr)
        return 2
    sys.stdout.flush()
    sys.stderr.flush()
    if os.fork() != 0:
        os._exit(0)   # the launcher: its parent (the server) reaps it; the child below is reparented to launchd
    os.setsid()       # not a group leader (its parent was): becomes leader of a new session and group, pgid == pid
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)
    os.close(devnull)
    try:
        write_json_atomic(job_dir, SUP_FILE, {"v": 1, "pid": os.getpid(), "pgid": os.getpgrp(), "started": None})
        return run(job_dir, deadline, cmd, grace, stdin_input)
    except BaseException as e:  # nothing may escape unreported: the log is the only place to say it
        print(f"jobsup: {type(e).__name__}: {e}", file=sys.stderr)
        return 70


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
