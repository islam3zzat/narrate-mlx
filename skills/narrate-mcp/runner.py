"""Imperative side of a job: start the CLI under a per-job supervisor (jobsup.py), watch it, classify the outcome, kill its process group.

The CLI is only ever a child process (never imported) of the supervisor, which the server starts detached; the supervisor
leads the job's process group and reports the CLI's exit in `exit.json`. The CLI's stdout is discarded and its stderr is
untrusted text that is captured (capped) in `stderr.log` for the error detail only; stderr never decides a state. State
comes from the process lifecycle (`exit.json`) and from a read-only look at the heavy-lock holder record (see `holder_relation`).
A job runs in three parts, `spawn`, `observe`, `finalize`, so that a later server can take over a job it did not start.

`find_uv` and `find_speak_dir` are sanctioned copies of skills/explainer-video/env.py (find_uv, find_speak): that module
imports events and its helpers call die() -> sys.exit, so a long-lived server must not import it. Same pattern as
skills/speak/heavylock.py. `hf_model_cached` is a read-only copy of the check in skills/speak/speak.py.
"""
from __future__ import annotations

import asyncio
import calendar
import contextlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from struct import error as struct_error
from typing import Any, Awaitable, Callable, Mapping

import jobs
import jobsup
import policy
from jobs import JobState as S
from policy import ExplainerJobParams, SpeakParams

MAX_LOG_BYTES = jobsup.MAX_LOG_BYTES  # stderr.log never grows past this (the supervisor drops the rest of the stream)
SUP_START_WAIT_S = 2.0           # how long spawn() waits for the supervisor's sup.json
TAIL_BYTES = 2048                # what may reach error.detail
MAX_WAV_BYTES = 200 * 1024 * 1024
MIN_WAV_BYTES = 44
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MIN_PNG_BYTES = 67
MAX_PNG_BYTES = 50 * 1024 * 1024
MAX_PNG_DIM = 8192   # width and height limit for embedding: ffmpeg decodes the whole bitmap (60000x60000 is ~14 GB of RGBA)


