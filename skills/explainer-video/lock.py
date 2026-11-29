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

The protocol itself lives in `skills/speak/heavylock.py` (standard library only, also used by `speak.py`); this module is
a thin adapter that loads it by path on first use, so commands that never take the lock (`check`, `report`, ...) do not
need the speak skill, plus `acquire_or_die` with explainer's error reporting. `test_lock.py` is the protocol's test suite.
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parent
ENV_DIR = "NARRATE_LOCK_DIR"
ENV_NOWAIT = "NARRATE_LOCK_NOWAIT"
ENV_HELD = "NARRATE_LOCK_HELD"

_impl_mod = None


def _impl():
    """speak's heavylock module (`$EXPLAINER_TTS_DIR` first, then the sibling skills/speak, as env.find_speak does)."""
    global _impl_mod
    if _impl_mod is not None:
        return _impl_mod
    for base in (os.environ.get("EXPLAINER_TTS_DIR"), SKILL.parent / "speak"):
        path = Path(base) / "heavylock.py" if base else None
        if path is not None and path.is_file():
            mod = sys.modules.get("heavylock")
            if mod is None or Path(getattr(mod, "__file__", "") or "").resolve() != path.resolve():
                spec = importlib.util.spec_from_file_location("heavylock", path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                sys.modules["heavylock"] = mod
            if not hasattr(mod, "parse_holder"):   # an older speak checkout (no timeout/depth support) must not be driven half-way
                raise OSError(f"{path} is too old for this explainer-video; update the speak skill or fix EXPLAINER_TTS_DIR")
            _impl_mod = mod
            return mod
    raise OSError("heavylock.py not found next to explainer-video (skills/speak/heavylock.py); set EXPLAINER_TTS_DIR to the speak skill folder")


def __getattr__(name: str):
    """Everything else (LockBusy, LockUnavailable, lock_path, nowait_from_env, read_holder, ...) is speak's, loaded lazily."""
    if name.startswith("__"):
        raise AttributeError(name)
    return getattr(_impl(), name)


def heavy(label: str, wait: bool | None = None, timeout: float | None = None):
    """Hold the heavy lock for the block (see skills/speak/heavylock.py)."""
    return _impl().heavy(label, wait=wait, timeout=timeout)


def acquire_or_die(label: str, no_wait: bool, die, die_code=None) -> None:
    """Take the heavy lock for the rest of this process (released at exit, even on SIGKILL). `die(msg)` reports busy.
    A caller that wants machine-readable codes passes `die_code(msg, code)` instead ("lock_busy" / "lock_unusable")."""
    if die_code is None:
        def die_code(msg, code):
            die(msg)
    try:
        lock_busy = _impl().LockBusy
    except OSError as e:
        die_code(f"cannot use the heavy lock: {e}", "lock_unusable")
        return
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(heavy(label, wait=False if no_wait else None))
    except lock_busy as e:
        die_code(str(e), "lock_busy")
    except OSError as e:
        die_code(f"cannot use the heavy lock: {e}", "lock_unusable")
    import atexit
    atexit.register(stack.close)
