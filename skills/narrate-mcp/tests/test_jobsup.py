"""The per-job supervisor (jobsup.py) and the runner's spawn/observe/finalize on top of it. Zero GPU, zero Chrome: the fake CLI sleeps."""
import asyncio
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import support
import jobs
import jobsup
import policy
import procid
import runner
from support import until, pid_alive

FAKE_EV = support.HERE / "fake_explainer.py"
NODEADLINE = support.HERE / "fake_supervisor_nodeadline.py"
SLOWSUP = support.HERE / "fake_supervisor_slow.py"
PARAMS = policy.SpeakParams("hello", "af_heart", 1.0)


def wait_for(pred, timeout=15.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


def group_gone(pgid):
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return True
    return False


def ppid_of(pid):
    return int(subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout.strip() or -1)


def sleep_cli(secs, code=0, *extra):
    return [sys.executable, str(FAKE_EV), "sleep", str(secs), str(code), *extra]


# A stand-in for the MCP server: starts the supervisor exactly as runner.spawn does, reports, and SIGKILLs itself.
DYING_SERVER = r"""
import json, os, signal, subprocess, sys
jd, deadline, cmd = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
log = os.open(os.path.join(jd, "stderr.log"), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
p = subprocess.Popen([sys.executable, "-I", sys.argv[4], jd, deadline, "--grace", "0.5", "--"] + cmd,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log, start_new_session=True, cwd=jd)
p.wait()
print("started", flush=True)
os.kill(os.getpid(), signal.SIGKILL)
"""


class SupCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="js")
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(os.path.realpath(self._tmp.name))
        self.jd = self.home / "j_0123456789abcdef"
        self.jd.mkdir(mode=0o700)
        self.pgids = []
        self.addCleanup(self._reap)

    def _reap(self):
        for g in self.pgids:
            try:
                os.killpg(g, signal.SIGKILL)
            except OSError:
                pass

    def sup_info(self):
        info = wait_for(lambda: jobsup.read_sup(self.jd), 10)
        self.assertIsNotNone(info, "sup.json never appeared")
        self.pgids.append(info["pgid"])
        return info

    def start(self, cmd, *, deadline=None, grace=0.5, stdin_input=False):
        log = os.open(self.jd / "stderr.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        argv = [sys.executable, "-I", str(support.PKG / "jobsup.py"), str(self.jd), repr(float(deadline or time.time() + 600)), "--grace", str(grace)]
        if stdin_input:
            argv.append("--stdin-input")
        p = subprocess.Popen(argv + ["--", *cmd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log, start_new_session=True, cwd=self.jd)
        os.close(log)
        self.assertEqual(p.wait(10), 0)  # the launcher: exits right after its fork
        return self.sup_info()

    def start_via_dying_server(self, cmd, deadline=None):
        srv = subprocess.Popen([sys.executable, "-c", DYING_SERVER, str(self.jd), repr(float(deadline or time.time() + 600)), json.dumps(cmd),
                                str(support.PKG / "jobsup.py")], stdout=subprocess.PIPE, text=True)
        self.assertEqual(srv.stdout.readline().strip(), "started")
        self.assertEqual(srv.wait(10), -signal.SIGKILL)  # the "server" is dead before the job is done
        srv.stdout.close()
        return self.sup_info()

    def exit_info(self, timeout=20):
        info = wait_for(lambda: jobsup.read_exit(self.jd), timeout)
        self.assertIsNotNone(info, "exit.json never appeared")
        return info

    def log(self):
        return (self.jd / "stderr.log").read_text()


class Survival(SupCase):
    def test_supervisor_outlives_a_sigkilled_server_and_records_the_exit_and_late_stderr(self):
        info = self.start_via_dying_server(sleep_cli(1.5, 3, "--late-stderr", "written after the server died"))
        self.assertTrue(pid_alive(info["pid"]))  # the server is gone, the job is not
        ex = self.exit_info()
        self.assertEqual((ex["code"], ex["signal"], ex["timed_out"], ex["cancelled"]), (3, None, False, False))
        self.assertIn("written after the server died", self.log())  # no EPIPE: the CLI's stderr is a file, not a pipe to the server
        self.assertTrue(wait_for(lambda: group_gone(info["pgid"]), 5))

    def test_reparented_to_launchd_and_leads_its_own_group(self):
        info = self.start(sleep_cli(30, 0))
        self.assertEqual(ppid_of(info["pid"]), 1)       # never a child of the starter, even while it is alive (this test process)
        self.assertEqual(os.getpgid(info["pid"]), info["pid"])
        self.assertEqual(info["pgid"], info["pid"])
        self.assertEqual(os.getsid(info["pid"]), info["pid"])
        self.assertIsNone(info["started"])   # the supervisor does not run ps before sup.json; the server computes the start time
        self.assertEqual(os.stat(self.jd / "sup.json").st_mode & 0o777, 0o600)

    def test_cli_runs_in_the_supervisors_group_with_clean_stdio_and_default_sighup(self):
        info = self.start([sys.executable, "-c",
                           "import os, signal, sys, time\n"
                           "open('probe','w').write(f'{os.getpgrp()} {signal.getsignal(signal.SIGHUP)} {os.isatty(0)} {os.fstat(1).st_rdev}')\n"
                           "time.sleep(0.2)"])
        self.exit_info()
        pgid, hup, tty, _ = (self.jd / "probe").read_text().split(maxsplit=3)
        self.assertEqual(int(pgid), info["pgid"])
        self.assertEqual(hup, "0")  # SIG_DFL   # ignoring SIGHUP in the supervisor must not leak into the CLI
        self.assertEqual(tty, "False")

    def test_natural_exit_codes_and_signals(self):
        self.start(sleep_cli(0.2, 7))
        ex = self.exit_info()
        self.assertEqual((ex["code"], ex["signal"], ex["timed_out"], ex["cancelled"]), (7, None, False, False))
        self.assertEqual(os.stat(self.jd / "exit.json").st_mode & 0o777, 0o600)
        self.assertEqual(sorted(p.name for p in self.jd.iterdir() if p.name.endswith(".tmp")), [])
        shutil.rmtree(self.jd)
        self.jd.mkdir(mode=0o700)
        # SIGUSR1 (default action: terminate) rather than SIGABRT: an aborting Python.app raises the macOS crash dialog.
        self.start([sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGUSR1)"])
        ex = self.exit_info()
        self.assertEqual((ex["code"], ex["signal"]), (None, int(signal.SIGUSR1)))

    def test_sighup_and_sigpipe_do_not_stop_the_supervisor(self):
        info = self.start(sleep_cli(1.0, 5))
        os.kill(info["pid"], signal.SIGHUP)
        os.kill(info["pid"], signal.SIGPIPE)
        self.assertEqual(self.exit_info()["code"], 5)

    def test_speak_text_comes_from_input_file_on_stdin(self):
        (self.jd / "input.txt").write_text("héllo wörld", encoding="utf-8")
        self.start([sys.executable, "-c", "import sys; open('got','w', encoding='utf-8').write(sys.stdin.read())"], stdin_input=True)
        self.assertEqual(self.exit_info()["code"], 0)
        self.assertEqual((self.jd / "got").read_text(encoding="utf-8"), "héllo wörld")

    def test_input_file_is_never_followed_through_a_symlink(self):
        secret = self.home / "secret.txt"
        secret.write_text("do not read")
        os.symlink(secret, self.jd / "input.txt")
        self.start([sys.executable, "-c", "import sys; open('got','w').write(sys.stdin.read())"], stdin_input=True)
        ex = self.exit_info()
        self.assertIn("spawn_error", ex)
        self.assertFalse((self.jd / "got").exists())

    def test_command_that_cannot_start_is_reported(self):
        self.start(["/nonexistent/uv", "run"])
        ex = self.exit_info()
        self.assertEqual((ex["code"], ex["signal"], ex["spawn_error"]), (None, None, "FileNotFoundError"))

    def test_stderr_is_capped_and_never_blocks_the_cli(self):
        self.start([sys.executable, "-c", "import os\nfor _ in range(48): os.write(2, b'x' * 65536)"])
        self.assertEqual(self.exit_info()["code"], 0)
        self.assertLessEqual((self.jd / "stderr.log").stat().st_size, jobsup.MAX_LOG_BYTES)
        self.assertGreater((self.jd / "stderr.log").stat().st_size, 1000)


class Stopping(SupCase):
    def check_stopped(self, info, ex, sig, cancelled, timed_out):
        self.assertEqual((ex["cancelled"], ex["timed_out"]), (cancelled, timed_out))
        self.assertEqual((ex["code"], ex["signal"]), (None, int(sig)))
        self.assertTrue(wait_for(lambda: group_gone(info["pgid"]), 8), "the group outlived the supervisor")

    def test_absolute_deadline_fires_with_no_server_alive(self):
        info = self.start_via_dying_server(sleep_cli(60, 0, "--pidfile", str(self.jd / "cli.pid"), "--grandchild"), deadline=time.time() + 1.0)
        t0 = time.monotonic()
        ex = self.exit_info()
        self.check_stopped(info, ex, signal.SIGTERM, False, True)
        self.assertLess(time.monotonic() - t0, 8)
        gc = int(Path(str(self.jd / "cli.pid") + ".gc").read_text())
        self.assertTrue(wait_for(lambda: not pid_alive(gc), 5), "grandchild survived the deadline")

    def test_deadline_in_the_past_stops_at_once_and_escalates_past_ignored_sigterm(self):
        t0 = time.monotonic()
        info = self.start(sleep_cli(60, 0, "--pidfile", str(self.jd / "cli.pid"), "--ignore-term"), deadline=time.time() + 0.5, grace=0.6)
        ex = self.exit_info()
        self.check_stopped(info, ex, signal.SIGKILL, False, True)
        self.assertLess(time.monotonic() - t0, 8)

    def test_cancel_marker_file(self):
        info = self.start(sleep_cli(60, 0, "--pidfile", str(self.jd / "cli.pid"), "--grandchild"))
        self.assertTrue(wait_for((self.jd / "cli.pid.gc").exists, 10))
        (self.jd / "cancel").write_text("")
        self.check_stopped(info, self.exit_info(), signal.SIGTERM, True, False)
        gc = int((self.jd / "cli.pid.gc").read_text())
        self.assertTrue(wait_for(lambda: not pid_alive(gc), 5))

    def test_sigterm_to_the_supervisor(self):
        info = self.start(sleep_cli(60, 0, "--pidfile", str(self.jd / "cli.pid"), "--grandchild"))
        self.assertTrue(wait_for((self.jd / "cli.pid.gc").exists, 10))
        os.kill(info["pid"], signal.SIGTERM)
        self.check_stopped(info, self.exit_info(), signal.SIGTERM, True, False)

    def test_cancel_escalates_to_sigkill_when_sigterm_is_ignored(self):
        info = self.start(sleep_cli(60, 0, "--pidfile", str(self.jd / "cli.pid"), "--ignore-term"), grace=0.5)
        self.assertTrue(wait_for((self.jd / "cli.pid").exists, 10))
        (self.jd / "cancel").write_text("")
        self.check_stopped(info, self.exit_info(), signal.SIGKILL, True, False)

    def test_leftovers_of_a_finished_cli_are_removed(self):
        info = self.start(sleep_cli(0.3, 0, "--pidfile", str(self.jd / "cli.pid"), "--grandchild"))
        self.assertEqual(self.exit_info()["code"], 0)
        gc = int((self.jd / "cli.pid.gc").read_text())
        self.assertTrue(wait_for(lambda: not pid_alive(gc), 8), "a leftover of the finished CLI survived")
        self.assertTrue(wait_for(lambda: group_gone(info["pgid"]), 8))


class InputAndMarker(SupCase):
    def test_a_fifo_in_place_of_input_txt_fails_fast_with_a_typed_error(self):
        os.mkfifo(self.jd / "input.txt", 0o600)
        t0 = time.monotonic()
        self.start([sys.executable, "-c", "open('ran','w')"], stdin_input=True)
        ex = self.exit_info(5)
        self.assertEqual(ex["spawn_error"], "OSError")
        self.assertLess(time.monotonic() - t0, 5)
        self.assertFalse((self.jd / "ran").exists())

    def test_oversized_input_txt_is_refused(self):
        (self.jd / "input.txt").write_bytes(b"x" * (jobsup.MAX_INPUT_BYTES + 1))
        self.start([sys.executable, "-c", "open('ran','w')"], stdin_input=True)
        self.assertEqual(self.exit_info(5)["spawn_error"], "OSError")
        self.assertFalse((self.jd / "ran").exists())

    def test_input_at_the_limit_is_fed_in_blocking_mode(self):
        (self.jd / "input.txt").write_bytes(b"y" * jobsup.MAX_INPUT_BYTES)
        self.start([sys.executable, "-c", "import sys; open('n','w').write(str(len(sys.stdin.buffer.read())))"], stdin_input=True)
        self.assertEqual(self.exit_info(10)["code"], 0)
        self.assertEqual((self.jd / "n").read_text(), str(jobsup.MAX_INPUT_BYTES))

    def test_cancel_marker_before_start_runs_nothing(self):
        (self.jd / "cancel").write_text("")
        self.start([sys.executable, "-c", "open('ran','w')"])
        ex = self.exit_info(5)
        self.assertEqual((ex["cancelled"], ex["spawn_error"]), (True, "CancelledBeforeStart"))
        self.assertFalse((self.jd / "ran").exists())


class Arguments(SupCase):
    def run_main(self, *args):
        return subprocess.run([sys.executable, "-I", str(support.PKG / "jobsup.py"), *args], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)

    def test_bad_arguments_exit_2_without_forking_or_running_anything(self):
        d, dl, cmd = str(self.jd), repr(time.time() + 60), [sys.executable, "-c", "open('ran','w')"]
        loose = self.home / "loose"
        loose.mkdir(mode=0o755)
        os.chmod(loose, 0o755)
        link = self.home / "linkdir"
        os.symlink(self.jd, link)
        cases = {
            "no separator": [d, dl],
            "no command": [d, dl, "--"],
            "relative dir": ["rel/dir", dl, "--", *cmd],
            "missing dir": [str(self.home / "nope"), dl, "--", *cmd],
            "group-readable dir": [str(loose), dl, "--", *cmd],
            "symlinked dir": [str(link), dl, "--", *cmd],
            "garbage deadline": [d, "soon", "--", *cmd],
            "nan deadline": [d, "nan", "--", *cmd],
            "negative deadline": [d, "-5", "--", *cmd],
            "unknown option": [d, dl, "--bogus", "--", *cmd],
            "grace without value": [d, dl, "--grace", "--", *cmd],
            "huge grace": [d, dl, "--grace", "99999", "--", *cmd],
            "empty argv word": [d, dl, "--", ""],
        }
        for name, args in cases.items():
            r = self.run_main(*args)
            self.assertEqual(r.returncode, 2, (name, r.stderr))
            self.assertIn("jobsup:", r.stderr, name)
        self.assertFalse((self.jd / "sup.json").exists())
        self.assertFalse((self.jd / "ran").exists())

    def test_deadline_has_an_upper_bound(self):
        for far in ("1e300", repr(time.time() + 90000), repr(time.time() + 1e9), "inf"):
            with self.assertRaises(jobsup.UsageError, msg=far):
                jobsup.parse_args([str(self.jd), far, "--", "/bin/true"])
            r = self.run_main(str(self.jd), far, "--", "/bin/true")
            self.assertEqual(r.returncode, 2, far)
        self.assertEqual(jobsup.parse_args([str(self.jd), repr(time.time() + 3600), "--", "/bin/true"])[3], False)
        jobsup.parse_args([str(self.jd), repr(time.time() + 80000), "--", "/bin/true"])

    def test_foreign_owner_is_refused(self):
        real = os.lstat(self.jd)
        fake = SimpleNamespace(st_mode=real.st_mode, st_uid=os.getuid() + 1)
        with mock.patch.object(jobsup.os, "lstat", return_value=fake):
            with self.assertRaises(jobsup.UsageError):
                jobsup.parse_args([str(self.jd), "123", "--", "/bin/true"])
        self.assertEqual(jobsup.parse_args([str(self.jd), "123", "--grace", "2", "--stdin-input", "--", "/bin/true", "a"]),
                         (str(self.jd), 123.0, 2.0, True, ["/bin/true", "a"]))


class Readers(SupCase):
    GOOD_EXIT = {"v": 1, "code": 0, "signal": None, "timed_out": False, "cancelled": False, "finished": 1.5}
    GOOD_SUP = {"v": 1, "pid": 4242, "pgid": 4242, "started": "Fri Nov 28 10:00:00 2026"}

    def put(self, name, obj, raw=None):
        p = self.jd / name
        p.write_bytes(raw if raw is not None else json.dumps(obj).encode())
        return p

    def test_valid_files_are_read(self):
        self.put("exit.json", self.GOOD_EXIT)
        self.put("sup.json", self.GOOD_SUP)
        self.assertEqual(jobsup.read_exit(self.jd)["code"], 0)
        self.assertEqual(jobsup.read_sup(self.jd), {"pid": 4242, "pgid": 4242, "started": "Fri Nov 28 10:00:00 2026"})

    def test_missing_symlinked_special_garbage_and_oversize_files_are_absent(self):
        self.assertIsNone(jobsup.read_exit(self.jd))
        target = self.put("elsewhere.json", self.GOOD_EXIT)
        os.symlink(target, self.jd / "exit.json")
        self.assertIsNone(jobsup.read_exit(self.jd))  # never through a symlink, even to a valid file
        os.unlink(self.jd / "exit.json")
        os.mkfifo(self.jd / "exit.json")
        self.assertIsNone(jobsup.read_exit(self.jd))  # and a FIFO neither blocks nor counts
        os.unlink(self.jd / "exit.json")
        (self.jd / "exit.json").mkdir()
        self.assertIsNone(jobsup.read_exit(self.jd))
        (self.jd / "exit.json").rmdir()
        for raw in (b"", b"{bad", b"[1]", b'"x"', b"\xff\xfe", b"null"):
            self.put("exit.json", None, raw)
            self.assertIsNone(jobsup.read_exit(self.jd), raw)
        self.put("exit.json", None, json.dumps({**self.GOOD_EXIT, "spawn_detail": "x" * jobsup.MAX_JSON_BYTES}).encode())
        self.assertIsNone(jobsup.read_exit(self.jd))  # over the size cap

    def test_a_file_that_is_not_ours_is_absent(self):
        self.put("exit.json", self.GOOD_EXIT)
        real = os.fstat
        def foreign(fd):
            st = real(fd)
            return SimpleNamespace(st_mode=st.st_mode, st_size=st.st_size, st_uid=os.getuid() + 1)
        with mock.patch.object(jobsup.os, "fstat", foreign):
            self.assertIsNone(jobsup.read_exit(self.jd))
        self.assertIsNotNone(jobsup.read_exit(self.jd))

    def test_content_is_validated_strictly(self):
        g = self.GOOD_EXIT
        bad = [
            {**g, "v": 2}, {**g, "code": True}, {**g, "code": -1}, {**g, "code": 256}, {**g, "code": "0"},
            {**g, "signal": 0}, {**g, "signal": 65}, {**g, "signal": True}, {**g, "timed_out": 1}, {**g, "cancelled": None},
            {**g, "finished": "now"}, {**g, "finished": True}, {**g, "finished": float("inf")}, {**g, "code": None, "signal": None},
            {**g, "spawn_error": 5}, {k: v for k, v in g.items() if k != "finished"},
        ]
        for d in bad:
            self.assertIsNone(jobsup.parse_exit(d), d)
        self.assertIsNotNone(jobsup.parse_exit({**g, "code": None, "signal": 15}))
        self.assertIsNotNone(jobsup.parse_exit({**g, "code": None, "signal": None, "spawn_error": "FileNotFoundError"}))
        s = self.GOOD_SUP
        for d in ({**s, "v": 0}, {**s, "pid": 1, "pgid": 1}, {**s, "pid": 0, "pgid": 0}, {**s, "pgid": 4243}, {**s, "pid": True, "pgid": True},
                  {**s, "pid": "4242"}, {**s, "started": 7}, {**s, "started": ""}, {**s, "started": "x" * 65}):
            self.assertIsNone(jobsup.parse_sup(d), d)
        self.assertIsNotNone(jobsup.parse_sup({**s, "started": None}))


class RunnerSupervised(support.TempHome, unittest.IsolatedAsyncioTestCase):
    """JobRunner on top of the supervisor, with a speak job whose CLI is the sleeping fake."""

    def setUp(self):
        super().setUp()
        self.store = jobs.JobStore(self.root)
        self.store.ensure_root()
        self.cli = lambda jd, p: sleep_cli(0.2, 0)
        self.live = []
        self.addCleanup(lambda: [self._kill(g) for g in self.live])

    @staticmethod
    def _kill(g):
        try:
            os.killpg(g, signal.SIGKILL)
        except OSError:
            pass

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    def make_runner(self, **kw):
        env = policy.child_env({"PATH": "/usr/bin:/bin", "HOME": str(self.home)}, self.base, self.root)
        args = dict(argv_builder=lambda jd, p: self.cli(jd, p), env=env, lock_dir=self.base, poll_s=0.1, grace_s=0.5)
        args.update(kw)
        return runner.JobRunner(self.store, lambda r: None, **args)

    def new_job(self):
        return self.store.create("speak", PARAMS.public(), "hello", {"pid": os.getpid(), "started": None}, time.time())

    async def start_job(self, r, token=None):
        rec = self.new_job()
        task = asyncio.create_task(r.run(rec, PARAMS, token or runner.CancelToken()))
        self.assertTrue(await until(lambda: (self.store.load(rec["id"]) or {}).get("child"), 10), "never spawned")
        child = self.store.load(rec["id"])["child"]
        self.live.append(child["pgid"])
        return rec, child, task

    async def test_child_record_points_at_a_detached_supervisor(self):
        self.cli = lambda jd, p: sleep_cli(2, 0, "--pidfile", str(jd / "cli.pid"))
        rec, child, task = await self.start_job(self.make_runner())
        stored = self.store.load(rec["id"])
        self.assertEqual(stored["v"], 2)
        self.assertEqual(set(child), {"pid", "pgid", "started", "sup", "deadline"})
        self.assertGreater(child["deadline"], time.time())   # the absolute deadline the supervisor enforces: an adopter re-uses it
        self.assertIs(child["sup"], True)
        self.assertEqual(child["pgid"], child["pid"])
        self.assertEqual(os.getpgid(child["pid"]), child["pid"])
        self.assertEqual(ppid_of(child["pid"]), 1)   # not our child although we started it
        self.assertEqual(child["started"], procid.ps_started(child["pid"]))
        self.assertTrue(await until((self.root / rec["id"] / "cli.pid").exists, 15))
        self.assertEqual(os.getpgid(int((self.root / rec["id"] / "cli.pid").read_text())), child["pgid"])  # the CLI is in the job group
        fin = await asyncio.wait_for(task, 20)
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "tts_failed"))  # exit 0 but no wav: still checked by the server
        self.assertEqual(fin["exit"], {"code": 0, "signal": None})
        self.assertTrue(group_gone(child["pgid"]))

    async def test_marker_file_cancels_without_a_server_request(self):
        self.cli = lambda jd, p: sleep_cli(60, 0)
        rec, child, task = await self.start_job(self.make_runner())
        (self.root / rec["id"] / "cancel").write_text("")  # what a later server will do for a job it does not own
        fin = await asyncio.wait_for(task, 20)
        self.assertEqual((fin["state"], fin["error"]), ("cancelled", None))
        self.assertEqual(fin["exit"]["signal"], int(signal.SIGTERM))
        self.assertTrue(group_gone(child["pgid"]))

    async def test_supervisor_enforces_the_deadline(self):
        self.cli = lambda jd, p: sleep_cli(60, 0, "--ignore-term")
        t0 = time.monotonic()
        rec, child, task = await self.start_job(self.make_runner(timeout_s=1.0))
        fin = await asyncio.wait_for(task, 20)
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "timeout"))
        self.assertEqual(fin["exit"], {"code": None, "signal": int(signal.SIGKILL)})
        self.assertLess(time.monotonic() - t0, 8)
        self.assertTrue(group_gone(child["pgid"]))

    async def test_server_backstop_stops_a_supervisor_that_does_not_enforce(self):
        self.cli = lambda jd, p: sleep_cli(60, 0, "--pidfile", str(jd / "cli.pid"))
        r = self.make_runner(timeout_s=0.8, supervisor=NODEADLINE, backstop_s=0.4)
        t0 = time.monotonic()
        rec, child, task = await self.start_job(r)
        fin = await asyncio.wait_for(task, 20)
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "timeout"))
        self.assertLess(time.monotonic() - t0, 10)
        self.assertTrue(group_gone(child["pgid"]))

    async def test_a_supervisor_that_dies_without_exit_json_fails_the_job_and_does_not_hang(self):
        self.cli = lambda jd, p: ["/bin/sh", "-c", "sleep 1; kill -9 $PPID; sleep 60"]   # kills the supervisor; the sleep is left behind
        t0 = time.monotonic()
        rec, child, task = await self.start_job(self.make_runner())
        fin = await asyncio.wait_for(task, 20)
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "internal"))
        self.assertIn("supervisor", fin["error"]["detail"])
        self.assertLess(time.monotonic() - t0, 10)
        self.assertFalse(group_gone(child["pgid"]))  # item B: a dead supervisor proves nothing, so its group is not signalled

    async def test_supervisor_that_cannot_start_fails_the_job(self):
        r = self.make_runner(supervisor=self.home / "missing_supervisor.py")
        fin = await asyncio.wait_for(r.run(self.new_job(), PARAMS, runner.CancelToken()), 20)
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "internal"))
        self.assertIsNone(fin["child"])

    async def test_a_planted_symlink_named_exit_json_is_replaced_not_followed(self):
        self.cli = lambda jd, p: sleep_cli(1.0, 0)
        target = self.home / "victim.txt"
        target.write_text("keep")
        rec, child, task = await self.start_job(self.make_runner())
        os.symlink(target, self.root / rec["id"] / "exit.json")
        fin = await asyncio.wait_for(task, 20)   # the supervisor's os.replace swaps the link itself; the job ends from its real exit info
        self.assertEqual((fin["state"], fin["error"]["code"], fin["exit"]), ("failed", "tts_failed", {"code": 0, "signal": None}))
        self.assertEqual(target.read_text(), "keep")

    async def test_error_detail_comes_from_the_end_of_the_log_and_is_sanitized(self):
        self.cli = lambda jd, p: [sys.executable, "-c", "import sys; sys.stderr.write('A'*5000 + '\\x1b[31mred\\x1b[0m\\x07 the end'); sys.exit(1)"]
        fin = await asyncio.wait_for(self.make_runner().run(self.new_job(), PARAMS, runner.CancelToken()), 20)
        self.assertEqual(fin["error"]["code"], "tts_failed")
        self.assertTrue(fin["error"]["detail"].endswith("the end"))
        self.assertNotRegex(fin["error"]["detail"], r"[\x00-\x08\x0b-\x1f\x7f]")
        self.assertLessEqual(len(fin["error"]["detail"]), jobs.MAX_DETAIL)

    async def test_tool_missing_is_reported_from_the_supervisor(self):
        self.cli = lambda jd, p: ["/nonexistent/uv", "run"]
        fin = await asyncio.wait_for(self.make_runner().run(self.new_job(), PARAMS, runner.CancelToken()), 20)
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "tool_missing"))


    async def test_late_supervisor_is_told_to_stand_down_and_runs_no_cli(self):
        self.cli = lambda jd, p: [sys.executable, "-c", "open('ran','w')"]
        r = self.make_runner(supervisor=SLOWSUP)
        rec = self.new_job()
        with mock.patch.object(runner, "SUP_START_WAIT_S", 0.5):
            fin = await asyncio.wait_for(r.run(rec, PARAMS, runner.CancelToken()), 20)
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "internal"))
        self.assertIsNone(fin["child"])
        jd = self.root / rec["id"]
        self.assertTrue((jd / "cancel").exists())
        self.assertTrue(await until(lambda: jobsup.read_exit(jd) is not None, 15), "the late supervisor never stood down")
        self.assertTrue(jobsup.read_exit(jd)["cancelled"])
        sup = jobsup.read_sup(jd)
        self.live.append(sup["pgid"])
        self.assertTrue(await until(lambda: group_gone(sup["pgid"]), 15))
        self.assertFalse((jd / "ran").exists())

    async def test_unprovable_start_time_fails_the_spawn_and_cancels(self):
        self.cli = lambda jd, p: sleep_cli(30, 0, "--pidfile", str(jd / "cli.pid"))
        r = self.make_runner()
        rec = self.new_job()
        with mock.patch.object(runner, "ps_started", return_value=None):
            fin = await asyncio.wait_for(r.run(rec, PARAMS, runner.CancelToken()), 20)
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "internal"))
        self.assertIsNone(fin["child"])
        jd = self.root / rec["id"]
        self.assertTrue((jd / "cancel").exists())
        sup = jobsup.read_sup(jd)
        self.live.append(sup["pgid"])
        self.assertTrue(await until(lambda: group_gone(sup["pgid"]), 15), "the unrecorded supervisor kept running")