class EmbedRefused(Exception):
    """The PNG is not embedded because its header claims impossible or unsafe dimensions. `code` is a typed error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def png_dimensions(raw: bytes) -> tuple[int, int] | None:
    """(width, height) from the IHDR chunk, which must directly follow the 8-byte signature; None when it is not there."""
    if len(raw) < 24 or not raw.startswith(PNG_MAGIC) or raw[8:12] != b"\x00\x00\x00\x0d" or raw[12:16] != b"IHDR":
        return None
    return int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")
MIN_MP4_BYTES = 128
MAX_MP4_BYTES = 2 * 1024 * 1024 * 1024
MAX_DOC_BYTES = 20 * 1024 * 1024
EVENTS_READ_CAP = 512 * 1024
MAX_ARTIFACTS = 64
DEFAULT_TIMEOUT_S = 900
DEFAULT_GRACE_S = 12.0
TIMEOUTS_BY_KIND: dict[str, float] = {
    "speak": 900.0,
    "audio": 1800.0,
    "render": 3600.0,
    "all": 3600.0,
    "review": 600.0,
    "verify": 600.0,
    "still": 600.0,
}
REQUIRED_DELIVERABLES: dict[str, frozenset[str]] = {
    "audio": frozenset({"wav", "json", "md"}),
    "render": frozenset({"mp4"}),
    "all": frozenset({"mp4"}),
    "still": frozenset({"png"}),
    "review": frozenset({"contact-sheet"}),
    "verify": frozenset(),
}
VALID_ARTIFACT_KINDS = frozenset({"mp4", "png", "contact-sheet", "wav", "json", "md"})
KOKORO_REPO = "mlx-community/Kokoro-82M-bf16"  # skills/speak/speak.py MODELS["kokoro"][0]

ERROR_MESSAGES = {
    "usage": "The CLI rejected the request.",
    "tts_failed": "Speech synthesis failed.",
    "render_failed": "Rendering or media muxing failed.",
    "verify_failed": "The rendered video differs from its stills in at least one scene.",
    "not_ready": "A required previous stage output is missing.",
    "script_invalid": "A script, ledger, or style failed validation.",
    "workdir_invalid": "The project directory is missing or unusable.",
    "not_found": "The requested project, video, or scene was not found.",
    "lock_unusable": "The shared heavy-work lock directory cannot be used safely.",
    "tool_missing": "A required tool (uv, node, ffmpeg, Chrome, or the skill) was not found.",
    "interrupted": "The job was cancelled because the server shut down.",
    "timeout": "The job ran past its time limit and was stopped.",
    "server_restarted": "The server that was running this job exited before it finished.",
    "internal": "The server hit an unexpected error while running this job.",
}


def with_node(env: dict[str, str]) -> None:
    """Desktop clients start servers with a minimal PATH: when `node` is not on it, add the newest nvm install."""
    if shutil.which("node", path=env.get("PATH")) is not None or not env.get("HOME"):
        return
    found = sorted(Path(env["HOME"]).glob(".nvm/versions/node/v*/bin/node"),
                   key=lambda p: [int(x) for x in re.findall(r"\d+", p.parts[-3])])
    if found:
        env["PATH"] = f"{found[-1].parent}:{env.get('PATH', '')}"


# ---- discovery (copies of skills/explainer-video/env.py; they return None instead of calling die()) ----

def find_uv(path_env: str | None = None, home: Path | None = None) -> str | None:
    """Original: env.find_uv()."""
    uv = shutil.which("uv", path=path_env)
    if uv:
        return uv
    home = home or Path.home()
    for p in (home / ".local/bin/uv", Path("/opt/homebrew/bin/uv"), Path("/usr/local/bin/uv")):
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def find_speak_dir(environ: Mapping[str, str], server_dir: Path) -> Path | None:
    """Original: env.find_speak(). $EXPLAINER_TTS_DIR comes first (only from the server's own environment, never from tool input), then the sibling skills/speak."""
    for c in (environ.get("EXPLAINER_TTS_DIR"), server_dir.parent / "speak"):
        if c and (Path(c) / "speak.py").is_file():
            return Path(c).resolve()
    return None


def hf_model_cached(environ: Mapping[str, str], home: Path, repo_id: str = KOKORO_REPO) -> bool:
    """Original: speak.py hf_cache_dir()/hf_model_cached(). Read-only."""
    hub = (environ.get("HF_HUB_CACHE") or "").strip()
    hf_home = (environ.get("HF_HOME") or "").strip()
    base = Path(hub).expanduser() if hub else (Path(hf_home).expanduser() / "hub" if hf_home else home / ".cache/huggingface/hub")
    snaps = base / f"models--{repo_id.replace('/', '--')}" / "snapshots"
    try:
        return snaps.is_dir() and any(p.is_dir() for p in snaps.iterdir())
    except OSError:
        return False


# ---- process identity ----

PS = "/bin/ps"
PS_ENV = {"LC_ALL": "C", "TZ": "UTC", "PATH": "/usr/bin:/bin"}   # `ps` prints lstart in the caller's locale and zone: pin both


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


def _pgid(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OverflowError):
        return None


# ---- the heavy lock, observed read-only ----

def read_holder(lock_file: Path) -> dict | None:
    """The holder record speak/explainer wrote into heavy.lock (`{"pid":..,"label":..,"started":..}`), or None.
    A plain read: never flock (taking the lock to look would race the real holders and change who waits)."""
    try:
        fd = os.open(lock_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None
        info = json.loads(os.pread(fd, 4096, 0).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    if isinstance(info, dict) and isinstance(info.get("pid"), int) and not isinstance(info["pid"], bool) and info["pid"] > 0:
        return info
    return None


def holder_relation(lock_file: Path, pgid: int) -> str:
    """'ours' when the recorded holder is in our child's process group, 'other' when it is another live process that
    plausibly holds the lock, 'none' otherwise. A record is stale (-> 'none') when its pid is dead, or alive but started
    AFTER the record was written (a reused pid): a real holder's process always starts before it writes its record.
    Coupled to the unversioned holder format of skills/speak/heavylock.py (guarded by a test that reads a real holder)."""
    info = read_holder(lock_file)
    if info is None:
        return "none"
    g = _pgid(info["pid"])
    if g is None:
        return "none"  # stale record of a dead process
    if g == pgid:
        return "ours"
    written, began = info.get("started"), lstart_epoch(ps_started(info["pid"]))
    if isinstance(written, (int, float)) and not isinstance(written, bool) and began is not None and began > written + 1:
        return "none"  # the pid now belongs to a process that did not exist when the record was written
    return "other"


def lock_holder_in_group(lock_file: Path, pgid: int) -> bool:
    return holder_relation(lock_file, pgid) == "ours"


def preflight_lock_dir(lock_dir: Path) -> None:
    """Same rule as heavylock.py: a real directory we own, closed to group/other writes. Raises OSError otherwise."""
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(lock_dir)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise OSError(f"{lock_dir} is not a directory owned by you and closed to group/other writes")


def resolve_lock_dir(environ: Mapping[str, str], home: Path) -> Path:
    """`$NARRATE_LOCK_DIR` from the server's own environment when set (absolute, no symlink, ours, closed to group/other
    writes: the heavylock.py rule), else ~/.cache/narrate-mlx. Raises OSError/ValueError when unusable."""
    raw = (environ.get("NARRATE_LOCK_DIR") or "").strip()
    if raw and not os.path.isabs(raw):
        raise ValueError(f"NARRATE_LOCK_DIR must be an absolute path (got {raw!r})")
    d = Path(raw) if raw else home / ".cache/narrate-mlx"
    preflight_lock_dir(d)
    return d


# ---- killing ----

def _group_gone(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):  # macOS answers EPERM for a group that holds only zombies
        return True
    return False


async def kill_group(pgid: int, grace_s: float = 5.0) -> int | None:
    """SIGTERM the whole process group, wait up to grace_s for it to vanish, then SIGKILL. Returns the last signal sent
    (None if the group was already gone). Only ever called with a group this server created (start_new_session)."""
    if pgid <= 1 or pgid == os.getpgrp():
        raise ValueError("refusing to signal that process group")
    sent = None
    for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return sent
        sent = int(sig)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            if _group_gone(pgid):
                return sent
            await asyncio.sleep(0.05)
    return sent


async def _wait_group_gone(pgid: int, timeout_s: float) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if _group_gone(pgid):
            return True
        await asyncio.sleep(0.05)
    return _group_gone(pgid)


def identity_matches(pid: int, started: str | None, pgid: int | None = None) -> bool:
    """True only when `pid` is provably the supervisor we recorded: a known start time that `ps` still reports for the
    pid, and (when given) a pid that leads the group `pgid`. Unlike `alive`, an unknown start time proves nothing."""
    if not started or pid <= 1 or (pgid is not None and (pgid != pid or _pgid(pid) != pgid)):
        return False
    return same_start(started, ps_started(pid))


def write_cancel_marker(job_dir: Path | None) -> bool:
    """Create the identity-free `cancel` marker (the supervisor polls for it). Always done BEFORE any signal: it names no pid, so it
    cannot hit a wrong process. Never follows a symlink."""
    if job_dir is None:
        return False
    try:
        os.close(os.open(job_dir / jobsup.CANCEL_FILE, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))
        return True
    except OSError:
        return False


def signal_supervisor(pid: int, started: str | None, pgid: int) -> bool:
    """The fast path of a cancel: SIGTERM to the supervisor pid alone, only when pid + start time + pgid == pid are proven NOW."""
    if pid <= 1 or pgid <= 1 or pgid == os.getpgrp() or not identity_matches(pid, started, pgid):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return False
    return True


async def kill_supervised(sup: "Sup", grace_s: float = 5.0, job_dir: Path | None = None) -> bool:
    """Stop a supervised job: SIGTERM to the supervisor ALONE (it forwards SIGTERM once, waits its grace, SIGKILLs the
    rest of the group, writes exit.json), so the CLI never gets the same SIGTERM twice. If the group is still there after
    the supervisor's own deadline, SIGKILL the group. Nothing is signalled unless the supervisor's pid AND start time
    still match and it leads the group (identity_matches); returns whether that held when asked. With `job_dir` the `cancel`
    marker is written first (it works even when the identity cannot be proved: the supervisor stops on its own)."""
    if sup.pgid <= 1 or sup.pgid == os.getpgrp() or sup.pid <= 1:
        raise ValueError("refusing to signal that process group")
    if _group_gone(sup.pgid):
        return True
    await asyncio.to_thread(write_cancel_marker, job_dir)
    if not await asyncio.to_thread(signal_supervisor, sup.pid, sup.started, sup.pgid):
        return False
    if await _wait_group_gone(sup.pgid, grace_s + jobsup.KILL_WAIT_S + 2.0):
        return True
    if await asyncio.to_thread(identity_matches, sup.pid, sup.started, sup.pgid):  # re-proved right before the group kill
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(sup.pgid, signal.SIGKILL)
            await _wait_group_gone(sup.pgid, 2.0)
    return True


class SpawnFailed(Exception):
    def __init__(self, code: str, detail: str | None = None):
        super().__init__(detail or code)
        self.code, self.detail = code, detail


class OwnershipLost(Exception):
    """Another server adopted, cancelled, or finished the job under us; stop observing without touching disk or processes."""

    def __init__(self, current: dict | None = None):
        super().__init__("job ownership lost")
        self.current = current


@dataclass(frozen=True)
class Sup:
    """The job's supervisor: it leads the job's process group (pgid == pid) and holds the CLI in it."""
    pid: int
    pgid: int
    started: str | None
    deadline: float = 0.0   # absolute epoch seconds the supervisor enforces


@dataclass
class Outcome:
    rec: dict
    exit: dict | None        # validated exit.json, or None when the supervisor vanished without writing it
    cancelled: bool          # this server asked for the stop (job_cancel / shutdown)
    backstop: bool           # the server-side timeout backstop fired
    detached: bool = False   # the server left the job running on purpose (shutdown with detach on): nothing to finalize


async def _await_exit(jd: Path, sup: Sup) -> dict | None:
    """Completes with the job's exit info as soon as `exit.json` is valid, or None when the supervisor is gone without having written one."""
    checks = 0
    while True:
        info = jobsup.read_exit(jd)
        if info is not None:
            return info
        if _pgid(sup.pid) != sup.pgid:  # the supervisor is gone (its pid no longer leads its group)
            return jobsup.read_exit(jd)  # written just before it left, or never
        checks += 1
        if sup.started and checks % 40 == 0:   # every ~2 s: detect pid reuse by an unrelated group leader
            if not await asyncio.to_thread(identity_matches, sup.pid, sup.started, sup.pgid):
                return jobsup.read_exit(jd)
        await asyncio.sleep(0.05)


def _log_tail(jd: Path) -> str:
    """The last TAIL_BYTES of stderr.log as text (untrusted; sanitized when it reaches error.detail)."""
    try:
        fd = os.open(jd / "stderr.log", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return ""
        return os.pread(fd, TAIL_BYTES, max(0, st.st_size - TAIL_BYTES)).decode("utf-8", "replace")
    except OSError:
        return ""
    finally:
        os.close(fd)


def _identity_provable(rec: dict) -> bool:
    """Kill nothing unless both the owner and the child have a recorded start time: without one a pid proves nothing."""
    child = rec.get("child") or {}
    return bool((rec.get("owner") or {}).get("started")) and bool(child.get("started"))


async def reap_orphan_child(rec: dict, grace_s: float = 5.0, job_dir: Path | None = None) -> bool:
    """For a record whose owner is dead: stop its child, but only if that very process (pid + start time) still leads
    its group. A supervised child (`child.sup`) gets the cancel marker and SIGTERM alone (kill_supervised); an older
    one (v1 record, no supervisor) its whole group."""
    child = rec.get("child")
    if not child or not isinstance(child.get("pid"), int) or not isinstance(child.get("pgid"), int) or not _identity_provable(rec):
        return False
    if not alive(child["pid"], child["started"]) or _pgid(child["pid"]) != child["pgid"] or child["pgid"] != child["pid"]:
        return False
    if child.get("sup") is True:
        return await kill_supervised(Sup(child["pid"], child["pgid"], child["started"]), grace_s, job_dir)
    await kill_group(child["pgid"], grace_s)
    return True


def _ps_table() -> list[tuple[int, int, int, str, str, str]]:
    out = run_ps(["-axww", "-o", "pid=,pgid=,uid=,stat=,lstart=,command="], timeout=5)
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 9)  # pid pgid uid stat <5 lstart words> command
        if len(parts) == 10 and parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit():
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3], " ".join(parts[4:9]), parts[9]))
    return rows


