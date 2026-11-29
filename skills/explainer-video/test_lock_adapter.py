"""lock.py is a thin adapter over skills/speak/heavylock.py: pin the adapter's own behaviour (test_lock.py pins the protocol).

Every case runs in a fresh interpreter because the adapter caches the loaded module. No sleeps: processes are ordered by
pipes. Run from this directory (unittest)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEAK = HERE.parent / "speak"

PRELUDE = f"import sys, os\nfrom pathlib import Path\nsys.path.insert(0, {str(HERE)!r})\nimport lock\n"


class LockAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("NARRATE_LOCK_HELD", "NARRATE_LOCK_NOWAIT", "EXPLAINER_TTS_DIR")}
        self.env["NARRATE_LOCK_DIR"] = str(self.tmp / "locks")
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

    def run_py(self, body: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(body)], capture_output=True, text=True,
                              env=env or self.env, timeout=60)

    def spawn(self, body: str, env: dict | None = None) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", PRELUDE + textwrap.dedent(body)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env or self.env)
        self.procs.append(p)
        return p

    def fake_speak(self, name: str, source: str) -> Path:
        d = self.tmp / name
        d.mkdir()
        (d / "heavylock.py").write_text(textwrap.dedent(source), encoding="utf-8")
        return d

    # ---- loading -------------------------------------------------------------------------------------------------

    def test_attributes_pass_through_to_speaks_module(self) -> None:
        r = self.run_py(f"""
            sys.path.insert(0, {str(SPEAK)!r})
            import heavylock
            assert lock.LockBusy is heavylock.LockBusy and lock.LockUnavailable is heavylock.LockUnavailable
            assert lock.parse_holder is heavylock.parse_holder and lock.ENV_HELD == "NARRATE_LOCK_HELD"
            assert lock.lock_path() == heavylock.lock_path() == Path(os.environ["NARRATE_LOCK_DIR"]) / "heavy.lock"
            for name in ("__wrapped__", "__path__"):
                try:
                    getattr(lock, name)
                except AttributeError:
                    pass
                else:
                    raise SystemExit("dunder lookup must not load or pass through: " + name)
            try:
                lock.no_such_name
            except AttributeError:
                print("ok")
            """)
        self.assertEqual(r.stdout.strip(), "ok", r.stdout + r.stderr)

    def test_importing_adapter_does_not_load_speak(self) -> None:
        r = self.run_py("print('heavylock' in sys.modules)")
        self.assertEqual(r.stdout.strip(), "False", r.stderr)

    def test_explainer_tts_dir_wins_over_sibling_speak(self) -> None:
        d = self.fake_speak("custom", """
            MARK = "override"
            class LockBusy(Exception): pass
            def parse_holder(raw): return None
            def heavy(label, wait=None, timeout=None): return ("heavy", label, wait, timeout)
            """)
        r = self.run_py("print(lock.MARK, lock.heavy('L', wait=False, timeout=3))", {**self.env, "EXPLAINER_TTS_DIR": str(d)})
        self.assertEqual(r.stdout.strip(), "override ('heavy', 'L', False, 3)", r.stdout + r.stderr)

    def test_missing_override_falls_back_to_sibling_speak(self) -> None:
        empty = self.tmp / "empty"
        empty.mkdir()
        r = self.run_py("print(Path(lock._impl().__file__).resolve() == (lock.SKILL.parent / 'speak' / 'heavylock.py').resolve())",
                        {**self.env, "EXPLAINER_TTS_DIR": str(empty)})
        self.assertEqual(r.stdout.strip(), "True", r.stdout + r.stderr)

    def test_heavylock_without_parse_holder_is_rejected_not_driven_half_way(self) -> None:
        d = self.fake_speak("old", """
            class LockBusy(Exception): pass
            def heavy(label, wait=None, timeout=None): raise SystemExit("must not be called")
            """)
        env = {**self.env, "EXPLAINER_TTS_DIR": str(d)}
        r = self.run_py("""
            try:
                lock.heavy('x')
            except OSError as e:
                print("too old" in str(e), str(Path(os.environ["EXPLAINER_TTS_DIR"]) / "heavylock.py") in str(e))
            """, env)
        self.assertEqual(r.stdout.split(), ["True", "True"], r.stdout + r.stderr)
        # the rejection does not silently fall through to the sibling copy, and attribute access fails the same way
        r = self.run_py("""
            try:
                lock.LockBusy
            except OSError as e:
                print("rejected")
            """, env)
        self.assertEqual(r.stdout.strip(), "rejected", r.stdout + r.stderr)

    def test_acquire_or_die_reports_unusable_for_old_or_missing_heavylock(self) -> None:
        old = self.fake_speak("old", "class LockBusy(Exception): pass\n")
        for label, setup, env in (
            ("too old", "", {**self.env, "EXPLAINER_TTS_DIR": str(old)}),
            ("not found", f"lock.SKILL = Path({str(self.tmp / 'nowhere' / 'ev')!r})", self.env),
        ):
            with self.subTest(label):
                r = self.run_py(f"""
                    {setup}
                    calls = []
                    lock.acquire_or_die('x', False, lambda m: calls.append(("die", m)), lambda m, c: calls.append((c, m)))
                    print(calls)
                    """, env)
                self.assertTrue(r.stdout.startswith("[('lock_unusable', 'cannot use the heavy lock: "), r.stdout + r.stderr)
                self.assertEqual(r.stdout.count("lock_unusable"), 1)

    # ---- re-entrancy and wait defaults ---------------------------------------------------------------------------

    def test_nested_heavy_releases_only_at_outermost(self) -> None:
        p = self.spawn("""
            held = lambda: os.environ.get("NARRATE_LOCK_HELD")
            os.environ.pop("NARRATE_LOCK_HELD", None)
            with lock.heavy("outer"):
                outer_token = held()
                with lock.heavy("inner", wait=False):
                    assert held() == outer_token == str(os.getpid())
                print("inner-done", flush=True)
                sys.stdin.readline()              # parent probes: the lock must still be held
                assert held() == outer_token
            assert held() is None
            print("outer-done", flush=True)
            sys.stdin.readline()
            """)
        self.assertEqual(p.stdout.readline().strip(), "inner-done")
        probe = ("import sys; sys.path.insert(0, %r); import lock\n"
                 "try:\n    with lock.heavy('p', wait=False): print('got')\n"
                 "except lock.LockBusy: print('busy')\n") % str(HERE)
        busy = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(busy.stdout.strip(), "busy", busy.stderr)
        p.stdin.write("go\n")
        p.stdin.flush()
        self.assertEqual(p.stdout.readline().strip(), "outer-done")
        free = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(free.stdout.strip(), "got", free.stderr)

    def _hold(self) -> subprocess.Popen:
        p = self.spawn("with lock.heavy('holder'):\n    print('ready', flush=True)\n    sys.stdin.read()\n")
        self.assertEqual(p.stdout.readline().strip(), "ready")
        return p

    def test_wait_none_follows_nowait_env(self) -> None:
        self._hold()
        body = """
            try:
                with lock.heavy("w", timeout=0.3):
                    print("got")
            except lock.LockBusy as e:
                print(str(e).split(" held by")[0])
            """
        for val, expect in (("1", "heavy lock is"), ("on", "heavy lock is"), ("0", "timed out waiting for the heavy lock"),
                            ("", "timed out waiting for the heavy lock")):
            with self.subTest(NARRATE_LOCK_NOWAIT=val):
                r = self.run_py(body, {**self.env, "NARRATE_LOCK_NOWAIT": val})
                self.assertEqual(r.stdout.strip(), expect, r.stdout + r.stderr)
        # an explicit wait wins over the env in both directions
        r = self.run_py(body.replace("timeout=0.3", "wait=True, timeout=0.3"), {**self.env, "NARRATE_LOCK_NOWAIT": "1"})
        self.assertEqual(r.stdout.strip(), "timed out waiting for the heavy lock", r.stdout + r.stderr)
        r = self.run_py(body.replace("timeout=0.3", "wait=False"), {**self.env, "NARRATE_LOCK_NOWAIT": "0"})
        self.assertEqual(r.stdout.strip(), "heavy lock is", r.stdout + r.stderr)

    # ---- NARRATE_LOCK_HELD ---------------------------------------------------------------------------------------

    CHECK = ("import sys; sys.path.insert(0, %r); import heavylock, os\n"
             "fd = heavylock._open_lock()\nprint(heavylock._held_by_ancestor(fd))\n") % str(SPEAK)

    def _spawn_chain(self, token_pid_expr: str, env: dict) -> subprocess.CompletedProcess:
        """A (this python -c) -> B (intermediate) -> C (the check). The token is set in C's environment only."""
        inner = f"import os, subprocess, sys; os.environ['NARRATE_LOCK_HELD'] = str({token_pid_expr}); " \
                f"print(subprocess.run([sys.executable, '-c', {self.CHECK!r}], capture_output=True, text=True).stdout.strip())"
        mid = f"import os, subprocess, sys; print(subprocess.run([sys.executable, '-c', {inner!r}], capture_output=True, text=True).stdout.strip())"
        return subprocess.run([sys.executable, "-c", mid], capture_output=True, text=True, env=env, timeout=60)

    def test_held_token_honoured_only_for_live_ancestor_recorded_as_holder(self) -> None:
        # control: the token names the real holder, which is a grandparent of the checker
        code = (f"import sys; sys.path.insert(0, {str(HERE)!r}); import lock, subprocess\n"
                "with lock.heavy('top'):\n"
                f"    inner = {self.CHECK!r}\n"
                "    mid = 'import subprocess, sys; print(subprocess.run([sys.executable, \"-c\", ' + repr(inner) + '], capture_output=True, text=True).stdout.strip())'\n"
                "    print(subprocess.run([sys.executable, '-c', mid], capture_output=True, text=True).stdout.strip())\n")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(r.stdout.strip(), "True", r.stdout + r.stderr)

        # a live ancestor (the middle process) that is NOT the recorded holder of a held lock: refused
        holder = self._hold()
        r = self._spawn_chain("str(os.getppid())", self.env)
        self.assertEqual(r.stdout.strip(), "False", r.stdout + r.stderr)
        # the real holder's pid is live but not an ancestor: refused
        r = self._spawn_chain(str(holder.pid), self.env)
        self.assertEqual(r.stdout.strip(), "False", r.stdout + r.stderr)

    def test_held_token_with_record_naming_ancestor_but_free_lock_is_stale(self) -> None:
        lockfile = Path(self.env["NARRATE_LOCK_DIR"]) / "heavy.lock"
        lockfile.parent.mkdir(mode=0o700)
        # record names the middle process, but nobody holds the flock (holder crashed or the file is leftover)
        mid_pid_script = ("import os, subprocess, sys, json\n"
                          f"p = {str(lockfile)!r}\n"
                          "fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)\n"
                          "os.write(fd, json.dumps({'pid': os.getpid(), 'label': 'ghost', 'started': 1}).encode())\n"
                          "os.close(fd)\n"
                          "env = dict(os.environ, NARRATE_LOCK_HELD=str(os.getpid()))\n"
                          f"print(subprocess.run([sys.executable, '-c', {self.CHECK!r}], capture_output=True, text=True, env=env).stdout.strip())\n")
        r = subprocess.run([sys.executable, "-c", mid_pid_script], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(r.stdout.strip(), "False", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
