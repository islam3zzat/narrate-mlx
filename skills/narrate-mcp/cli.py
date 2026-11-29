"""Run the explainer-video CLI (and its Node helper) for the project tools: one subprocess per call, bounded in every way.

Each call gets a private scratch directory (0700, fresh) holding its TMPDIR and its `--events-file`, runs in its own process group
(`start_new_session`), reads stdout up to a cap, keeps only a short stderr tail, and is stopped SIGTERM-first (the CLI then writes
its `done` event and its browsers exit) with a SIGKILL after the grace period. At most MAX_CONCURRENT calls run at once.
The interpreter is this server's own (`sys.executable`); the environment is `policy.child_env` (an allowlist). Tool input never
reaches argv except as a positional after `--` (policy.explainer_argv), and never reaches the environment.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Sequence

import jobs
import policy
import runner

MAX_STDOUT = 2_000_000
STDERR_TAIL = 2048
MAX_CONCURRENT = 2
EVENTS_READ_CAP = 256 * 1024
KILL_GRACE_S = 12.0


@dataclass
class CliResult:
    code: int | None          # None: killed (timeout, oversized output) or never started
    stdout: str
    stderr_tail: str          # sanitized, untrusted
    error_code: str | None    # the CLI's typed `error` event (events.ERROR_CODES), when it wrote one
    error_msg: str | None     # that event's message, sanitized, untrusted
    timed_out: bool = False
    truncated: bool = False   # stdout went over MAX_STDOUT and the process was stopped
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out and not self.truncated


def parse_events(text: str) -> tuple[str | None, str | None]:
    """The code and message of the last `error` event in an NDJSON events file; tolerant of garbage lines. The message can
    carry raw tool output: callers sanitize it and treat it as untrusted."""
    code = msg = None
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("ev") == "error" and isinstance(ev.get("code"), str):
            code, msg = ev["code"], ev.get("msg") if isinstance(ev.get("msg"), str) else None
    return code, msg


def parse_warnings(text: str) -> list[str]:
    """Up to 50 `warning` event messages from an NDJSON events file; callers sanitize them and treat them as untrusted."""
    warnings: list[str] = []
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("ev") == "warning" and isinstance(ev.get("msg"), str):
            warnings.append(ev["msg"])
            if len(warnings) >= 50:
                break
    return warnings


async def _read_capped(stream: asyncio.StreamReader, cap: int, out: bytearray, over: asyncio.Event) -> None:
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        if len(out) + len(chunk) > cap:
            out += chunk[:max(0, cap - len(out))]
            over.set()
            while await stream.read(65536):   # keep draining: the child must not block on a full pipe while it is being stopped
                pass
            return
        out += chunk


async def _read_tail(stream: asyncio.StreamReader, tail: bytearray) -> None:
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        tail += chunk
        del tail[:-STDERR_TAIL]


class CliRunner:
    def __init__(self, *, skill_dir: Path, environ: Mapping[str, str], lock_dir: Path, scratch_base: Path,
                 python: str | None = None, grace_s: float = KILL_GRACE_S, max_concurrent: int = MAX_CONCURRENT):
        self.skill_dir, self.environ, self.lock_dir, self.scratch_base = Path(skill_dir), dict(environ), Path(lock_dir), Path(scratch_base)
        self.python = python or sys.executable
        self.grace_s = grace_s
        self._sem = asyncio.Semaphore(max_concurrent)
        self._active: dict[int, Path] = {}

    def available(self) -> bool:
        return (self.skill_dir / "explainer.py").is_file()

    def preflight(self) -> None:
        """Create the scratch base (0700) and refuse one that is not ours (raises OSError)."""
        self.scratch_base.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(self.scratch_base)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise OSError(f"{self.scratch_base} is not a directory owned by you and closed to group/other writes")

    async def explainer(self, cmd: str, *opts: str, positionals: Sequence[str] = (), stdin: bytes | None = None, timeout: float = 60.0) -> CliResult:
        """`explainer.py CMD --events-file F OPTS -- POSITIONALS`, the events file in a private scratch directory."""
        return await self._run(lambda ev: policy.explainer_argv(self.python, self.skill_dir, cmd, *opts, positionals=positionals,
                                                                events_file=str(ev)), stdin, timeout, events=True)

    async def tsx(self, *args: str, timeout: float = 60.0) -> CliResult:
        """`node_modules/.bin/tsx src/cli.ts ARGS` (read-only helpers such as visual-docs)."""
        tsx = self.skill_dir / "node_modules/.bin/tsx"
        if not tsx.is_file():
            return CliResult(None, "", "", "tool_missing", "node_modules is missing: run `make setup`")
        return await self._run(lambda ev: [str(tsx), str(self.skill_dir / "src/cli.ts"), *args], None, timeout, events=False)

    async def _run(self, build: Callable[[Path], list[str]], stdin: bytes | None, timeout: float, events: bool) -> CliResult:
        async with self._sem:
            scratch = Path(tempfile.mkdtemp(prefix="c-", dir=self.scratch_base))   # 0700, fresh, ours
            try:
                ev = scratch / "events.ndjson"
                if events:
                    os.close(os.open(ev, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
                (scratch / "tmp").mkdir(mode=0o700)
                env = policy.child_env(self.environ, self.lock_dir, scratch)   # TMPDIR = scratch/tmp
                self._with_node(env)
                return await self._exec(build(ev), env, stdin, timeout, ev if events else None, scratch)
            finally:
                shutil.rmtree(scratch, ignore_errors=True)

    @staticmethod
    def _with_node(env: dict[str, str]) -> None:
        """Desktop clients start servers with a minimal PATH: when `node` is not on it, add the newest nvm install (as env.tool_env does)."""
        runner.with_node(env)

    async def shutdown(self) -> None:
        """Stop every in-flight CLI process group (SIGTERM then SIGKILL) and remove their scratch dirs."""
        active = list(self._active.items())
        if not active:
            return
        await asyncio.gather(*(runner.kill_group(pid, self.grace_s) for pid, _ in active), return_exceptions=True)
        for pid, scratch in active:
            self._active.pop(pid, None)
            shutil.rmtree(scratch, ignore_errors=True)

    async def _exec(self, argv: list[str], env: dict[str, str], stdin: bytes | None, timeout: float,
                    events_file: Path | None, scratch: Path | None = None) -> CliResult:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=env, cwd=str(self.skill_dir), start_new_session=True)
        except OSError as e:
            return CliResult(None, "", jobs.sanitize(str(e)), "tool_missing", "the CLI could not be started")
        if scratch is not None:
            self._active[proc.pid] = scratch
        out, tail, over = bytearray(), bytearray(), asyncio.Event()
        readers = [asyncio.create_task(_read_capped(proc.stdout, MAX_STDOUT, out, over)), asyncio.create_task(_read_tail(proc.stderr, tail))]
        feeder = asyncio.create_task(runner._feed(proc.stdin, stdin)) if stdin is not None else None
        waiter, killer = asyncio.create_task(proc.wait()), asyncio.create_task(over.wait())
        timed_out = truncated = False
        try:
            done, _ = await asyncio.wait({waiter, killer}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if waiter not in done:
                timed_out, truncated = not done, killer in done
                await runner.kill_group(proc.pid, self.grace_s)
                await asyncio.wait_for(proc.wait(), 10)
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)   # strays (a browser the CLI left behind) die with the call
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.gather(*readers, return_exceptions=True), 10)
        except BaseException:   # cancelled (the client went away) or an internal error: never leave the group running
            with contextlib.suppress(Exception):
                await asyncio.shield(runner.kill_group(proc.pid, self.grace_s))
            raise
        finally:
            self._active.pop(proc.pid, None)
            for t in (killer, waiter, *readers, *([feeder] if feeder else [])):
                if not t.done():
                    t.cancel()
        code, msg, raw_warns = None, None, []
        if events_file is not None:
            with contextlib.suppress(OSError), open(events_file, "rb") as f:
                raw_ev = f.read(EVENTS_READ_CAP).decode("utf-8", "replace")
                code, msg = parse_events(raw_ev)
                raw_warns = parse_warnings(raw_ev)
        warns = [jobs.sanitize(w, 500, tail=False) for w in raw_warns]
        return CliResult(None if (timed_out or truncated) else proc.returncode, out.decode("utf-8", "replace"),
                         jobs.sanitize(tail.decode("utf-8", "replace"), STDERR_TAIL), code,
                         jobs.sanitize(msg, 500) if msg else None, timed_out, truncated, warns)