def _is_supervisor_cmd(cmd: str) -> bool:
    head = cmd.split(" -- ", 1)[0]
    tokens = head.split()
    if any(t == "-c" for t in tokens[:3]):
        return False
    return any(t == "jobsup.py" or t.endswith("/jobsup.py") for t in tokens)


async def reap_unrecorded_child(rec: dict, job_dir: Path, grace_s: float = 5.0) -> int:
    """A job that is `running` with no child recorded, owner dead: the owner died between starting the supervisor and
    recording it. Look for a process-group leader that IS a supervisor (`jobsup.py` in its command line) whose command
    line names this job's `out.wav` or `events.ndjson` (both embed the random job id) and that started at or after the
    job began; stop only those, by the cancel marker and SIGTERM to the supervisor pid alone. Any other leader is never
    signalled (an interactive `tail -f .../events.ndjson` matches the paths too). Needs a known owner start time."""
    began = rec.get("began")
    if rec.get("child") or not began or not (rec.get("owner") or {}).get("started"):
        return 0
    my_uid = os.getuid()
    needles = (str(job_dir / "out.wav"), str(job_dir / "events.ndjson"))
    stopped = 0
    for pid, pgid, uid, st, lstart, cmd in await asyncio.to_thread(_ps_table):
        t = lstart_epoch(lstart)
        if (pid == pgid and pid > 1 and uid == my_uid and not st.startswith("Z")
                and any(n in cmd for n in needles) and t is not None and t >= began - 2
                and pid != os.getpid() and _is_supervisor_cmd(cmd)):
            started = await asyncio.to_thread(ps_started, pid)   # the very process just listed
            if started is None or lstart_epoch(started) != t or not await kill_supervised(Sup(pid, pgid, started), grace_s, job_dir):
                continue
            stopped += 1
    return stopped


async def reap_dead_supervisor_group(rec: dict, job_dir: Path) -> str:
    """The supervisor died without `exit.json` (SIGKILL, OOM): its CLI may still run, unsupervised and without a deadline,
    holding the heavy lock. The supervisor's pid proves nothing any more, so the group is SIGKILLed only when ONE
    process-table snapshot shows all of: no live process with pid == pgid (a recycled supervisor pid would be a
    different process), the group has live members owned by us, every live member started at or after the recorded
    supervisor start, and at least one member's command line names this job's directory. Returns 'killed', 'none'
    (nothing left) or 'left' (something is there that we cannot prove ours: left alone, to be reported)."""
    sup = jobs.supervisor_of(rec)
    if sup is None or sup[0] <= 1 or sup[2] == os.getpgrp():
        return "left"
    pgid, since, my_uid = sup[2], lstart_epoch(sup[1]), os.getuid()
    table = await asyncio.to_thread(_ps_table)
    if any(pid == pgid and not st.startswith("Z") for pid, _, _, st, _, _ in table):   # a live process with the supervisor's pid exists
        return "left"
    members = [(pid, uid, lstart_epoch(ls), cmd) for pid, g, uid, st, ls, cmd in table if g == pgid and not st.startswith("Z")]
    if not members:
        return "none"
    if (since is None or any(uid != my_uid or t is None or t < since for _, uid, t, _ in members)
            or not any(str(job_dir) in cmd for _, _, _, cmd in members)):
        return "left"
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)
    await _wait_group_gone(pgid, 2.0)
    return "killed"


