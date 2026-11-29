"""Heavy lock: real processes, no GPU and no Chrome. Run from this directory (unittest)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEAK = HERE.parent / "speak"

# A child that takes the lock (via lock.py or speak's copy), signals readiness, and holds it until stdin closes.
HOLDER = """
import sys, os
sys.path.insert(0, {dir!r})
import {mod} as m
with m.heavy("holder"):
    print("ready", flush=True)
    sys.stdin.read()
"""
# Tries the lock once without waiting and reports.
PROBE = """
import sys
sys.path.insert(0, {dir!r})
import {mod} as m
try:
    with m.heavy("probe", wait=False):
        print("got", flush=True)
except m.LockBusy as e:
    print("busy:", e, flush=True)
"""


class LockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {k: v for k, v in os.environ.items() if k not in ("NARRATE_LOCK_HELD", "NARRATE_LOCK_NOWAIT")}
        self.env["NARRATE_LOCK_DIR"] = str(Path(self.tmp.name) / "locks")
        self.procs: list[subprocess.Popen] = []
        self.addCleanup(self._reap)

    def _reap(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
            for f in (p.stdin, p.stdout, p.stderr):
                if f:
                    f.close()

    def spawn(self, code: str, env: dict | None = None) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=env or self.env)
        self.procs.append(p)
        return p

    def holder(self, mod: str = "lock", d: Path = HERE, env: dict | None = None) -> subprocess.Popen:
        p = self.spawn(HOLDER.format(dir=str(d), mod=mod), env)
        self.assertEqual(p.stdout.readline().strip(), "ready")
        return p

    def probe(self, mod: str = "lock", d: Path = HERE, env: dict | None = None) -> str:
        r = subprocess.run([sys.executable, "-c", PROBE.format(dir=str(d), mod=mod)], capture_output=True, text=True,
                           env=env or self.env, timeout=30)
        return r.stdout.strip()

    def test_second_process_waits_then_proceeds(self) -> None:
        h = self.holder()
        w = self.spawn(HOLDER.format(dir=str(HERE), mod="lock"))
        time.sleep(1.0)
        self.assertIsNone(w.poll())
        h.stdin.close()
        h.wait(timeout=10)
        self.assertEqual(w.stdout.readline().strip(), "ready")   # now it holds the lock
        w.stdin.close()
        w.wait(timeout=10)
        self.assertIn(f"waiting for heavy lock held by pid {h.pid} (holder)", w.stderr.read())

    def test_notice_printed_once(self) -> None:
        h = self.holder()
        w = self.spawn(HOLDER.format(dir=str(HERE), mod="lock"))
        time.sleep(1.2)
        h.stdin.close()
        self.assertEqual(w.stdout.readline().strip(), "ready")
        w.stdin.close()
        w.wait(timeout=10)
        self.assertEqual(w.stderr.read().count("waiting for heavy lock"), 1)

    def test_no_wait_fails_fast_and_names_holder(self) -> None:
        h = self.holder()
        t0 = time.monotonic()
        out = self.probe()
        self.assertLess(time.monotonic() - t0, 5)
        self.assertTrue(out.startswith("busy:") and f"pid {h.pid} (holder)" in out, out)

    def test_env_nowait_and_cli_error(self) -> None:
        self.holder()
        env = {**self.env, "NARRATE_LOCK_NOWAIT": "1"}
        code = "import sys; sys.path.insert(0, %r); import lock; lock.acquire_or_die('x', False, lambda m: sys.exit('explainer: ' + m))" % str(HERE)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("explainer: heavy lock is held by pid", r.stderr)

    def test_timeout(self) -> None:
        self.holder()
        code = ("import sys; sys.path.insert(0, %r); import lock\n"
                "try:\n    with lock.heavy('t', timeout=0.6): print('got')\n"
                "except lock.LockBusy as e: print('timeout:', e)\n") % str(HERE)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env, timeout=30)
        self.assertTrue(r.stdout.startswith("timeout: timed out waiting"), r.stdout)

    def test_child_of_holder_does_not_deadlock(self) -> None:
        child = ("import subprocess, sys; "
                 "r = subprocess.run([sys.executable, '-c', %r], capture_output=True, text=True); print(r.stdout.strip())"
                 % PROBE.format(dir=str(HERE), mod="lock"))
        code = ("import sys; sys.path.insert(0, %r); import lock, subprocess\n"
                "with lock.heavy('parent'):\n"
                "    r = subprocess.run([sys.executable, '-c', %r], capture_output=True, text=True)\n"
                "    print(r.stdout.strip())\n") % (str(HERE), child)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(r.stdout.strip(), "got", r.stdout + r.stderr)   # grandchild, no-wait, passes via the token

    def test_speak_copy_is_reentrant_under_explainer_holder(self) -> None:
        child = PROBE.format(dir=str(SPEAK), mod="heavylock")
        code = ("import sys; sys.path.insert(0, %r); import lock, subprocess\n"
                "with lock.heavy('parent'):\n"
                "    print(subprocess.run([sys.executable, '-c', %r], capture_output=True, text=True).stdout.strip())\n"
                ) % (str(HERE), child)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(r.stdout.strip(), "got", r.stdout + r.stderr)

    def test_speak_copy_and_lock_py_exclude_each_other(self) -> None:
        self.holder("heavylock", SPEAK)
        self.assertTrue(self.probe("lock", HERE).startswith("busy:"))
        for p in self.procs:
            p.kill()
        for p in self.procs:
            p.wait()
        self.procs.clear()
        self.holder("lock", HERE)
        self.assertTrue(self.probe("heavylock", SPEAK).startswith("busy:"))

    def test_spoofed_token_from_unrelated_process_does_not_bypass(self) -> None:
        h = self.holder()
        for token in (str(h.pid), str(os.getpid()), "1", "999999", "junk"):
            env = {**self.env, "NARRATE_LOCK_HELD": token}
            for mod, d in (("lock", HERE), ("heavylock", SPEAK)):
                out = self.probe(mod, d, env)
                self.assertTrue(out.startswith("busy:"), f"{mod} token={token}: {out}")

    def test_stale_token_with_free_lock_just_acquires(self) -> None:
        env = {**self.env, "NARRATE_LOCK_HELD": str(os.getpid())}
        self.assertEqual(self.probe(env=env), "got")

    def test_holder_death_releases(self) -> None:
        h = self.holder()
        self.assertTrue(self.probe().startswith("busy:"))
        h.kill()   # SIGKILL: the kernel drops the flock with the process
        h.wait()
        self.assertEqual(self.probe(), "got")

    def test_reentrant_in_one_process(self) -> None:
        code = ("import sys; sys.path.insert(0, %r); import lock\n"
                "with lock.heavy('a', wait=False):\n"
                "    with lock.heavy('b', wait=False): print('nested')\n"
                "print('free')\n") % str(HERE)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(r.stdout.split(), ["nested", "free"], r.stderr)

    def test_golden_children_get_the_token(self) -> None:
        """Regression: golden.py once built its child env before taking the lock, so `explainer.py audio` deadlocked."""
        code = ("import sys; sys.path.insert(0, %r); sys.path.insert(0, %r); import lock, golden\n"
                "with lock.heavy('g'):\n    print(golden.env().get('NARRATE_LOCK_HELD'))\n") % (str(HERE), str(HERE / "tests"))
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertRegex(r.stdout.strip(), r"^\d+$", r.stderr)

    def test_hostile_ps_on_path_does_not_affect_ancestor_check(self) -> None:
        bad = Path(self.tmp.name) / "bin"
        bad.mkdir()
        (bad / "ps").write_text("#!/bin/sh\necho 1\n")   # would claim every pid's parent is init
        (bad / "ps").chmod(0o755)
        for mod, d in (("lock", HERE), ("heavylock", SPEAK)):
            child = PROBE.format(dir=str(d), mod=mod)
            code = ("import sys, os; sys.path.insert(0, %r); import lock, subprocess\n"
                    "os.environ['PATH'] = %r + os.pathsep + os.environ['PATH']\n"
                    "with lock.heavy('parent'):\n"
                    "    print(subprocess.run([sys.executable, '-c', %r], capture_output=True, text=True).stdout.strip())\n"
                    ) % (str(HERE), str(bad), child)
            r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env, timeout=60)
            self.assertEqual(r.stdout.strip(), "got", f"{mod}: {r.stdout}{r.stderr}")
        # and an unrelated process is still refused with the hostile ps first on PATH
        self.holder()
        env = {**self.env, "PATH": f"{bad}{os.pathsep}{os.environ['PATH']}", "NARRATE_LOCK_HELD": "1"}
        self.assertTrue(self.probe(env=env).startswith("busy:"))

    def test_unsafe_lock_dir_is_rejected_cleanly(self) -> None:
        base = Path(self.tmp.name)
        wide = base / "wide"
        wide.mkdir()
        wide.chmod(0o770)
        afile = base / "afile"
        afile.write_text("x")
        real = base / "real"
        real.mkdir(mode=0o700)
        (real / "heavy.lock").symlink_to(base / "target")
        for d in (wide, afile / "sub", real):
            env = {**self.env, "NARRATE_LOCK_DIR": str(d)}
            code = ("import sys; sys.path.insert(0, %r); import lock; "
                    "lock.acquire_or_die('x', False, lambda m: sys.exit('explainer: ' + m))") % str(HERE)
            r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(r.returncode, 1, d)
            self.assertIn("explainer: cannot use the heavy lock:", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
            out = subprocess.run([sys.executable, str(SPEAK / "speak.py"), "--out", str(base / "o.wav"), "Hello"],
                                 capture_output=True, text=True, env=env, timeout=60)
            if out.returncode != 1 or "cannot use the heavy lock" not in out.stderr:   # speak's deps live in its uv env
                code2 = ("import sys; sys.path.insert(0, %r); import heavylock\n"
                         "try:\n    with heavylock.heavy('x', wait=False): pass\n"
                         "except heavylock.LockUnavailable as e: print('unavailable', e)\n") % str(SPEAK)
                r2 = subprocess.run([sys.executable, "-c", code2], capture_output=True, text=True, env=env, timeout=30)
                self.assertTrue(r2.stdout.startswith("unavailable"), f"{d}: {r2.stdout}{r2.stderr}")

    def test_nowait_env_only_truthy_values(self) -> None:
        for val, nowait in (("1", True), (" TRUE ", True), ("Yes", True), ("on", True),
                            ("off", False), ("0", False), ("x", False), ("", False), ("no", False), ("false", False)):
            for mod, d in (("lock", HERE), ("heavylock", SPEAK)):
                code = "import sys; sys.path.insert(0, %r); import %s as m; print(m.nowait_from_env())" % (str(d), mod)
                r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                   env={**self.env, "NARRATE_LOCK_NOWAIT": val}, timeout=30)
                self.assertEqual(r.stdout.strip(), str(nowait), f"{mod} {val!r}")

    def test_lock_file_is_private_and_path_is_fixed(self) -> None:
        self.probe()
        d = Path(self.env["NARRATE_LOCK_DIR"])
        self.assertEqual(oct((d).stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct((d / "heavy.lock").stat().st_mode & 0o777), "0o600")


if __name__ == "__main__":
    unittest.main()
