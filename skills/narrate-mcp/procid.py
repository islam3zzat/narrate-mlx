"""Process identity and the process table (pure, stdlib only, no package imports).

One place for everything that asks `ps` who a pid is: the pinned `ps` runner (`LC_ALL=C`, `TZ=UTC`, absolute /bin/ps),
the start-time helpers behind pid-reuse protection (`ps_started`, `same_start`, `identity_matches`, `alive`), the full
process-table snapshot (`ps_table`) and the live-members-of-a-group query the supervisor uses (`group_others`).
Shared by runner.py (server side) and jobsup.py (the detached supervisor, which adds this directory to sys.path itself).
"""
from __future__ import annotations

import calendar
import os
import subprocess
import time
from typing import NamedTuple

PS = "/bin/ps"
PS_ENV = {"LC_ALL": "C", "TZ": "UTC", "PATH": "/usr/bin:/bin"}   # `ps` prints lstart in the caller's locale and zone: pin both
TABLE_FIELDS = "pid=,pgid=,uid=,stat=,lstart=,command="


class PsRow(NamedTuple):
    pid: int
    pgid: int
    uid: int
    stat: str
    lstart: str
    command: str


def run_ps(args: list[str], timeout: float = 3) -> str:
    """Output of absolute /bin/ps with a pinned environment (LC_ALL=C, TZ=UTC): the text of `lstart` must not depend on
    which locale or time zone the server that wrote a record, or the one that reads it, happens to run in."""
    try:
        return subprocess.run([PS, *args], capture_output=True, text=True, timeout=timeout, env=PS_ENV).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def ps_started(pid: int) -> str | None:
    """The process start time as `ps` prints it (C locale, UTC), or None when the pid does not exist."""
    try:
        out = run_ps(["-o", "lstart=", "-p", str(int(pid))]).strip()
    except (ValueError, OverflowError):
        return None
    return out or None


def lstart_epoch(lstart: str | None, utc: bool = True) -> float | None:
    """`ps -o lstart=` text as epoch seconds (UTC since this module pins TZ; `utc=False` reads a record written by a
    server that did not, in local time), or None if it does not parse."""
    if not lstart:
        return None
    try:
        t = time.strptime(" ".join(lstart.split()), "%a %b %d %H:%M:%S %Y")
        return float(calendar.timegm(t)) if utc else time.mktime(t)
    except (ValueError, OverflowError):
        return None


def same_start(recorded: str | None, current: str | None) -> bool:
    """`current` (from ps_started now) is the start time `recorded` names. Records written before ps was pinned hold a
    local-time string: accept those when they denote the same instant, so a live server is never judged dead by a format change."""
    if not recorded or not current:
        return False
    if recorded == current:
        return True
    now = lstart_epoch(current)
    return now is not None and any(lstart_epoch(recorded, utc) == now for utc in (True, False))


def alive(pid: int, started: str | None) -> bool:
    """True when `pid` exists and (when we know it) started at `started`: a reused pid has a different start time."""
    now = ps_started(pid)
    if now is None:
        return False
    return started is None or same_start(started, now)


def pgid_of(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OverflowError):
        return None


def identity_matches(pid: int, started: str | None, pgid: int | None = None) -> bool:
    """True only when `pid` is provably the supervisor we recorded: a known start time that `ps` still reports for the
    pid, and (when given) a pid that leads the group `pgid`. Unlike `alive`, an unknown start time proves nothing."""
    if not started or pid <= 1 or (pgid is not None and (pgid != pid or pgid_of(pid) != pgid)):
        return False
    return same_start(started, ps_started(pid))


def parse_table(out: str) -> list[PsRow]:
    """Rows of `ps -o pid=,pgid=,uid=,stat=,lstart=,command=` (lstart is five words); malformed lines are skipped."""
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 9)  # pid pgid uid stat <5 lstart words> command
        if len(parts) == 10 and parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit():
            rows.append(PsRow(int(parts[0]), int(parts[1]), int(parts[2]), parts[3], " ".join(parts[4:9]), parts[9]))
    return rows


def ps_table() -> list[PsRow]:
    """The whole process table (empty when `ps` cannot be read)."""
    return parse_table(run_ps(["-axww", "-o", TABLE_FIELDS], timeout=5))


def group_others(pgid: int) -> list[int] | None:
    """Live (non-zombie) members of group `pgid` except this process and the `ps` child that lists them (it runs in our
    group too and shows up in its own output), or None when `ps` cannot be read."""
    try:
        ps = subprocess.Popen([PS, "-axww", "-o", TABLE_FIELDS], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, env=PS_ENV)
    except OSError:
        return None
    try:
        out = ps.communicate(timeout=5)[0]
    except (OSError, subprocess.SubprocessError):
        ps.kill()
        ps.communicate()
        return None
    me = {os.getpid(), ps.pid}
    return [r.pid for r in parse_table(out) if r.pgid == pgid and r.pid not in me and not r.stat.startswith("Z")]