class Identity(support.TempHome, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    async def test_nothing_is_signalled_without_a_provable_supervisor(self):
        p = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
        try:
            started = procid.ps_started(p.pid)
            self.assertTrue(procid.identity_matches(p.pid, started, p.pid))
            self.assertFalse(procid.identity_matches(p.pid, None, p.pid))        # unknown start time proves nothing
            self.assertFalse(procid.identity_matches(p.pid, "", p.pid))
            self.assertFalse(procid.identity_matches(p.pid, "Thu Jan  1 00:00:00 1970", p.pid))
            self.assertFalse(procid.identity_matches(p.pid, started, p.pid + 1))  # pgid != pid
            self.assertFalse(procid.identity_matches(1, started, 1))
            for bad in (runner.Sup(p.pid, p.pid, None), runner.Sup(p.pid, p.pid, "Thu Jan  1 00:00:00 1970")):
                self.assertFalse(await runner.kill_supervised(bad, 0.2))
                self.assertIsNone(p.poll())   # neither SIGTERM nor a group SIGKILL
            self.assertTrue(await runner.kill_supervised(runner.Sup(p.pid, p.pid, started), 0.2))
            self.assertTrue(await until(lambda: p.poll() is not None, 15))
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()


# SIGTERM counter: the CLI records every SIGTERM it receives, then lingers so a second one would still be counted
COUNTING_CLI = ("import signal, time, sys\n"
                "def h(*_):\n"
                "    open('terms','a').write('T'); global go; go = True\n"
                "go = False\n"
                "signal.signal(signal.SIGTERM, h)\n"
                "open('ready','w').write('1')\n"
                "while not go: time.sleep(0.05)\n"
                "time.sleep(1.0)\n")


class RestartReap(support.TempHome, unittest.IsolatedAsyncioTestCase):
    """What a NEW server does to a supervised job of a dead owner: one SIGTERM to the supervisor, none to the group."""

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    async def start_orphan(self, extra_arg=None):
        store = jobs.JobStore(self.root)
        store.ensure_root()
        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        rec = store.create("speak", PARAMS.public(), "hello", {"pid": dead.pid, "started": "x"}, time.time())
        jd = self.root / rec["id"]
        log = os.open(jd / "stderr.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        cli = [sys.executable, "-c", COUNTING_CLI] + ([extra_arg(jd)] if extra_arg else [])
        subprocess.Popen([sys.executable, "-I", str(support.PKG / "jobsup.py"), str(jd), repr(time.time() + 600), "--grace", "3", "--", *cli],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log, start_new_session=True, cwd=jd).wait(10)
        os.close(log)
        self.assertTrue(await until(lambda: jobsup.read_sup(jd) is not None and (jd / "ready").exists(), 15))
        sup = jobsup.read_sup(jd)
        self.addCleanup(lambda: [os.killpg(sup["pgid"], signal.SIGKILL)] if not group_gone(sup["pgid"]) else None)
        return store, rec, jd, sup

    async def test_reap_orphan_child_sends_the_cli_one_sigterm(self):
        store, rec, jd, sup = await self.start_orphan()
        full = {**rec, "state": "running", "began": time.time(),
                "child": {"pid": sup["pid"], "pgid": sup["pgid"], "started": procid.ps_started(sup["pid"]), "sup": True}}
        self.assertTrue(await runner.reap_orphan_child({**full, "owner": {"pid": 1, "started": "x"}}, 3.0))
        self.assertTrue(group_gone(sup["pgid"]))
        self.assertEqual((jd / "terms").read_text(), "T")   # kill_group would have made it "TT"
        self.assertTrue(jobsup.read_exit(jd)["cancelled"])

    async def test_reap_unrecorded_child_signals_only_the_supervisor(self):
        store, rec, jd, sup = await self.start_orphan(extra_arg=lambda jd: str(jd / "out.wav"))
        rec = {**rec, "owner": {"pid": 1, "started": "x"}, "child": None, "began": time.time() - 30}
        self.assertEqual(await runner.reap_unrecorded_child(rec, jd, 3.0), 1)
        self.assertTrue(group_gone(sup["pgid"]))
        self.assertEqual((jd / "terms").read_text(), "T")

    def test_supervisor_command_lines_are_recognised(self):
        self.assertTrue(runner._is_supervisor_cmd("/venv/bin/python -I /x/narrate-mcp/jobsup.py /jobs/j_1 123 --grace 5 -- uv run"))
        self.assertTrue(runner._is_supervisor_cmd("/My Apps/v 1/bin/python -I /My Repo/narrate-mcp/jobsup.py /jobs/j_1 123 -- uv run"))
        self.assertFalse(runner._is_supervisor_cmd("/venv/bin/python /x/speak.py /jobs/j_1/out.wav"))
        self.assertFalse(runner._is_supervisor_cmd("/bin/sh -c echo jobsup.py"))
        self.assertFalse(runner._is_supervisor_cmd("/bin/sh -c /x/narrate-mcp/jobsup.py"))


class OrphansWithSupervisor(support.TempHome, unittest.IsolatedAsyncioTestCase):
    """v2 records (child.sup) of a dead owner whose supervisor lives are adopted, not killed (T-015b); v1 records (kill-and-fail) are covered in test_server."""

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    async def test_orphaned_supervised_job_is_adopted_not_killed(self):
        store = jobs.JobStore(self.root)
        store.ensure_root()
        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        rec = store.create("speak", PARAMS.public(), "hello", {"pid": dead.pid, "started": "x"}, time.time())
        jd = self.root / rec["id"]
        log = os.open(jd / "stderr.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        launcher = subprocess.Popen([sys.executable, "-I", str(support.PKG / "jobsup.py"), str(jd), repr(time.time() + 600), "--",
                                     *sleep_cli(60, 0, "--pidfile", str(jd / "cli.pid"))],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log, start_new_session=True, cwd=jd)
        os.close(log)
        launcher.wait(10)
        self.assertTrue(await until(lambda: jobsup.read_sup(jd) is not None, 15))
        sup = jobsup.read_sup(jd)
        try:
            self.assertTrue(await until((jd / "cli.pid").exists, 15))
            cli = int((jd / "cli.pid").read_text())
            store.save({**rec, "state": "running", "began": time.time(),
                        "child": {"pid": sup["pid"], "pgid": sup["pgid"], "started": procid.ps_started(sup["pid"]), "sup": True}})
            svc = self.make_service()
            await svc.start()
            try:
                self.assertIn(rec["id"], svc._adopted)
                await asyncio.sleep(0.5)
                self.assertTrue(pid_alive(cli) and not group_gone(sup["pgid"]), "an adoptable job was killed")
                self.assertEqual(store.load(rec["id"])["state"], "running")
                r = await svc.job_cancel(rec["id"])   # and it is ours to stop now
                self.assertEqual(r.structured_content["job"]["state"], "cancelled")
                self.assertTrue(await until(lambda: not pid_alive(cli) and group_gone(sup["pgid"]), 15))
            finally:
                await svc.shutdown()
        finally:
            try:
                os.killpg(sup["pgid"], signal.SIGKILL)
            except OSError:
                pass


if __name__ == "__main__":
    unittest.main()
