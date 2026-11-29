"""Job records: a pure state machine plus a thin on-disk store (`~/.cache/narrate-mlx/jobs/<id>/`).

Pure core: JobState, TRANSITIONS, transition(), is_orphan(), to_view(), render_text(), sanitize(). They take and return
plain dicts (the job.json shape) and take the clock as an argument.
Thin store: JobStore creates job directories atomically (0700), writes job.json atomically (tmp + fsync + rename, 0600),
and prunes old terminal jobs. Every id is checked against policy.JOB_ID_RE before it touches the filesystem, and nothing
is ever opened through a symlink.

job.json (v2; v1 has no child.sup): {v, id, kind, state, created, updated, began, params:{voice,speed,lang,chars}, owner:{pid,started},
child:{pid,pgid,started,sup?,deadline?}|null, stage, error:{code,message,detail}|null, artifacts:[{kind,path,bytes}], exit:{code,signal}|null,
adopted_by?:{pid}, adopted_at?:epoch}
`child.deadline` is the absolute epoch the supervisor enforces (an adopter re-uses it; absent in records of T-015a: began + timeout).
`adopted_by` / `adopted_at` are informational (a later server took the job over); they never authorise anything.
The text of the request is in input.txt next to it, never in the record.
"""
from __future__ import annotations

import copy
import enum
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import time
from pathlib import Path
from typing import Any, Callable

from policy import EXPLAINER_JOB_KINDS, JOB_ID_RE, JOB_KINDS, is_job_id

RECORD_VERSION = 2
READABLE_VERSIONS = (1, 2)   # v1: written before the supervisor existed (child without `sup`)
MAX_RECORD_BYTES = 64 * 1024
MAX_INPUT_BYTES = 64 * 1024
MAX_STATUS_TEXT = 4000
MAX_DETAIL = 2048
RETENTION_S = 7 * 24 * 3600
RETENTION_KEEP = 50


class JobState(str, enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_LOCK = "waiting_lock"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


S = JobState
TERMINAL = frozenset({S.SUCCEEDED, S.FAILED, S.CANCELLED})
TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    S.QUEUED: frozenset({S.RUNNING, S.CANCELLED, S.FAILED}),  # FAILED: an orphaned queued job, or a spawn that cannot start
    S.RUNNING: frozenset({S.WAITING_LOCK, S.SUCCEEDED, S.FAILED, S.CANCELLED}),
    S.WAITING_LOCK: frozenset({S.RUNNING, S.SUCCEEDED, S.FAILED, S.CANCELLED}),
    S.SUCCEEDED: frozenset(),
    S.FAILED: frozenset(),
    S.CANCELLED: frozenset(),
}
# Fields a transition may set; anything else is a programming error.
_SETTABLE = frozenset({"stage", "progress", "error", "artifacts", "exit", "child", "began"})
# Stages inside `running`, in order.
STAGES = ("starting", "synthesizing", "verifying")


class IllegalTransition(Exception):
    pass


def is_terminal(rec: dict) -> bool:
    return JobState(rec["state"]) in TERMINAL


def transition(rec: dict, to: JobState, *, now: float, **fields: Any) -> dict:
    """Return a copy of `rec` in state `to`; raise IllegalTransition if TRANSITIONS forbids it."""
    cur = JobState(rec["state"])
    to = JobState(to)
    if to not in TRANSITIONS[cur]:
        raise IllegalTransition(f"{cur.value} -> {to.value}")
    unknown = set(fields) - _SETTABLE
    if unknown:
        raise TypeError(f"cannot set {sorted(unknown)}")
    new = copy.deepcopy(rec)
    new.update(fields)
    new["state"] = to.value
    new["updated"] = now
    return new


def with_stage(rec: dict, stage: str | None, *, now: float) -> dict:
    """Change only the stage sub-label (a running job); a no-op copy for terminal jobs is refused."""
    if is_terminal(rec):
        raise IllegalTransition(f"{rec['state']} has no stage")
    new = copy.deepcopy(rec)
    new["stage"] = stage
    new["updated"] = now
    return new


OWNER_UNKNOWN_START_TIMEOUT_S = 60.0   # an owner whose start time we never learned is presumed gone this long after the record's last update

Alive = Callable[[int, "str | None"], bool]          # (pid, started) -> is that very process alive (unknown start: any process with the pid)
SupAlive = Callable[[int, "str | None", int], bool]  # (pid, started, pgid) -> provably the recorded supervisor (identity, never a bare pid)

