"""cli.CliRunner against a fake explainer.py: environment, argv, stdin, timeout and kill, output caps, typed errors, concurrency. Zero GPU."""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

import support  # noqa: F401  (sys.path)
import cli
import policy
from support import pid_alive, until

FAKE = Path(__file__).resolve().parent / "fake_explainer.py"


class CliCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nm")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.skill = self.root / "skill"
        self.skill.mkdir()
        shutil.copy(FAKE, self.skill / "explainer.py")
        self.scratch = self.root / "scratch"
        self.environ = {"PATH": os.environ["PATH"], "HOME": str(self.root), "GITHUB_TOKEN": "t", "PYTHONPATH": "/evil", "NARRATE_EVENTS": "1",
                        "NARRATE_FEATURES": "svg", "EXPLAINER_PRONOUNCE_FILE": "/p.json", "NARRATE_LOCK_HELD": "9"}
        self.runner = cli.CliRunner(skill_dir=self.skill, environ=self.environ, lock_dir=self.root / "locks", scratch_base=self.scratch, grace_s=0.5)
        self.runner.preflight()

    def scratch_entries(self):
        return list(self.scratch.iterdir())


class Basics(CliCase):
    async def test_argv_stdin_env_and_cleanup(self):
        r = await self.runner.explainer("ok", "--read-stdin", "--json", positionals=["/p/x", "-rf", "--evil"], stdin=b"hello")
        self.assertTrue(r.ok)
        out = json.loads(r.stdout)
        self.assertEqual(out["argv"][:2], ["--events-file", out["argv"][1]])
        self.assertEqual(out["argv"][2:], ["--read-stdin", "--json", "--", "/p/x", "-rf", "--evil"])  # input only after `--`
        self.assertEqual(out["stdin_len"], 5)
        self.assertEqual(self.scratch_entries(), [])  # the private per-call directory is gone

    async def test_environment_is_the_allowlist(self):
        r = await self.runner.explainer("env")
        out = json.loads(r.stdout)
        env = out["env"]
        for gone in ("GITHUB_TOKEN", "PYTHONPATH", "NARRATE_EVENTS", "NARRATE_LOCK_HELD"):
            self.assertNotIn(gone, env)
        self.assertEqual((env["NARRATE_FEATURES"], env["EXPLAINER_PRONOUNCE_FILE"]), ("svg", "/p.json"))
        self.assertEqual(env["NARRATE_LOCK_DIR"], str(self.root / "locks"))
        self.assertTrue(env["TMPDIR"].startswith(str(self.scratch)))
        self.assertTrue(out["pgid_is_own"])
        self.assertEqual(out["cwd"], str(self.skill))
        self.assertTrue(out["events"].startswith(str(self.scratch)))
        self.assertEqual(self.scratch.stat().st_mode & 0o777, 0o700)

    async def test_typed_error_from_the_events_file_and_sanitized_text(self):
        r = await self.runner.explainer("fail")
        self.assertEqual((r.code, r.error_code, r.ok), (1, "script_invalid", False))
        self.assertNotIn("\x1b", r.error_msg + r.stderr_tail)
        self.assertNotIn("\x07", r.error_msg)
        self.assertIn("boom", r.stderr_tail)

    async def test_garbage_in_the_events_file_is_skipped(self):
        r = await self.runner.explainer("garbage-events")
        self.assertEqual((r.code, r.error_code), (1, "not_found"))

    async def test_stderr_is_a_short_sanitized_tail(self):
        r = await self.runner.explainer("stderr")
        self.assertLessEqual(len(r.stderr_tail), cli.STDERR_TAIL)
        self.assertTrue(r.stderr_tail.endswith("the end"))
        self.assertNotIn("\x1b", r.stderr_tail)

    async def test_missing_interpreter_or_skill(self):
        runner = cli.CliRunner(skill_dir=self.skill, environ=self.environ, lock_dir=self.root, scratch_base=self.scratch, python="/nonexistent/python")
        r = await runner.explainer("ok")
        self.assertEqual((r.code, r.error_code), (None, "tool_missing"))
        r = await self.runner.tsx("visual-docs")  # no node_modules in the fake skill dir
        self.assertEqual(r.error_code, "tool_missing")


