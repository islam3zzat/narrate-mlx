"""The heavy lock as the server sees it: read-only observation of `heavy.lock` and the lock directory rule, split out
of runner.py (a pure move plus reuse of heavylock's holder parser).

Nothing here ever takes the lock. The holder record's shape is defined once, by `parse_holder` in
skills/speak/heavylock.py; this module loads that file by path (the sibling skills/speak only: never a directory taken
from the environment, because the code runs inside the server process). jobsup.py does not use this module.
"""
from __future__ import annotations

import importlib.util
import os
import stat
import sys
from pathlib import Path
from typing import Mapping

import safefs
from procid import lstart_epoch, pgid_of, ps_started

_HEAVYLOCK_PATH = Path(__file__).resolve().parent.parent / "speak" / "heavylock.py"
_heavylock = None


def _load_heavylock():
    """speak's heavylock module, or None when the speak skill is not next to this one (then no holder is ever visible)."""
    global _heavylock
    if _heavylock is None:
        mod = sys.modules.get("heavylock")
        if mod is None or Path(getattr(mod, "__file__", "") or "").resolve() != _HEAVYLOCK_PATH:
            try:
                spec = importlib.util.spec_from_file_location("heavylock", _HEAVYLOCK_PATH)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
            except (OSError, ImportError, AttributeError):
                return None
            sys.modules["heavylock"] = mod
        _heavylock = mod
    return _heavylock


HOLDER_READ_BYTES = 4096


def read_holder(lock_file: Path) -> dict | None:
    """The holder record speak/explainer wrote into heavy.lock (`{"pid":..,"label":..,"started":..}`), or None.
    A plain read: never flock (taking the lock to look would race the real holders and change who waits). Stricter
    than the writers' own parser in one respect: the pid must be a positive int (not a bool)."""
    heavylock = _load_heavylock()
    raw = safefs.read_small(lock_file, HOLDER_READ_BYTES, oversize="truncate")
    if heavylock is None or raw is None:
        return None
    info = heavylock.parse_holder(raw)
    if info is not None and not isinstance(info["pid"], bool) and info["pid"] > 0:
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
    g = pgid_of(info["pid"])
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