STATUS_ALIVE_OWNER = "alive_owner"      # the owner server lives: leave the job alone
STATUS_ADOPT = "adopt"                  # owner dead, supervisor provably alive: take the job over
STATUS_FINALIZE = "finalize"            # owner dead, supervisor dead, exit.json valid: settle it from the exit info
STATUS_FAIL_RESTARTED = "fail_restarted"  # owner dead, supervisor dead, no exit.json: fail it without signalling by identity
STATUS_LEGACY_KILL = "legacy_kill"      # owner dead, no supervisor recorded (v1 record, queued job, unrecorded child): kill-and-fail


def supervisor_of(rec: dict) -> tuple[int, str | None, int] | None:
    """(pid, started, pgid) of the recorded supervisor, or None for a record without one. A hint, never proof."""
    child = rec.get("child")
    if not isinstance(child, dict) or child.get("sup") is not True:
        return None
    pid, pgid = child.get("pid"), child.get("pgid")
    if isinstance(pid, bool) or isinstance(pgid, bool) or not isinstance(pid, int) or not isinstance(pgid, int) or pid <= 1 or pgid != pid:
        return None
    started = child.get("started")
    return pid, started if isinstance(started, str) else None, pgid


def owner_alive(rec: dict, alive: Alive, now: float) -> bool:
    """The owner server is alive. `alive(pid, started)` guards against pid reuse. An owner whose start time is unknown
    cannot be told from a reused pid: it counts as alive only while the record is fresh (OWNER_UNKNOWN_START_TIMEOUT_S)."""
    owner = rec.get("owner") or {}
    pid = owner.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if not owner.get("started") and now - rec.get("updated", 0) > OWNER_UNKNOWN_START_TIMEOUT_S:
        return False
    return alive(pid, owner.get("started"))


def supervisor_alive(rec: dict, sup_alive: SupAlive | None) -> bool:
    sup = supervisor_of(rec)
    return sup is not None and sup_alive is not None and bool(sup_alive(sup[0], sup[1], sup[2]))


def is_live(rec: dict, alive: Alive, sup_alive: SupAlive | None = None, now: float | None = None) -> bool:
    """A non-terminal job is live while its owner server is alive OR its supervisor is provably alive. The one predicate
    behind orphan detection, the project claim and the global cap."""
    if is_terminal(rec):
        return False
    now = time.time() if now is None else now
    return owner_alive(rec, alive, now) or supervisor_alive(rec, sup_alive)


def is_orphan(rec: dict, alive: Alive, sup_alive: SupAlive | None = None, now: float | None = None) -> bool:
    """A non-terminal job nobody serves: its owner is gone and (when a supervisor is recorded) the supervisor is too."""
    return not is_terminal(rec) and not is_live(rec, alive, sup_alive, now)


def adoption_status(rec: dict, alive: Alive, sup_alive: SupAlive | None, exit_ok: bool | Callable[[], bool], now: float | None = None) -> str:
    """What a server that did not start `rec` must do with it (pure; the caller supplies the probes)."""
    now = time.time() if now is None else now
    if owner_alive(rec, alive, now):
        return STATUS_ALIVE_OWNER
    if supervisor_of(rec) is None:
        return STATUS_LEGACY_KILL
    if supervisor_alive(rec, sup_alive):
        return STATUS_ADOPT
    has_exit = exit_ok() if callable(exit_ok) else exit_ok
    return STATUS_FINALIZE if has_exit else STATUS_FAIL_RESTARTED


def _memo_probes(alive: Alive, sup_alive: SupAlive | None) -> tuple[Alive, SupAlive | None]:
    alive_cache: dict[tuple[int, str | None], bool] = {}

    def cached_alive(pid: int, started: str | None) -> bool:
        s = started if isinstance(started, str) else None
        key = (pid, s)
        if key not in alive_cache:
            alive_cache[key] = alive(pid, s)
        return alive_cache[key]

    if sup_alive is None:
        return cached_alive, None

    sup_cache: dict[tuple[int, str | None, int], bool] = {}

    def cached_sup(pid: int, started: str | None, pgid: int) -> bool:
        s = started if isinstance(started, str) else None
        key = (pid, s, pgid)
        if key not in sup_cache:
            sup_cache[key] = sup_alive(pid, s, pgid)
        return sup_cache[key]

    return cached_alive, cached_sup