# ---- artifact validation & embedding ----

def _valid_wav_file(f: Any, size: int) -> bool:
    head = f.read(12)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return False
    f.seek(0)
    try:
        with wave.open(f) as w:  # read-only header parse; the position afterwards is the start of the sample data
            frame_bytes = w.getnchannels() * w.getsampwidth()
            return (1 <= w.getnchannels() <= 2 and 1 <= w.getsampwidth() <= 4 and 8000 <= w.getframerate() <= 192000
                    and w.getnframes() > 0 and f.tell() + w.getnframes() * frame_bytes <= size)
    except (wave.Error, EOFError, struct_error, RuntimeError):
        return False


def verify_wav(job_dir: Path, path: Path | str) -> Path | None:
    """The real path of a WAV that is safe to hand to a client, or None. It must live inside the real job dir, be a
    regular file (lstat: a symlink is refused), 44 B .. 200 MB, and start with RIFF....WAVE."""
    try:
        real_dir = Path(os.path.realpath(job_dir))
        p = Path(path)
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or not MIN_WAV_BYTES <= st.st_size <= MAX_WAV_BYTES:
            return None
        real = Path(os.path.realpath(p))
        if real.parent != real_dir:
            return None
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev):
                return None
            ok = _valid_wav_file(f, fst.st_size)
        return real if ok else None
    except (OSError, ValueError, OverflowError):
        return None


def _no_symlinks_under(real_root: Path, real_target: Path, raw_path: Path, workdir: Path | None = None) -> bool:
    if not real_target.is_relative_to(real_root) or real_target == real_root:
        return False
    if raw_path.is_absolute():
        if stat.S_ISLNK(os.lstat(raw_path).st_mode):
            return False
        for base in (workdir, real_root):
            if base is not None and raw_path.is_relative_to(base):
                cur_raw = base
                for part in raw_path.relative_to(base).parts:
                    cur_raw = cur_raw / part
                    if stat.S_ISLNK(os.lstat(cur_raw).st_mode):
                        return False
    cur = real_root
    for part in real_target.relative_to(real_root).parts:
        cur = cur / part
        if stat.S_ISLNK(os.lstat(cur).st_mode):
            return False
    return True


def verify_project_artifact(workdir: Path, kind: str, path: Path | str) -> Path | None:
    """Re-verify an explainer-video artifact inside `workdir`: no symlinks or hardlinks, owned by us, valid header/size."""
    if kind not in VALID_ARTIFACT_KINDS:
        return None
    try:
        real_wd = Path(os.path.realpath(workdir))
        p = Path(path)
        if not p.is_absolute():
            return None
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink > 1:
            return None
        real = Path(os.path.realpath(p))
        if not _no_symlinks_under(real_wd, real, p, workdir):
            return None
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or fst.st_nlink > 1:
                return None
            sz = fst.st_size
            if kind == "wav":
                ok = MIN_WAV_BYTES <= sz <= MAX_WAV_BYTES and _valid_wav_file(f, sz)
            elif kind == "mp4":
                head = f.read(12)
                ok = MIN_MP4_BYTES <= sz <= MAX_MP4_BYTES and len(head) >= 12 and head[4:8] == b"ftyp"
            elif kind in ("png", "contact-sheet"):
                head = f.read(8)
                ok = MIN_PNG_BYTES <= sz <= MAX_PNG_BYTES and head == PNG_MAGIC
            elif kind == "json":
                ok = 0 < sz <= MAX_DOC_BYTES
                if ok and sz <= 5 * 1024 * 1024:
                    json.loads(f.read(sz + 1).decode("utf-8"))
            else:  # "md"
                ok = 0 < sz <= MAX_DOC_BYTES
        return real if ok else None
    except (OSError, ValueError, OverflowError, UnicodeDecodeError):
        return None


def _find_ffmpeg(environ: Mapping[str, str] | None = None) -> str | None:
    ff = shutil.which("ffmpeg", path=(environ or os.environ).get("PATH"))
    if ff:
        return ff
    for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def embed_png(path: Path, *, max_bytes: int = policy.EMBED_PNG_MAX_BYTES,
              environ: Mapping[str, str] | None = None) -> bytes | None:
    """Read a verified PNG and downscale via ffmpeg pipe if over `max_bytes`. Returns <= max_bytes PNG bytes or None.
    Raises EmbedRefused (typed) when the IHDR is missing, zero or over MAX_PNG_DIM in either direction (checked before ffmpeg)."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink > 1 or not MIN_PNG_BYTES <= st.st_size <= MAX_PNG_BYTES:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev):
                return None
            raw = f.read(MAX_PNG_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_PNG_BYTES or not raw.startswith(PNG_MAGIC):
        return None
    dims = png_dimensions(raw)   # decided from the header alone, before anything decodes the image
    if dims is None:
        raise EmbedRefused("internal", "The PNG has no valid IHDR header chunk.")
    if dims[0] == 0 or dims[1] == 0:
        raise EmbedRefused("internal", "The PNG header claims a zero width or height.")
    if dims[0] > MAX_PNG_DIM or dims[1] > MAX_PNG_DIM:
        raise EmbedRefused("too_large", f"The PNG is {dims[0]}x{dims[1]} pixels; images over {MAX_PNG_DIM}x{MAX_PNG_DIM} are not embedded.")
    if len(raw) <= max_bytes:
        return raw
    ff = _find_ffmpeg(environ)
    if not ff:
        return None
    for width in (1280, 960, 720, 480, 360):
        try:
            r = subprocess.run(
                [ff, "-v", "error", "-y", "-f", "png_pipe", "-i", "pipe:0",
                 "-vf", f"scale='min({width},iw)':-2", "-c:v", "png", "-compression_level", "9",
                 "-f", "image2pipe", "pipe:1"],
                input=raw, capture_output=True, timeout=20, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode == 0 and r.stdout.startswith(PNG_MAGIC) and len(r.stdout) <= max_bytes:
            return r.stdout
    return None


# ---- running a job ----

class CancelToken:
    """Set by the server to stop watching a running job. reason: 'user' (job_cancel), 'shutdown' (stdin EOF / SIGTERM:
    stop the job too) or 'detach' (stdin EOF / SIGTERM with NARRATE_MCP_DETACH on: leave the job running, signal nothing)."""

    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.reason = "user"

    def set(self, reason: str = "user") -> None:
        if not self.event.is_set():
            self.reason = reason
            self.event.set()


async def _feed(stdin: asyncio.StreamWriter, data: bytes) -> None:
    try:
        stdin.write(data)
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            stdin.close()
        except Exception:
            pass


ArgvBuilder = Callable[[Path, SpeakParams], list[str]]
ExplainerArgvBuilder = Callable[[Path, ExplainerJobParams, str], list[str]]
OnChange = Callable[[dict], None]


class _EventsTailer:
    """Incrementally read complete NDJSON objects from a job's private `events.ndjson` (capped)."""

    def __init__(self, path: Path, cap: int = EVENTS_READ_CAP):
        self.path, self.cap = path, cap
        self.offset = 0
        self.buf = b""

    def read(self, *, final: bool = False) -> list[dict[str, Any]]:
        if self.offset < self.cap:
            try:
                fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                fd = -1
            if fd >= 0:
                try:
                    st = os.fstat(fd)
                    if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
                        to_read = self.cap - self.offset
                        os.lseek(fd, self.offset, os.SEEK_SET)
                        chunk = os.read(fd, to_read)
                        self.offset += len(chunk)
                        self.buf += chunk
                except OSError:
                    pass
                finally:
                    os.close(fd)
        raw_lines = self.buf.splitlines(keepends=True)
        if not raw_lines:
            return []
        if final or raw_lines[-1].endswith((b"\n", b"\r")):
            complete = raw_lines
            self.buf = b""
        else:
            complete = raw_lines[:-1]
            self.buf = raw_lines[-1]
        events: list[dict[str, Any]] = []
        for raw in complete:
            line = raw.strip()
            if not line.startswith(b"{"):
                continue
            try:
                ev = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("v") == 1 and isinstance(ev.get("ev"), str):
                events.append(ev)
        return events


