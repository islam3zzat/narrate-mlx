"""Opt-in structured progress events (NDJSON) for wrappers such as the MCP server. Standard library only.

Off by default: with no flag and no environment variable nothing is written, so stdout, stderr and files stay
byte-identical. Turn it on with `--events` (NDJSON on stderr) or `--events-file PATH` (NDJSON appended to PATH),
or with `NARRATE_EVENTS=1` / `NARRATE_EVENTS_FILE=PATH` in the environment. The flags work on every subcommand,
before or after it. The CLI exports the choice into the environment so child processes (the Node render worker)
write to the same sink.

The file must be fresh for every run (it is appended to, and each process writes its own `done`). A consumer must
treat EOF without `done` as failure, must never trust `artifact`/`done` lines read from stderr mode (any child can
print a lookalike line), and must treat `msg` as untrusted text (it can carry raw tool output; it is capped at 2 KB).
The wire form is pure ASCII JSON (non-ASCII and lone surrogates are \\u-escaped), so no value can break the stream.

Children: the CLI removes NARRATE_EVENTS / NARRATE_EVENTS_FILE from its own environment after reading them, so uv,
speak.py, ffmpeg, Chrome and nested explainer.py processes never write into the stream (a nested one would append a
second `done`). Only the Node render worker gets them, explicitly, through `child_env()`; it deletes them from its
own environment before it spawns ffmpeg or Chrome.

Why two sinks: stderr is also where Remotion, ffmpeg, uv and our own warnings write, some of them without a
trailing newline, so a consumer of `--events` must skip any line that is not a JSON object. A wrapper that wants a
clean stream passes `--events-file <path in its own private temp dir>` and reads that file. Every event is one
`write()` of one line to an O_APPEND descriptor, so lines from Python and Node never interleave inside a line.
Human text keeps printing exactly as before in both modes.

One JSON object per line, compact, always `"v": 1` and `"ev"`:

    {"v":1,"ev":"stage","name":"audio","vid":"demo"}            a phase begins. vid is null when it is not per video
    {"v":1,"ev":"progress","stage":"audio","vid":"demo","done":2,"total":5,"eta_s":3.1}   eta_s is null until known
    {"v":1,"ev":"artifact","kind":"wav","path":"/abs/path"}      a file this command has just written (absolute path)
    {"v":1,"ev":"warning","code":"path_symlinked","msg":"..."}   something odd that did not fail the run
        (`verify_draft_video`: the video is not the size of its stills, so it looks like a --draft render)
    {"v":1,"ev":"error","code":"script_invalid","msg":"..."}     a failure; `code` is from ERROR_CODES
    {"v":1,"ev":"done","ok":true}                                 the last line, exactly once

stage names: audio, render (emitted by the Node worker, which also emits the render progress), mux, still, review,
verify, visual_check (vid is null for it). artifact kinds: wav, json, md, mp4, png, contact-sheet.
Order: stage/progress/artifact in the order work happens, then (on failure) error, then done. After `done` nothing
else is written. A run that is killed by SIGKILL cannot write `done`; a wrapper must treat EOF without `done` as failed.
Out of scope: speak.py (its uv environment cannot import this module) and the still-worker's per-frame progress
(review's stills run as one batch, so review reports only stage and artifact).
"""
from __future__ import annotations

import fcntl
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Callable

SCHEMA_VERSION = 1
ENV_EVENTS = "NARRATE_EVENTS"
ENV_FILE = "NARRATE_EVENTS_FILE"

# Machine-readable failure codes carried by `error` events and `env.die(msg, code=...)`. Messages and exit status
# never depend on the code.
ERROR_CODES = {
    "error": "Unclassified failure (the default).",
    "usage": "Bad command line (argparse rejected the arguments, or a flag combination makes no sense).",
    "workdir_invalid": "The work directory has no scripts or is not usable.",
    "script_invalid": "A script, ledger or style failed validation or is not valid JSON.",
    "not_found": "A named video id, scene, style or file does not exist.",
    "not_ready": "A previous stage's output is missing (run `audio` before `render`, `render` before `verify`).",
    "lock_busy": "Another render or TTS holds the heavy lock and --no-wait was given.",
    "lock_unusable": "The heavy lock directory cannot be used (not yours, group/other writable, ...).",
    "tool_missing": "A required tool (node, uv, the speak skill, a browser) is not installed.",
    "tts_failed": "Speech synthesis failed, timed out or produced invalid audio.",
    "render_failed": "A Remotion or ffmpeg render step failed or timed out.",
    "verify_failed": "`verify` ran, and the rendered video differs from its stills in at least one scene.",
    "internal": "An unexpected exception (a bug).",
    "interrupted": "The run was cancelled (Ctrl-C or SIGTERM).",
}

Sink = Callable[[str], None]

MAX_TEXT = 2048

_sink: Sink | None = None
_child_env: dict[str, str] = {}
_done = False
_errored = False


def enabled() -> bool:
    return _sink is not None


def reset() -> None:
    """Forget the sink and the done/error state (tests)."""
    global _sink, _done, _errored
    _sink, _done, _errored = None, False, False
    _child_env.clear()


def child_env() -> dict[str, str]:
    """The variables that point a child at this stream. Pass them only to the Node render worker."""
    return dict(_child_env)