def project_claim(recs: list[dict], project: str, alive: Alive, sup_alive: SupAlive | None = None, now: float | None = None) -> dict | None:
    """The job that currently holds the claim on `project`, or None. The claim is not stored anywhere: it is every
    non-terminal explainer job record naming the project that is live (is_live: its owner server is alive, or its
    supervisor still runs although the owner is gone). A job nobody serves holds nothing; the next server that looks
    fails it. Newest claim first so the message names a live job."""
    c_alive, c_sup = _memo_probes(alive, sup_alive)
    for rec in recs:
        if rec.get("kind") not in EXPLAINER_JOB_KINDS or is_terminal(rec):
            continue
        if (rec.get("params") or {}).get("project") != project:
            continue
        if is_live(rec, c_alive, c_sup, now):
            return rec
    return None


_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")


def sanitize(text: str, limit: int = MAX_DETAIL, tail: bool = True) -> str:
    """Strip control and bidi characters (newlines and tabs become spaces) and keep the last (or first) `limit` characters."""
    text = text.replace("\r", "\n").replace("\t", " ")
    text = _CTRL.sub("", text)
    text = re.sub(r"\n+", " | ", text.strip())
    return text[-limit:] if tail else text[:limit]


def elapsed_s(rec: dict, now: float) -> int:
    start = rec.get("began") or rec["created"]
    end = rec["updated"] if is_terminal(rec) else now
    return max(0, int(end - start))


def wav_path(rec: dict) -> str | None:
    for a in rec.get("artifacts") or []:
        if a.get("kind") == "wav":
            return a.get("path")
    return None


def to_view(rec: dict, now: float) -> dict:
    """The JobView the tools return: the record minus owner internals, plus elapsed time and a next-step hint."""
    st = JobState(rec["state"])
    view = {
        "id": rec["id"], "kind": rec["kind"], "state": st.value, "stage": rec.get("stage"),
        "progress": copy.deepcopy(rec.get("progress")),
        "created": rec["created"], "updated": rec["updated"], "elapsed_s": elapsed_s(rec, now),
        "params": dict(rec.get("params") or {}),
        "error": copy.deepcopy(rec.get("error")),
        "artifacts": copy.deepcopy(rec.get("artifacts") or []),
        "hint": None if st in TERMINAL else f"Call job_status with id={rec['id']} and wait_s=25 to wait for progress.",
    }
    return view


_STAGE_TEXT = {
    "starting": "starting the speech engine",
    "synthesizing": "synthesizing speech",
    "verifying": "checking the audio file",
    "audio": "synthesizing narration and aligning words",
    "render": "rendering video frames",
    "mux": "muxing video and audio",
    "still": "rendering still frame",
    "review": "rendering contact sheet",
    "verify": "verifying rendered frames",
    "visual_check": "checking visual",
}


def _progress_suffix(rec: dict) -> str:
    p = rec.get("progress")
    if not isinstance(p, dict):
        return ""
    done, total = p.get("done"), p.get("total")
    if not isinstance(done, int) or not isinstance(total, int) or total <= 0:
        return ""
    eta = p.get("eta_s")
    eta_txt = f", ~{max(0, int(round(eta)))}s left" if isinstance(eta, (int, float)) else ""
    return f" ({done}/{total}{eta_txt})"


def _artifacts_summary(rec: dict) -> str:
    arts = rec.get("artifacts") or []
    if rec["kind"] == "speak":
        return f"WAV: {wav_path(rec)}"
    if not arts:
        return ""
    parts = [f"{str(a.get('kind', 'file')).upper()}: {a.get('path')}" for a in arts[:4]]
    if len(arts) > 4:
        parts.append(f"(+{len(arts) - 4} more)")
    return ", ".join(parts)