def _parse_progress_event(ev: dict[str, Any]) -> dict[str, Any] | None:
    done, total = ev.get("done"), ev.get("total")
    if isinstance(done, bool) or not isinstance(done, int) or done < 0:
        return None
    if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
        return None
    eta = ev.get("eta_s")
    eta_val = float(eta) if not isinstance(eta, bool) and isinstance(eta, (int, float)) and eta >= 0 else None
    stage = ev.get("stage") if isinstance(ev.get("stage"), str) else None
    vid = ev.get("vid") if isinstance(ev.get("vid"), str) else None
    return {"stage": stage, "vid": vid, "done": min(done, total), "total": total, "eta_s": eta_val}


class JobRunner:
    """Runs one job (`speak` or explainer-video) to a terminal state. All collaborators are injected."""

    def __init__(self, store: jobs.JobStore, on_change: OnChange, *, argv_builder: ArgvBuilder | None = None,
                 explainer_argv_builder: ExplainerArgvBuilder | None = None, project_store: Any = None,
                 env: Mapping[str, str], lock_dir: Path, timeout_s: float | None = None,
                 poll_s: float = 1.0, grace_s: float = DEFAULT_GRACE_S, clock: Callable[[], float] = time.time,
                 supervisor: Path | None = None, backstop_s: float | None = None):
        self.store, self.on_change = store, on_change
        self.argv_builder, self.explainer_argv_builder = argv_builder, explainer_argv_builder
        self.project_store = project_store
        self.env_base, self.lock_dir = dict(env), lock_dir
        self._timeout_override = timeout_s
        self.timeout_s = DEFAULT_TIMEOUT_S if timeout_s is None else timeout_s
        self.poll_s, self.grace_s, self.clock = poll_s, grace_s, clock
        self.supervisor = Path(supervisor) if supervisor is not None else Path(jobsup.__file__).resolve()
        # The supervisor enforces the deadline (SIGTERM, grace, SIGKILL, exit.json); the server only steps in later.
        self.backstop_s = grace_s + jobsup.KILL_WAIT_S + 3.0 if backstop_s is None else backstop_s

    def _timeout_for(self, kind: str) -> float:
        if self._timeout_override is not None:
            return self._timeout_override
        return TIMEOUTS_BY_KIND.get(kind, self.timeout_s)

    def _commit(self, rec: dict, *, require_queued: bool = False) -> dict:
        owner = rec.get("owner")

        def expect(cur: dict) -> bool:
            if cur.get("owner") != owner:
                return False
            return jobs.JobState(cur["state"]) is S.QUEUED if require_queued else True

        won, cur = self.store.compare_and_swap(rec["id"], expect, lambda _cur: rec)
        if not won:
            raise OwnershipLost(cur)
        self.on_change(rec)
        return rec

    def _fail(self, rec: dict, code: str, detail: str | None = None, exit_: dict | None = None, draft: bool = False) -> dict:
        msg = ERROR_MESSAGES.get(code, ERROR_MESSAGES["internal"])
        if draft and code == "verify_failed":
            msg += " The video was rendered in draft mode (smaller, ultrafast), which legitimately differs from the stills: render without draft, then verify again."
        err = {"code": code, "message": msg, "detail": jobs.sanitize(detail) if detail else None}
        return self._commit(jobs.transition(rec, S.FAILED, now=self.clock(), stage=None, progress=None, error=err, exit=exit_))

    async def run(self, rec: dict, params: SpeakParams | ExplainerJobParams, cancel: CancelToken) -> dict:
        """rec must be queued. Returns the final (terminal) record, already saved."""
        try:
            res = await self._run(rec, params, cancel)
        except OwnershipLost as e:
            return e.current if e.current is not None else (self.store.load(rec["id"]) or rec)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # a bug must end the job, not the server
            cur = self.store.load(rec["id"]) or rec
            if jobs.is_terminal(cur):
                return cur
            try:
                if jobs.JobState(cur["state"]) is S.QUEUED:
                    cur = self._commit(jobs.transition(cur, S.RUNNING, now=self.clock(), stage="starting", began=self.clock()),
                                       require_queued=True)
                res = self._fail(cur, "internal", f"{type(e).__name__}: {e}")
            except OwnershipLost as oe:
                return oe.current if oe.current is not None else (self.store.load(rec["id"]) or cur)
        if jobs.is_terminal(res):
            await asyncio.to_thread(self.store.clean_tmp, res["id"])
        return res

    async def _run(self, rec: dict, params: SpeakParams | ExplainerJobParams, cancel: CancelToken) -> dict:
        jid, kind = rec["id"], rec["kind"]
        jd = Path(os.path.abspath(self.store.job_dir(jid)))
        is_speak = isinstance(params, SpeakParams)
        now = self.clock()
        rec = self._commit(jobs.transition(rec, S.RUNNING, now=now, stage="starting", began=now), require_queued=True)
        try:
            preflight_lock_dir(self.lock_dir)
        except OSError as e:
            return self._fail(rec, "lock_unusable", str(e))

        env = dict(self.env_base)
        env["TMPDIR"] = str(jd / "tmp")
        workdir: Path | None = None
        tailer: _EventsTailer | None = None

        if is_speak:
            if self.store.read_input(jid) is None:  # the text itself reaches the CLI as input.txt on its stdin, never through us
                return self._fail(rec, "internal", "missing speak input")
            if self.argv_builder is None:
                return self._fail(rec, "tool_missing", ERROR_MESSAGES["tool_missing"])
            argv = self.argv_builder(jd, params)
        else:
            if self.project_store is None or self.explainer_argv_builder is None:
                return self._fail(rec, "tool_missing", ERROR_MESSAGES["tool_missing"])
            try:
                workdir = await asyncio.to_thread(self.project_store.path, params.project)
                await asyncio.to_thread(self.project_store.scan, params.project)
            except Exception as e:
                return self._fail(rec, policy.map_cli_code(getattr(e, "code", None)), str(e))
            with_node(env)
            events_path = jd / "events.ndjson"
            ev_fd = os.open(events_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(ev_fd)
            tailer = _EventsTailer(events_path)
            argv = self.explainer_argv_builder(workdir, params, str(events_path))

        try:
            rec, sup = await self.spawn(rec, jd, argv, env, stdin_input=is_speak, deadline=time.time() + self._timeout_for(kind))
        except SpawnFailed as e:
            return self._fail(rec, e.code, e.detail)
        ev_state: dict[str, Any] = {
            "seen_ours": False,
            "artifacts": [],
            "error_code": None,
            "error_msg": None,
            "done_seen": False,
            "done_ok": False,
            "draft_video": False,
        }
        outcome = await self.observe(rec, jd, sup, tailer, ev_state, cancel, deadline=sup.deadline)
        if outcome.detached:
            return outcome.rec
        return await self.finalize(outcome, jd, workdir, tailer, ev_state, cancel)

    async def resume(self, rec: dict, cancel: CancelToken) -> dict:
        """The other half of detach: observe and finalize a running job that another server started, from its record, the
        job directory and the events file replayed from offset 0 (the same observe/finalize the owner uses). The
        supervisor's own absolute deadline (`child.deadline`; older records: began + timeout) still enforces the limit and
        the server backstop counts from it, not from now. Returns the final record, or the unchanged one when detached."""
        try:
            res = await self._resume(rec, cancel)
        except OwnershipLost as e:
            return e.current if e.current is not None else (self.store.load(rec["id"]) or rec)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            cur = self.store.load(rec["id"]) or rec
            if jobs.is_terminal(cur):
                return cur
            try:
                res = self._fail(cur, "internal", f"{type(e).__name__}: {e}")
            except OwnershipLost as oe:
                return oe.current if oe.current is not None else (self.store.load(rec["id"]) or cur)
        if jobs.is_terminal(res):
            await asyncio.to_thread(self.store.clean_tmp, res["id"])
        return res

    async def _resume(self, rec: dict, cancel: CancelToken) -> dict:
        jid, kind = rec["id"], rec["kind"]
        jd = Path(os.path.abspath(self.store.job_dir(jid)))
        sup_info = jobs.supervisor_of(rec)
        if sup_info is None:
            return self._fail(rec, "internal", "the job has no supervisor to take over")
        sup_pid, sup_started, sup_pgid = sup_info
        child = rec.get("child") or {}
        deadline = child.get("deadline")
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not 0 < deadline < time.time() + jobsup.MAX_DEADLINE_AHEAD_S:
            deadline = (rec.get("began") or rec["created"]) + self._timeout_for(kind)
        sup = Sup(sup_pid, sup_pgid, sup_started, float(deadline))
        workdir: Path | None = None
        tailer: _EventsTailer | None = None
        if kind != "speak":
            if self.project_store is None:
                return self._fail(rec, "tool_missing", ERROR_MESSAGES["tool_missing"])
            try:
                workdir = await asyncio.to_thread(self.project_store.path, (rec.get("params") or {}).get("project"))
            except Exception as e:
                return self._fail(rec, policy.map_cli_code(getattr(e, "code", None)), str(e))
            tailer = _EventsTailer(jd / "events.ndjson")   # offset 0: replaying the capped file reproduces the progress exactly
        ev_state = {
            "seen_ours": (rec.get("stage") == "synthesizing") if kind == "speak" else False,
            "artifacts": [], "error_code": None, "error_msg": None, "done_seen": False, "done_ok": False, "draft_video": False,
        }
        outcome = await self.observe(rec, jd, sup, tailer, ev_state, cancel, deadline=sup.deadline)
        if outcome.detached:
            return outcome.rec
        return await self.finalize(outcome, jd, workdir, tailer, ev_state, cancel)

    # ---- spawn / observe / finalize: the three parts an owner runs back to back (and an adopter will run in pieces) ----

    async def spawn(self, rec: dict, jd: Path, argv: list[str], env: dict[str, str], *, stdin_input: bool, deadline: float) -> tuple[dict, Sup]:
        """Start the supervisor (which starts `argv`, built only by policy.py) detached, learn its identity from the
        `sup.json` it writes, and record `child={pid,pgid,started,sup:true}` pointing at the SUPERVISOR, which leads
        the job's process group. Raises SpawnFailed."""
        log_fd = os.open(jd / "stderr.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        cmd = [sys.executable, "-I", str(self.supervisor), str(jd), repr(float(deadline)), "--grace", repr(float(self.grace_s))]
        if stdin_input:
            cmd.append("--stdin-input")
        cmd += ["--", *argv]
        try:
            launcher = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log_fd, start_new_session=True,
                                        cwd=jd, env=env)
        except OSError as e:
            raise SpawnFailed("internal", f"could not start the job supervisor: {e}") from None
        finally:
            os.close(log_fd)
        info: dict | None = None
        end = time.monotonic() + SUP_START_WAIT_S
        while info is None and time.monotonic() < end:
            info = jobsup.read_sup(jd)
            if info is None:
                if launcher.poll() not in (None, 0):  # the supervisor rejected its arguments before forking
                    break
                await asyncio.sleep(0.02)
        def stand_down() -> None:
            # Never signal by pid or group here (a supervisor still starting has no identity we can prove): ask it to
            # stop through the marker, which it checks before it starts the CLI and while it runs.
            with contextlib.suppress(OSError):
                os.close(os.open(jd / jobsup.CANCEL_FILE, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))

        if info is None:
            stand_down()   # before anything else can delay us: a slow supervisor must find it before it runs the CLI
        try:
            rc = await asyncio.to_thread(launcher.wait, 5)  # the launcher exits right after its fork: reap it
        except subprocess.TimeoutExpired:
            rc = None
        started = None
        if info is not None:
            for _ in range(3):  # our own look at the pid: the only start time we ever act on
                started = await asyncio.to_thread(ps_started, info["pid"])
                if started:
                    break
                await asyncio.sleep(0.05)
        if info is not None and not started and jobsup.read_exit(jd) is not None:
            started = None   # it already finished and is gone: no identity needed, and none is recorded (nothing to signal later)
        elif info is None or not started:
            stand_down()
            why = "did not start" if info is None else "has no start time we can verify"
            raise SpawnFailed("internal", f"the job supervisor {why} (launcher status {rc}). {_log_tail(jd)}")
        try:
            rec = self._commit({**rec, "child": {"pid": info["pid"], "pgid": info["pgid"], "started": started, "sup": True, "deadline": float(deadline)}, "updated": self.clock()})
        except OwnershipLost:
            stand_down()
            raise
        return rec, Sup(info["pid"], info["pgid"], started, deadline)

    async def observe(self, rec: dict, jd: Path, sup: Sup, tailer: _EventsTailer | None, ev_state: dict[str, Any],
                      cancel: CancelToken | None, *, deadline: float) -> Outcome:
        """Follow a running job until it ends: events and lock inference to progress, `exit.json` for the end. Stops it
        (via the supervisor) on cancel, or on the server-side backstop `backstop_s` after the supervisor's own deadline."""
        lock_file = self.lock_dir / "heavy.lock"
        wait = asyncio.create_task(_await_exit(jd, sup))
        stop = asyncio.create_task(cancel.event.wait()) if cancel is not None else None
        pending = {wait} | ({stop} if stop else set())
        cancelled = backstop = natural = detached = lost = False
        lost_rec: dict | None = None
        try:
            while True:
                done, _ = await asyncio.wait(pending, timeout=self.poll_s, return_when=asyncio.FIRST_COMPLETED)
                if wait in done:
                    natural = True
                    break
                if stop is not None and stop in done:
                    detached = cancel.reason == "detach"
                    cancelled = not detached
                    break
                if time.time() >= deadline + self.backstop_s:
                    backstop = True
                    break
                try:
                    if tailer is None:
                        rec, ev_state["seen_ours"] = self._observe(rec, lock_file, sup.pgid, ev_state["seen_ours"])
                    else:
                        rec = self._observe_explainer(rec, lock_file, sup.pgid, tailer, ev_state)
                except OwnershipLost as e:
                    lost = True
                    lost_rec = e.current
                    break
        finally:
            if stop is not None:
                stop.cancel()
            if not wait.done():  # cancelled, detached, lost, backstop, or the server task itself was cancelled
                wait.cancel()
                leave = lost or detached or (cancel is not None and cancel.event.is_set() and cancel.reason == "detach")
                if not leave:   # a detached or lost-ownership job is left running: nothing is signalled and nothing is written
                    try:
                        await kill_supervised(sup, self.grace_s, jd)
                    except ValueError:
                        pass
        if lost:
            return Outcome(lost_rec or rec, None, False, False, detached=True)
        if detached:
            return Outcome(rec, None, False, False, detached=True)
        exit_info = wait.result() if natural else await asyncio.to_thread(jobsup.read_exit, jd)
        # Leftovers must vanish with the job. Normally the supervisor removes them after writing exit.json: give it time
        # ONLY if that very supervisor is still alive (otherwise a reused pid or stray child must not trigger a 15 s wait).
        if not _group_gone(sup.pgid):
            sup_live = await asyncio.to_thread(identity_matches, sup.pid, sup.started, sup.pgid)
            if natural and exit_info is not None and sup_live:
                await _wait_group_gone(sup.pgid, self.grace_s + 3.0)
            if not _group_gone(sup.pgid) and (not natural or sup_live):
                with contextlib.suppress(ValueError):
                    await kill_supervised(sup, self.grace_s, jd)   # no-op unless the supervisor is provably ours
        if exit_info is None:  # the supervisor may have written it just before the group vanished
            exit_info = await asyncio.to_thread(jobsup.read_exit, jd)
        if exit_info is None and not _group_gone(sup.pgid):  # supervisor gone without a word: sweep its group only if the snapshot proves it ours
            await reap_dead_supervisor_group(rec, jd)
        return Outcome(rec, exit_info, cancelled, backstop)

    async def finalize(self, outcome: Outcome, jd: Path, workdir: Path | None,
                       tailer: _EventsTailer | None, ev_state: dict[str, Any], cancel: CancelToken | None) -> dict:
        """The job is over: map exit info, the events and the artifacts on disk to a terminal state."""
        rec, kind, is_speak = outcome.rec, outcome.rec["kind"], outcome.rec["kind"] == "speak"
        exit_info, cancelled = outcome.exit, outcome.cancelled
        if tailer is not None:
            self._consume_events(tailer.read(final=True), ev_state, rec)
        detail = await asyncio.to_thread(_log_tail, jd)
        now = self.clock()
        sig_out = exit_info["signal"] if exit_info else None
        if not cancelled and (outcome.backstop or (exit_info is not None and exit_info["timed_out"])):
            return self._fail(rec, "timeout", detail, {"code": None, "signal": sig_out})
        if cancelled or (exit_info is not None and exit_info["cancelled"]):  # ours, or a marker / SIGTERM from elsewhere
            sig = signal.SIGTERM if sig_out == signal.SIGTERM else signal.SIGKILL
            shutdown = cancelled and cancel is not None and cancel.reason == "shutdown"
            err = {"code": "interrupted", "message": ERROR_MESSAGES["interrupted"], "detail": None} if shutdown else None
            return self._commit(jobs.transition(rec, S.CANCELLED, now=now, stage=None, progress=None, error=err, exit={"code": None, "signal": int(sig)}))
        if exit_info is None:
            return self._fail(rec, "internal", f"The job supervisor ended without reporting an exit status. {detail}")
        if exit_info.get("spawn_error"):
            missing = exit_info["spawn_error"] in ("FileNotFoundError", "PermissionError", "NotADirectoryError")
            return self._fail(rec, "tool_missing" if missing else "internal", f"{exit_info['spawn_error']}: {exit_info.get('spawn_detail', '')}")
        code = exit_info["code"] if sig_out is None else -sig_out   # the Popen.returncode convention the mapping below was written for
        if code == 0:
            rec = self._commit(jobs.with_stage(rec, "verifying", now=now))
            if is_speak:
                wav = await asyncio.to_thread(verify_wav, jd, jd / "out.wav")
                if wav is None:
                    return self._fail(rec, "tts_failed", "The CLI exited 0 but did not leave a valid WAV file.", {"code": 0, "signal": None})
                art = [{"kind": "wav", "path": str(wav), "bytes": wav.stat().st_size}]
                return self._commit(jobs.transition(rec, S.SUCCEEDED, now=self.clock(), stage=None, progress=None, artifacts=art, exit={"code": 0, "signal": None}))
            if not (ev_state["done_seen"] and ev_state["done_ok"]):
                err_code = policy.map_job_cli_code(ev_state["error_code"]) if ev_state["error_code"] else "render_failed"
                return self._fail(rec, err_code, ev_state["error_msg"] or "The CLI exited 0 without completing its event stream.", {"code": 0, "signal": None})
            verified: list[dict[str, Any]] = []
            seen_paths: set[str] = set()
            assert workdir is not None
            for akind, apath in ev_state["artifacts"]:
                real = await asyncio.to_thread(verify_project_artifact, workdir, akind, apath)
                if real is None or str(real) in seen_paths:
                    continue
                seen_paths.add(str(real))
                verified.append({"kind": akind, "path": str(real), "bytes": real.stat().st_size})
            req_kinds = REQUIRED_DELIVERABLES.get(kind, frozenset())
            if req_kinds and not any(a["kind"] in req_kinds for a in verified):
                return self._fail(rec, "render_failed", "The CLI exited 0 but produced no valid deliverable.", {"code": 0, "signal": None})
            return self._commit(jobs.transition(rec, S.SUCCEEDED, now=self.clock(), stage=None, progress=None, artifacts=verified, exit={"code": 0, "signal": None}))
        if is_speak:
            if code is not None and code < 0:
                return self._fail(rec, "tts_failed", f"terminated by signal {-code}. {detail}", {"code": None, "signal": -code})
            return self._fail(rec, "usage" if code == 2 else "tts_failed", detail, {"code": code, "signal": None})
        err_msg = ev_state["error_msg"]
        combined_detail = f"{err_msg} | {detail}" if err_msg and detail and err_msg not in detail else (err_msg or detail)
        if ev_state["error_code"]:
            mapped = policy.map_job_cli_code(ev_state["error_code"])
        elif code == 2:
            mapped = "usage"
        else:
            mapped = "render_failed"
        exit_info = {"code": None, "signal": -code} if code is not None and code < 0 else {"code": code, "signal": None}
        if code is not None and code < 0 and not ev_state["error_code"]:
            combined_detail = f"terminated by signal {-code}. {combined_detail}"
        return self._fail(rec, mapped, combined_detail, exit_info, draft=bool(ev_state["draft_video"]))


    @staticmethod
    def _consume_events(events: list[dict[str, Any]], ev_state: dict[str, Any], rec: dict) -> tuple[str | None, dict[str, Any] | None]:
        stage = rec.get("stage")
        progress = rec.get("progress")
        for ev in events:
            kind = ev.get("ev")
            if kind == "stage" and isinstance(ev.get("name"), str) and ev["name"]:
                ev_state["seen_ours"] = True
                if ev["name"] != stage:
                    stage = ev["name"]
                    progress = None
            elif kind == "progress":
                parsed = _parse_progress_event(ev)
                if parsed is not None:
                    ev_state["seen_ours"] = True
                    progress = parsed
                    if parsed.get("stage"):
                        stage = parsed["stage"]
            elif kind == "artifact":
                akind, apath = ev.get("kind"), ev.get("path")
                if akind in VALID_ARTIFACT_KINDS and isinstance(apath, str) and len(ev_state["artifacts"]) < MAX_ARTIFACTS:
                    ev_state["artifacts"].append((akind, apath))
            elif kind == "error" and isinstance(ev.get("code"), str):
                ev_state["error_code"] = ev["code"]
                if isinstance(ev.get("msg"), str):
                    ev_state["error_msg"] = ev["msg"]
            elif kind == "warning" and ev.get("code") == "verify_draft_video":
                ev_state["draft_video"] = True
            elif kind == "done":
                ev_state["done_seen"] = True
                ev_state["done_ok"] = bool(ev.get("ok"))
        return stage, progress

    def _observe_explainer(self, rec: dict, lock_file: Path, pgid: int, tailer: _EventsTailer, ev_state: dict[str, Any]) -> dict:
        stage, progress = self._consume_events(tailer.read(final=False), ev_state, rec)
        rel = holder_relation(lock_file, pgid)
        st, now = S(rec["state"]), self.clock()
        if rel == "ours":
            ev_state["seen_ours"] = True
            next_state = S.RUNNING
        elif rel == "other" and not ev_state["seen_ours"]:
            next_state = S.WAITING_LOCK
        elif st is S.WAITING_LOCK and rel == "none":
            next_state = S.RUNNING
        else:
            next_state = S.RUNNING if st is S.WAITING_LOCK and ev_state["seen_ours"] else st
        if next_state is st and stage == rec.get("stage") and progress == rec.get("progress"):
            return rec
        if next_state is not st:
            return self._commit(jobs.transition(rec, next_state, now=now, stage=stage, progress=progress))
        return self._commit({**rec, "stage": stage, "progress": progress, "updated": now})

    def _observe(self, rec: dict, lock_file: Path, pgid: int, seen_ours: bool) -> tuple[dict, bool]:
        """Infer waiting_lock / synthesizing from the lock holder record (no events in speak). Saves only on change."""
        rel = holder_relation(lock_file, pgid)
        st, stage, now = S(rec["state"]), rec.get("stage"), self.clock()
        if rel == "ours":
            seen_ours = True
            if st is S.WAITING_LOCK:
                rec = jobs.transition(rec, S.RUNNING, now=now, stage="synthesizing")
            elif stage != "synthesizing":
                rec = jobs.with_stage(rec, "synthesizing", now=now)
            else:
                return rec, seen_ours
        elif rel == "other" and not seen_ours:
            if st is S.RUNNING:
                rec = jobs.transition(rec, S.WAITING_LOCK, now=now, stage="starting")
            else:
                return rec, seen_ours
        elif st is S.WAITING_LOCK:  # the other holder is gone; we have not got the lock yet
            rec = jobs.transition(rec, S.RUNNING, now=now, stage="starting")
        else:
            return rec, seen_ours
        return self._commit(rec), seen_ours