class Killing(CliCase):
    async def test_timeout_kills_the_whole_group_sigterm_first(self):
        t0 = time.monotonic()
        r = await self.runner.explainer("hang", timeout=1.0)
        self.assertTrue(r.timed_out)
        self.assertIsNone(r.code)
        self.assertLess(time.monotonic() - t0, 10)

    async def test_hang_group_is_dead_after_timeout(self):
        pids = {}

        async def run():
            return await self.runner.explainer("hang", timeout=1.5)

        task = asyncio.create_task(run())
        await until(lambda: any(self.scratch.glob("c-*/tmp/gc.pid")), timeout=5)
        pids = {p.stem: int((p).read_text()) for p in self.scratch.glob("c-*/tmp/*.pid")}
        r = await task
        self.assertTrue(r.timed_out)
        self.assertTrue(await until(lambda: not pid_alive(pids["gc"]) and not pid_alive(pids["self"]), timeout=15), pids)

    async def test_sigterm_reaches_the_cli_which_reports_interrupted(self):
        r = await self.runner.explainer("term", timeout=1.0)
        self.assertTrue(r.timed_out)
        self.assertEqual(r.error_code, "interrupted")  # the CLI got SIGTERM first and wrote its events before exiting

    async def test_oversized_stdout_stops_the_process(self):
        t0 = time.monotonic()
        r = await self.runner.explainer("flood", timeout=20)
        self.assertTrue(r.truncated)
        self.assertFalse(r.ok)
        self.assertLessEqual(len(r.stdout), cli.MAX_STDOUT)
        self.assertLess(time.monotonic() - t0, 15)

    async def test_cancellation_kills_the_group(self):
        task = asyncio.create_task(self.runner.explainer("hang", timeout=60))
        await until(lambda: any(self.scratch.glob("c-*/tmp/gc.pid")), timeout=5)
        pid = int(next(self.scratch.glob("c-*/tmp/gc.pid")).read_text())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(await until(lambda: not pid_alive(pid), timeout=15))
        self.assertEqual(self.scratch_entries(), [])

    async def test_shutdown_kills_inflight_groups_and_cleans_scratch(self):
        t1 = asyncio.create_task(self.runner.explainer("hang", timeout=60))
        t2 = asyncio.create_task(self.runner.explainer("hang", timeout=60))
        await until(lambda: len(list(self.scratch.glob("c-*/tmp/gc.pid"))) == 2, timeout=5)
        pids = [int(p.read_text()) for p in self.scratch.glob("c-*/tmp/*.pid")]
        await self.runner.shutdown()
        self.assertTrue(await until(lambda: all(not pid_alive(p) for p in pids), timeout=5), pids)
        self.assertEqual(self.scratch_entries(), [])
        await asyncio.gather(t1, t2, return_exceptions=True)


class Concurrency(CliCase):
    async def test_at_most_two_at_once(self):
        results = await asyncio.gather(*[self.runner.explainer("stamp", timeout=20) for _ in range(5)])
        spans = [json.loads(r.stdout) for r in results]
        for t0, _ in spans:  # how many calls are running at the moment each one starts
            self.assertLessEqual(sum(1 for a, b in spans if a <= t0 < b), 2, spans)
        self.assertGreaterEqual(max(b for _, b in spans) - min(a for a, _ in spans), 1.4)  # three rounds of 0.5 s


class ParseEvents(unittest.TestCase):
    def test_last_error_wins_and_junk_is_skipped(self):
        text = '\n'.join(['junk', json.dumps({"ev": "error", "code": "usage", "msg": "a"}), json.dumps({"ev": "warning", "code": "x"}),
                          json.dumps({"ev": "error", "code": "not_found", "msg": "b"}), '{"ev": "error", "code": 5}', '[]'])
        self.assertEqual(cli.parse_events(text), ("not_found", "b"))
        self.assertEqual(cli.parse_events(""), (None, None))


class ExplainerArgv(unittest.TestCase):
    def test_shape(self):
        argv = policy.explainer_argv("/py", Path("/s"), "check", "--json", positionals=["/w", "a"], events_file="/e")
        self.assertEqual(argv, ["/py", "/s/explainer.py", "check", "--events-file", "/e", "--json", "--", "/w", "a"])
        self.assertEqual(policy.explainer_argv("/py", Path("/s"), "features", "--json"), ["/py", "/s/explainer.py", "features", "--json"])


if __name__ == "__main__":
    unittest.main()