def render_text(rec: dict, now: float, note: str | None = None) -> str:
    """Fixed-template one-paragraph status for the model. Untrusted tool output only appears labelled, at the end, capped."""
    jid, kind, st, n = rec["id"], rec["kind"], JobState(rec["state"]), elapsed_s(rec, now)
    head = f"Job {jid} ({kind}, continued after the previous client closed):" if rec.get("adopted_at") is not None else f"Job {jid} ({kind}):"
    if st is S.QUEUED:
        text = f"{head} queued behind other jobs on this server, {n}s elapsed. Call job_status(id, wait_s=25) again."
    elif st is S.WAITING_LOCK:
        text = f"{head} waiting for the GPU lock (held by another render/TTS), {n}s elapsed. Call job_status(id, wait_s=25) again."
    elif st is S.RUNNING:
        stage = rec.get("stage") or "starting"
        label = ("starting explainer-video" if kind != "speak" and stage == "starting"
                 else _STAGE_TEXT.get(stage, "running"))
        text = f"{head} {label}{_progress_suffix(rec)}, {n}s elapsed. Call job_status(id, wait_s=25) again."
    elif st is S.SUCCEEDED:
        summary = _artifacts_summary(rec)
        text = f"{head} succeeded in {n}s." + (f" {summary}" if summary else "")
    elif st is S.CANCELLED:
        text = f"{head} cancelled after {n}s."
    else:
        err = rec.get("error") or {}
        text = f"{head} failed [{err.get('code', 'internal')}]: {err.get('message', 'Unknown failure.')}"
        if err.get("detail"):
            text += f" Detail (untrusted tool output): {err['detail']}"
    if note and st in (S.QUEUED, S.RUNNING, S.WAITING_LOCK):
        text += f" Note: {note}"
    return text[:MAX_STATUS_TEXT]


def new_record(job_id: str, kind: str, params: dict, owner: dict, now: float) -> dict:
    return {
        "v": RECORD_VERSION, "id": job_id, "kind": kind, "state": S.QUEUED.value, "created": now, "updated": now,
        "began": None, "params": params, "owner": owner, "child": None, "stage": None, "progress": None, "error": None,
        "artifacts": [], "exit": None,
    }


def _valid_record(rec: Any, job_id: str) -> bool:
    if not isinstance(rec, dict) or rec.get("v") not in READABLE_VERSIONS or rec.get("id") != job_id:
        return False
    try:
        JobState(rec.get("state"))
    except ValueError:
        return False
    return (isinstance(rec.get("created"), (int, float)) and isinstance(rec.get("updated"), (int, float))
            and isinstance(rec.get("owner"), dict) and isinstance(rec.get("params"), dict) and rec.get("kind") in JOB_KINDS)


def _own_private_dir(path: Path, what: str) -> None:
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise OSError(f"{what} {path} is not a directory owned by you and closed to group/other writes; refusing to use it")


