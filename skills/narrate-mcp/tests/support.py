"""Shared test helpers: path setup, a temp HOME, a Service wired to the fake CLI."""
import asyncio
import importlib.util
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
REPO = PKG.parent.parent
sys.path.insert(0, str(PKG))

import jobs  # noqa: E402
import procid  # noqa: E402
import runner  # noqa: E402
import server  # noqa: E402

FAKE = HERE / "fake_speak.py"
VOICES = ["af_heart", "am_adam"]


def load_events():
    spec = importlib.util.spec_from_file_location("ev_events", REPO / "skills/explainer-video/events.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ev_events"] = mod  # dataclass-free module, but keep it importable by name
    spec.loader.exec_module(mod)
    return mod


class Modes:
    """Mutable holder so a test can switch the fake CLI's behaviour between jobs without monkeypatching."""

    def __init__(self, mode="ok", hold=0.4):
        self.mode, self.hold = mode, hold

    def argv(self, job_dir, params):
        return [sys.executable, str(FAKE), "--mode", self.mode, "--hold", str(self.hold), "--voice", params.voice, "--out", str(job_dir / "out.wav")]


class TempHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nm")
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(os.path.realpath(self._tmp.name))
        self.base = self.home / ".cache/narrate-mlx"
        self.root = self.base / "jobs"
        self.addCleanup(self._reap_job_groups)   # runs before the temp dir goes: a detached job (the default) must not outlive its test

    def _reap_job_groups(self):
        store = jobs.JobStore(self.root)
        for jid in store.ids():
            child = (store.load(jid) or {}).get("child") or {}
            pid, pgid = child.get("pid"), child.get("pgid")
            if child.get("sup") is True and isinstance(pid, int) and pgid == pid and procid.identity_matches(pid, child.get("started"), pgid):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    pass

    def make_service(self, modes=None, **kw):
        modes = modes or Modes()
        self.modes = modes
        environ = {"PATH": "/usr/bin:/bin", "HOME": str(self.home)}
        args = dict(root=self.root, lock_dir=self.base, home=self.home, environ=environ, speak_dir=None, uv=None,
                    voices=VOICES, argv_builder=modes.argv, poll_s=0.1, grace_s=0.5)
        args.update(kw)
        return server.Service(**args)


async def until(pred, timeout=15.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(step)
    return False


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