def set_sink(sink: Sink | None) -> None:
    """Install an injectable sink: a callable that receives one complete line including its newline."""
    global _sink, _done, _errored
    _sink, _done, _errored = sink, False, False


def _stderr_sink(line: str) -> None:
    sys.stderr.write(line)
    sys.stderr.flush()


def _file_sink(path: str) -> Sink:
    """Open once: no symlink, never blocks on a FIFO without a reader, and only a regular file owned by us."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise OSError("not a regular file owned by you")
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
    except BaseException:
        os.close(fd)
        raise

    def write(line: str) -> None:
        os.write(fd, line.encode("utf-8"))

    return write


def configure(events: bool = False, events_file: str | None = None) -> bool:
    """Choose the sink from the flags, falling back to the environment; export the choice for child processes.
    Returns whether events are on. An unusable --events-file leaves events off (the run itself is not affected)."""
    env_file, env_on = os.environ.get(ENV_FILE, "").strip(), os.environ.get(ENV_EVENTS, "").strip().lower()
    os.environ.pop(ENV_FILE, None)    # never inherited by uv, speak.py, ffmpeg, Chrome or a nested explainer.py
    os.environ.pop(ENV_EVENTS, None)
    path = events_file or env_file or None
    if path:
        path = os.path.abspath(os.path.expanduser(path))
        try:
            set_sink(_file_sink(path))
        except OSError as e:
            print(f"warning: --events-file {path}: {e}; events are off", file=sys.stderr)
            return False
        _take_env({ENV_FILE: path})
        return True
    if events or env_on in ("1", "true", "yes", "on"):
        set_sink(_stderr_sink)
        _take_env({ENV_EVENTS: "1"})
        return True
    return False


def _take_env(for_worker: dict[str, str]) -> None:
    """Remember what the render worker needs (configure() already removed the variables from os.environ)."""
    _child_env.update(for_worker)


def emit(ev: str, **fields: object) -> None:
    global _sink
    if _sink is None or _done:
        return
    clipped = {k: _clip(v) if k != "path" else v for k, v in fields.items()}
    line = json.dumps({"v": SCHEMA_VERSION, "ev": ev, **clipped}, separators=(",", ":"), ensure_ascii=True) + "\n"
    try:
        _sink(line)
    except (OSError, ValueError):     # the reader went away: events stop, the command carries on
        if _sink is _stderr_sink:
            _silence_stderr()
        _sink = None


def _clip(v: object) -> object:
    if isinstance(v, str) and len(v) > MAX_TEXT:
        return v[:MAX_TEXT] + "...[truncated]"
    return v


def _silence_stderr() -> None:
    """A dead stderr reader must not turn into exit status 120 at the final flush: point fd 2 at /dev/null."""
    try:
        fd = os.open(os.devnull, os.O_WRONLY)
        os.dup2(fd, 2)
        os.close(fd)
    except OSError:
        pass


def stage(name: str, vid: str | None = None) -> None:
    emit("stage", name=name, vid=vid)


def progress(stage_name: str, vid: str | None, done: int, total: int, eta_s: float | None = None) -> None:
    emit("progress", stage=stage_name, vid=vid, done=done, total=total, eta_s=None if eta_s is None else round(eta_s, 1))


def artifact(kind: str, path: str | Path, root: str | Path | None = None) -> None:
    """Report a file this command has just written. With `root`, paths outside it are dropped, never reported."""
    if _sink is None:
        return
    p = Path(os.path.abspath(path))
    if root is not None:
        # Lexical rule: the reported path must sit under the workdir as written (abspath removes any `..`). A symlinked
        # directory inside the workdir (a common `out -> /fast/disk`) is allowed but flagged; a symlinked file, or a
        # path outside the root, is never reported.
        try:
            p.relative_to(os.path.abspath(root))
        except ValueError:
            warning("artifact_outside_root", f"not reporting a {kind} artifact outside the work directory")
            return
        if p.is_symlink():
            warning("path_symlinked", f"not reporting a {kind} artifact that is a symlink")
            return
        try:
            p.resolve().relative_to(Path(root).resolve())
        except ValueError:
            warning("path_symlinked", f"a {kind} artifact is reported under the work directory but lives elsewhere through a symlinked directory")
    emit("artifact", kind=kind, path=str(p))


def warning(code: str, msg: str) -> None:
    emit("warning", code=code, msg=msg)


def error(code: str, msg: str) -> None:
    global _errored
    if _sink is None:
        return
    _errored = True
    emit("error", code=code if code in ERROR_CODES else "error", msg=msg)


def errored() -> bool:
    return _errored


def done(ok: bool) -> None:
    """The final line; later calls (and every later event) are ignored, so it is written exactly once."""
    global _done
    if _sink is None or _done:
        return
    emit("done", ok=bool(ok))
    _done = True


class Progress:
    """Counts finished items of one stage and reports `progress` with a simple elapsed-time ETA."""

    def __init__(self, stage_name: str, vid: str | None, total: int, clock: Callable[[], float] = time.monotonic):
        self.stage_name, self.vid, self.total, self.n = stage_name, vid, total, 0
        self._clock, self._t0 = clock, clock()

    def advance(self, n: int = 1) -> None:
        self.n = min(self.total, self.n + n)
        eta = None
        if self.n:
            eta = (self._clock() - self._t0) / self.n * (self.total - self.n)
        progress(self.stage_name, self.vid, self.n, self.total, eta)