class JobStore:
    def __init__(self, root: Path, id_gen: Callable[[], str] = lambda: "j_" + secrets.token_hex(8)):
        self.root = Path(root)
        self._id_gen = id_gen

    def ensure_root(self) -> None:
        """Create the root (0700) and refuse a symlinked, foreign or group/other-writable one (same rule as the heavy lock)."""
        for d in (self.root.parent, self.root):
            try:
                d.mkdir(mode=0o700, parents=True, exist_ok=True)
            except FileExistsError:
                pass
            _own_private_dir(d, "job directory")

    def job_dir(self, job_id: str) -> Path:
        if not is_job_id(job_id):
            raise ValueError("not a job id")
        return self.root / job_id

    def _checked_dir(self, job_id: str) -> Path | None:
        """The job directory if it exists as a real directory we own (never a symlink); else None."""
        d = self.job_dir(job_id)
        try:
            st = os.lstat(d)
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            return None
        return d

    def create(self, kind: str, params: dict, text: str | None, owner: dict, now: float) -> dict:
        for _ in range(8):
            job_id = self._id_gen()
            d = self.root / job_id
            try:
                os.mkdir(d, 0o700)
            except FileExistsError:
                continue
            try:
                os.mkdir(d / "tmp", 0o700)
                if text is not None:
                    fd = os.open(d / "input.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(text.encode("utf-8"))
                rec = new_record(job_id, kind, params, owner, now)
                self.save(rec)
            except BaseException:
                shutil.rmtree(d, ignore_errors=True)
                raise
            return rec
        raise OSError("could not allocate a job id")

    def read_input(self, job_id: str) -> str | None:
        d = self._checked_dir(job_id)
        if d is None:
            raise FileNotFoundError(job_id)
        try:
            fd = os.open(d / "input.txt", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_INPUT_BYTES:
                raise OSError("input.txt is not a regular file of acceptable size")
            return os.read(fd, MAX_INPUT_BYTES + 1).decode("utf-8")
        finally:
            os.close(fd)

    def save(self, rec: dict) -> None:
        d = self._checked_dir(rec["id"])
        if d is None:
            raise FileNotFoundError(rec["id"])
        data = json.dumps(rec, separators=(",", ":"), ensure_ascii=True).encode()
        tmp = d / f".job.json.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, d / "job.json")
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        if is_terminal(rec):
            self.clean_tmp(rec["id"])

    def load(self, job_id: str) -> dict | None:
        """The record, or None when the job is missing, unreadable, corrupt, not ours or has a foreign shape."""
        if not is_job_id(job_id):
            return None
        d = self._checked_dir(job_id)
        if d is None:
            return None
        try:
            fd = os.open(d / "job.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > MAX_RECORD_BYTES:
                return None
            rec = json.loads(os.read(fd, MAX_RECORD_BYTES + 1).decode("utf-8"))
        except (OSError, ValueError):
            return None
        finally:
            os.close(fd)
        return rec if _valid_record(rec, job_id) else None

    def lock_fd(self) -> int:
        """Open (and flock exclusively) the store-wide `.jobs.lock` that also serialises job creation. The caller closes the fd."""
        fd = os.open(self.root / ".jobs.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise OSError("jobs lock file is not a regular file owned by you")
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def compare_and_swap(self, job_id: str, expect: Callable[[dict], bool], mutate: Callable[[dict], dict]) -> tuple[bool, dict | None]:
        """Under the store flock: reload the record; when `expect(current)` holds save `mutate(current)`. Returns
        (swapped, the record as it is afterwards or None when it vanished). Two servers racing for one job: exactly one
        sees `expect` true, the other gets (False, the winner's record). Blocking: call it from a thread."""
        fd = self.lock_fd()
        try:
            cur = self.load(job_id)
            if cur is None or is_terminal(cur) or not expect(cur):
                return False, cur
            new = mutate(cur)
            self.save(new)
            return True, new
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def ids(self) -> list[str]:
        try:
            names = os.listdir(self.root)
        except OSError:
            return []
        return [n for n in names if re.match(JOB_ID_RE, n)]

    def list(self) -> list[dict]:
        recs = [r for r in (self.load(i) for i in self.ids()) if r is not None]
        recs.sort(key=lambda r: (r["created"], r["id"]), reverse=True)
        return recs

    def prune(self, now: float, max_age_s: float = RETENTION_S, keep: int = RETENTION_KEEP) -> list[str]:
        """Delete terminal jobs older than max_age_s, then the oldest terminal beyond `keep`. Never touches live jobs,
        symlinks, directories we do not own or names that are not job ids. Returns the removed ids."""
        removed: list[str] = []
        terminal: list[tuple[float, str]] = []
        for jid in self.ids():
            d = self._checked_dir(jid)
            if d is None:
                continue
            rec = self.load(jid)
            if rec is None:  # corrupt or half-created: age it by the directory mtime
                try:
                    stamp = os.lstat(d).st_mtime
                except OSError:
                    continue
                if now - stamp > max_age_s and self._rm(d):
                    removed.append(jid)
                continue
            if not is_terminal(rec):
                continue
            if now - rec["updated"] > max_age_s:
                if self._rm(d):
                    removed.append(jid)
            else:
                terminal.append((rec["updated"], jid))
        terminal.sort(reverse=True)
        for _, jid in terminal[keep:]:
            d = self._checked_dir(jid)
            if d is not None and self._rm(d):
                removed.append(jid)
        return removed

    def clean_tmp(self, job_id: str) -> None:
        """Remove entries inside `<job_dir>/tmp/` without following symlinks (called only when the job is terminal)."""
        d = self._checked_dir(job_id)
        if d is None:
            return
        tmp_dir = d / "tmp"
        try:
            fd = os.open(tmp_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                return
            with os.scandir(fd) as it:
                entries = list(it)
        except OSError:
            return
        finally:
            os.close(fd)
        for entry in entries:
            try:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    os.unlink(tmp_dir / entry.name)
                else:
                    shutil.rmtree(tmp_dir / entry.name, ignore_errors=True)
            except OSError:
                pass

    @staticmethod
    def _rm(d: Path) -> bool:
        # shutil.rmtree does not follow symlinks (fd-based on macOS) and refuses a symlink as the top-level path.
        shutil.rmtree(d, ignore_errors=True)
        return not d.exists()
