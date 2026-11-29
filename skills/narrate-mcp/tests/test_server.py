"""In-process MCP client tests: the real SDK, the real server module, the fake CLI. No GPU."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

from mcp import Client

import support
import jobs
import policy
import procid
import runner
import server
from support import Modes, until, pid_alive

TEXT = "Hello there."


def sc(result):
    return result.structured_content


class ServerCase(support.TempHome, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.svc = self.make_service()
        self.srv = server.create_server(self.svc)

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # debug mode logs every subprocess; not useful here

    async def start(self, c, text=TEXT, **params):
        r = await c.call_tool("job_start", {"kind": "speak", "params": {"text": text, **params}})
        return r

    async def wait_state(self, c, jid, states, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r = await c.call_tool("job_status", {"id": jid, "wait_s": 2})
            if sc(r)["job"]["state"] in states:
                return r
        self.fail(f"{jid} never reached {states}")

    def store(self):
        return jobs.JobStore(self.root)


class Basics(ServerCase):
    async def test_tools_are_advertised_strictly(self):
        async with Client(self.srv) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
        self.assertEqual(set(tools), {"job_start", "job_status", "job_cancel", "jobs_list"})
        for t in tools.values():
            self.assertEqual(set(t.output_schema["properties"]), {"ok", "job", "jobs", "error"})
        start = tools["job_start"].input_schema
        self.assertEqual(start["properties"]["kind"]["const"], "speak")
        self.assertFalse(start["properties"]["params"]["additionalProperties"])
        self.assertEqual(set(start["properties"]["params"]["properties"]), {"text", "voice", "speed", "lang"})
        self.assertEqual(start["properties"]["params"]["properties"]["lang"]["enum"], ["en"])
        self.assertEqual(start["required"], ["kind", "params"])
        self.assertEqual(tools["job_status"].input_schema["required"], ["id"])
        self.assertEqual(tools["job_cancel"].input_schema["required"], ["id"])
        speed = start["properties"]["params"]["properties"]["speed"]
        self.assertEqual((speed["minimum"], speed["maximum"]), (policy.SPEED_MIN, policy.SPEED_MAX))
        self.assertNotIn("model", json.dumps(start))
        self.assertTrue(tools["jobs_list"].annotations.read_only_hint)
        self.assertTrue(tools["job_status"].annotations.read_only_hint)
        self.assertTrue(tools["job_cancel"].annotations.idempotent_hint)
        self.assertFalse(tools["job_cancel"].annotations.destructive_hint)
        self.assertEqual(tools["job_status"].input_schema["properties"]["wait_s"]["maximum"], 25)

    async def test_start_poll_succeed_with_resource_link(self):
        async with Client(self.srv) as c:
            r = await self.start(c, voice="am_adam", speed=1.1)
            self.assertFalse(r.is_error)
            job = sc(r)["job"]
            self.assertEqual((job["state"], job["kind"]), ("queued", "speak"))
            self.assertIn("job_status", r.content[0].text)
            self.assertEqual(len(r.content), 1)  # no link before there is a file
            self.assertEqual(job["params"], {"voice": "am_adam", "speed": 1.1, "lang": "en", "chars": len(TEXT)})
            self.assertNotIn(TEXT, json.dumps(sc(r)))
            t0 = time.monotonic()
            r = await c.call_tool("job_status", {"id": job["id"], "wait_s": 25})
            self.assertLess(time.monotonic() - t0, 20)  # returned on a change, not after 25 s
            r = await self.wait_state(c, job["id"], {"succeeded", "failed"})
        self.assertEqual(sc(r)["job"]["state"], "succeeded", sc(r))
        text, link = r.content
        self.assertIn("succeeded", text.text)
        wav = self.root / job["id"] / "out.wav"
        self.assertIn(str(wav), text.text)
        self.assertEqual((link.type, link.name, link.mime_type), ("resource_link", "out.wav", "audio/wav"))
        self.assertEqual(link.uri, wav.as_uri())
        self.assertEqual(sc(r)["job"]["artifacts"][0]["path"], str(wav))
        self.assertEqual((self.root / job["id"] / "stdin.txt").read_text(), TEXT)
        rec = json.loads((self.root / job["id"] / "job.json").read_text())
        self.assertEqual(rec["owner"]["pid"], os.getpid())
        self.assertNotIn(TEXT, json.dumps(rec))

    async def test_long_poll_waits_then_times_out(self):
        self.modes.mode = "slow"
        async with Client(self.srv) as c:
            jid = sc(await self.start(c))["job"]["id"]
            await self.wait_state(c, jid, {"running"})
            t0 = time.monotonic()
            r = await c.call_tool("job_status", {"id": jid, "wait_s": 2})
            dt = time.monotonic() - t0
        self.assertGreaterEqual(dt, 1.8)
        self.assertLess(dt, 5)
        self.assertEqual(sc(r)["job"]["state"], "running")

    async def test_bad_input_is_a_domain_error(self):
        async with Client(self.srv) as c:
            cases = [
                ("job_start", {"kind": "render", "params": {"text": "x"}}),
                ("job_start", {"kind": "speak", "params": {"text": "x", "voice": "nope"}}),
                ("job_start", {"kind": "speak", "params": {"text": "x", "out": "/tmp/x"}}),
                ("job_start", {"kind": "speak", "params": {"text": "x", "lang": "ar"}}),
                ("job_start", {"kind": "speak", "params": {"text": ""}}),
                ("job_start", {"kind": "speak", "params": "text"}),
                ("job_status", {"id": "zz"}),
                ("job_status", {"id": "../../etc/passwd"}),
                ("job_status", {"id": "j_0123456789abcdef", "wait_s": 26}),
                ("job_status", {"id": "j_0123456789abcdef", "wait_s": -1}),
                ("job_status", {"id": "j_0123456789abcdef", "wait_s": "5"}),
                ("job_cancel", {"id": "j_0123456789ABCDEF"}),
                ("jobs_list", {"limit": 0}),
                ("jobs_list", {"limit": 51}),
            ]
            for name, args in cases:
                r = await c.call_tool(name, args)
                self.assertTrue(r.is_error, (name, args))
                self.assertEqual(sc(r)["error"]["code"], "invalid_params", (name, args, sc(r)))
                self.assertFalse(sc(r)["ok"])
            for name in ("job_status", "job_cancel"):
                r = await c.call_tool(name, {"id": "j_0123456789abcdef"})
                self.assertTrue(r.is_error)
                self.assertEqual(sc(r)["error"]["code"], "not_found")
        self.assertEqual(self.store().list(), [])  # nothing was created by the rejected calls

    async def test_missing_and_unknown_arguments_are_envelope_errors(self):
        async with Client(self.srv) as c:
            cases = [
                ("job_start", {}), ("job_start", {"kind": "speak"}), ("job_start", {"params": {"text": "x"}}),
                ("job_start", {"kind": None, "params": None}),
                ("job_status", {}), ("job_cancel", {}), ("job_status", {"wait_s": 3}),
                ("job_start", {"kind": "speak", "params": {"text": "x"}, "out": "/tmp/x"}),
                ("job_status", {"id": "j_0123456789abcdef", "events": True}),
                ("job_cancel", {"id": "j_0123456789abcdef", "force": True}),
                ("jobs_list", {"limit": 5, "all": True}),
            ]
            for name, args in cases:
                r = await c.call_tool(name, args)
                self.assertTrue(r.is_error, (name, args))
                self.assertEqual(sc(r)["error"]["code"], "invalid_params", (name, args, r.content))
                self.assertFalse(sc(r)["ok"])
                self.assertTrue(r.content[0].text.startswith("Error [invalid_params]"), r.content[0].text)
        self.assertEqual(self.store().list(), [])

    async def test_tool_missing_without_uv_or_speak(self):
        svc = server.Service(root=self.root, lock_dir=self.base, home=self.home, environ={"HOME": str(self.home)}, speak_dir=None, uv=None, voices=["af_heart"])
        async with Client(server.create_server(svc)) as c:
            r = await self.start(c)
        self.assertEqual(sc(r)["error"]["code"], "tool_missing")


class Queueing(ServerCase):
    async def test_fifth_job_is_queue_full_and_cancel_flow(self):
        self.modes.mode = "slow"
        async with Client(self.srv) as c:
            ids = [sc(await self.start(c, text=f"job {i}"))["job"]["id"] for i in range(4)]
            r = await self.start(c, text="fifth")
            self.assertTrue(r.is_error)
            self.assertEqual(sc(r)["error"]["code"], "queue_full")
            self.assertEqual(len(self.store().list()), 4)
            await self.wait_state(c, ids[0], {"running"})
            # cancel a queued job: immediate, never runs
            r = await c.call_tool("job_cancel", {"id": ids[1]})
            self.assertEqual(sc(r)["job"]["state"], "cancelled")
            self.assertFalse(r.is_error)
            # idempotent
            r = await c.call_tool("job_cancel", {"id": ids[1]})
            self.assertEqual((r.is_error, sc(r)["job"]["state"]), (False, "cancelled"))
            # a slot is free again
            r = await self.start(c, text="sixth")
            self.assertFalse(r.is_error)
            ids.append(sc(r)["job"]["id"])
            # cancel the running one: process group stopped, next job starts
            pid = self.store().load(ids[0])["child"]["pid"]
            r = await c.call_tool("job_cancel", {"id": ids[0]})
            self.assertEqual(sc(r)["job"]["state"], "cancelled", sc(r))
            self.assertFalse(pid_alive(pid))
            await self.wait_state(c, ids[2], {"running"})
            self.assertEqual(self.store().load(ids[1])["state"], "cancelled")
            self.assertFalse((self.root / ids[1] / "stderr.log").exists())  # the cancelled queued job was never spawned
            # finished jobs cannot be cancelled
            self.modes.mode = "ok"
            for jid in ids[2:]:
                await c.call_tool("job_cancel", {"id": jid})
            r = await c.call_tool("job_cancel", {"id": ids[0]})
            self.assertEqual(sc(r)["job"]["state"], "cancelled")

    async def test_cancel_finished_job_is_not_cancellable(self):
        async with Client(self.srv) as c:
            jid = sc(await self.start(c))["job"]["id"]
            await self.wait_state(c, jid, {"succeeded"})
            r = await c.call_tool("job_cancel", {"id": jid})
        self.assertTrue(r.is_error)
        self.assertEqual(sc(r)["error"]["code"], "not_cancellable")

    async def test_jobs_run_one_at_a_time_in_fifo_order(self):
        self.modes.hold = 0.5
        async with Client(self.srv) as c:
            ids = [sc(await self.start(c, text=f"n{i}"))["job"]["id"] for i in range(3)]
            for jid in ids:
                await self.wait_state(c, jid, {"succeeded"})
        began = [self.store().load(j)["began"] for j in ids]
        ended = [self.store().load(j)["updated"] for j in ids]
        self.assertEqual(began, sorted(began))
        self.assertLessEqual(ended[0], began[1])
        self.assertLessEqual(ended[1], began[2])

    async def test_failures_surface_as_job_state_not_errors(self):
        self.modes.mode = "exit1"
        async with Client(self.srv) as c:
            jid = sc(await self.start(c))["job"]["id"]
            r = await self.wait_state(c, jid, {"failed"})
        self.assertFalse(r.is_error)  # the call worked; the job failed
        self.assertEqual(sc(r)["job"]["error"]["code"], "tts_failed")
        self.assertIn("Detail (untrusted tool output)", r.content[0].text)
        self.assertEqual(len(r.content), 1)

    async def test_withheld_artifact_after_tampering(self):
        async with Client(self.srv) as c:
            jid = sc(await self.start(c))["job"]["id"]
            await self.wait_state(c, jid, {"succeeded"})
            wav = self.root / jid / "out.wav"
            wav.unlink()
            os.symlink(self.home / "elsewhere.wav", wav)
            r = await c.call_tool("job_status", {"id": jid})
            lst = await c.call_tool("jobs_list", {})
        self.assertTrue(r.is_error)
        self.assertEqual(sc(r)["error"]["code"], "internal")
        self.assertEqual([a for j in sc(lst)["jobs"] for a in j["artifacts"]], [])


class Progress(ServerCase):
    async def test_progress_notifications_with_token(self):
        self.modes.hold = 1.0
        events = []

        async def cb(progress, total, message):
            events.append((progress, total, message))

        async with Client(self.srv) as c:
            jid = sc(await self.start(c))["job"]["id"]
            for _ in range(8):
                r = await c.call_tool("job_status", {"id": jid, "wait_s": 5}, progress_callback=cb)
                if sc(r)["job"]["state"] == "succeeded":
                    break
            quiet = await c.call_tool("job_status", {"id": jid, "wait_s": 1})  # no token: no notifications (and no error)
        self.assertEqual(sc(r)["job"]["state"], "succeeded")
        self.assertTrue(events)
        self.assertTrue(all(t == 4 for _, t, _ in events))
        self.assertEqual(events[-1][0], 4)
        self.assertTrue(all(isinstance(m, str) and jid in m for _, _, m in events))
        steps = [p for p, _, _ in events]
        self.assertEqual(steps, sorted(steps))  # never goes backwards
        self.assertFalse(quiet.is_error)


class MultiServer(ServerCase):
    def dead_pid(self):
        p = subprocess.Popen(["/usr/bin/true"])
        p.wait()
        return p.pid

    def plant(self, state, owner, **kw):
        s = self.store()
        s.ensure_root()
        rec = s.create("speak", {"voice": "af_heart", "speed": 1.0, "lang": "en", "chars": 3}, "abc", owner, time.time())
        rec = {**rec, "state": state, **kw}
        s.save(rec)
        return rec["id"]

    async def test_dead_owner_is_server_restarted(self):
        owner = {"pid": self.dead_pid(), "started": "Thu Jan  1 00:00:00 1970"}
        a = self.plant("queued", owner)
        b = self.plant("running", owner)
        async with Client(self.srv) as c:  # start() reaps what is already there
            self.assertEqual(self.store().load(a)["error"]["code"], "server_restarted")
            self.assertEqual(self.store().load(a)["state"], "failed")
            r = await c.call_tool("job_status", {"id": b})
            late = self.plant("waiting_lock", owner)  # an owner that dies while we run: found lazily
            r2 = await c.call_tool("job_status", {"id": late})
        self.assertEqual((sc(r)["job"]["state"], sc(r)["job"]["error"]["code"]), ("failed", "server_restarted"))
        self.assertEqual(sc(r2)["job"]["error"]["code"], "server_restarted")
        self.assertIsNone(sc(r2)["job"]["hint"])

    async def test_reused_pid_owner_is_dead(self):
        owner = {"pid": os.getpid(), "started": "Thu Jan  1 00:00:00 1970"}  # our pid, but not our start time
        jid = self.plant("running", owner)
        async with Client(self.srv) as c:
            r = await c.call_tool("job_status", {"id": jid})
        self.assertEqual(sc(r)["job"]["error"]["code"], "server_restarted")

    async def test_orphan_child_is_killed_only_if_it_is_the_same_process(self):
        child = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
        try:
            owner = {"pid": self.dead_pid(), "started": "x"}
            jid = self.plant("running", owner, child={"pid": child.pid, "pgid": child.pid, "started": procid.ps_started(child.pid)})
            async with Client(self.srv):
                pass
            self.assertTrue(await until(lambda: child.poll() is not None, 15))
            self.assertEqual(self.store().load(jid)["error"]["code"], "server_restarted")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    async def test_another_live_servers_job_is_untouched(self):
        other = subprocess.Popen(["/bin/sleep", "300"])  # stands in for a second live server
        victim = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
        try:
            owner = {"pid": other.pid, "started": procid.ps_started(other.pid)}
            jid = self.plant("running", owner, child={"pid": victim.pid, "pgid": victim.pid, "started": procid.ps_started(victim.pid)})
            qid = self.plant("queued", owner)
            before = (self.root / jid / "job.json").read_bytes()
            async with Client(self.srv) as c:
                r = await c.call_tool("job_status", {"id": jid, "wait_s": 1})
                self.assertEqual(sc(r)["job"]["state"], "running")
                r = await c.call_tool("job_cancel", {"id": jid})   # a record of a server older than the supervisor: nothing to stop it with
                self.assertTrue(r.is_error)
                self.assertEqual(sc(r)["error"]["code"], "not_cancellable")
                self.assertIn(str(other.pid), sc(r)["error"]["message"])
                lst = await c.call_tool("jobs_list", {})
            self.assertEqual({j["id"] for j in sc(lst)["jobs"]}, {jid, qid})  # visible, read-only
            self.assertEqual((self.root / jid / "job.json").read_bytes(), before)
            self.assertIsNone(victim.poll())  # its child was not signalled
            self.assertFalse((self.root / jid / "cancel").exists())
            async with Client(self.srv) as c:   # a queued job of a live server can be cancelled from here: its record is all there is
                r = await c.call_tool("job_cancel", {"id": qid})
                self.assertFalse(r.is_error, sc(r))
                self.assertEqual(sc(r)["job"]["state"], "cancelled")
            self.assertEqual(self.store().load(qid)["state"], "cancelled")
            self.assertIsNone(other.poll())
        finally:
            for p in (other, victim):
                p.kill()
                p.wait()


class Shutdown(ServerCase):
    async def test_closing_the_client_stops_the_running_job_and_the_queue(self):
        """With NARRATE_MCP_DETACH=0 (kill-on-close); the default leaves the running job to its supervisor (test_adopt)."""
        self.modes.mode = "slow"
        self.svc = self.make_service(self.modes, environ={"PATH": "/usr/bin:/bin", "HOME": str(self.home), "NARRATE_MCP_DETACH": "0"})
        self.srv = server.create_server(self.svc)
        async with Client(self.srv) as c:
            a = sc(await self.start(c, text="a"))["job"]["id"]
            b = sc(await self.start(c, text="b"))["job"]["id"]
            await self.wait_state(c, a, {"running"})
            pid = self.store().load(a)["child"]["pid"]
        ra, rb = self.store().load(a), self.store().load(b)
        self.assertEqual((ra["state"], ra["error"]["code"]), ("cancelled", "interrupted"))
        self.assertEqual((rb["state"], rb["error"]["code"]), ("cancelled", "interrupted"))
        self.assertFalse(pid_alive(pid))


class Conditions(ServerCase):
    async def test_no_condition_is_left_behind(self):
        async with Client(self.srv) as c:
            a = sc(await self.start(c))["job"]["id"]
            await self.wait_state(c, a, {"succeeded"})   # polled: a waiter created and woke a condition
            b = sc(await self.start(c))["job"]["id"]
            self.assertTrue(await until(lambda: self.store().load(b)["state"] == "succeeded", 15))  # nobody polled this one
            await asyncio.sleep(0.2)
            self.assertEqual(self.svc._conds, {})


class Startup(support.TempHome, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    def test_default_service_lock_dir_from_own_environment(self):
        d = self.home / "mylocks"
        svc = server.default_service({"NARRATE_LOCK_DIR": str(d), "PATH": "/usr/bin"}, self.home)
        self.assertEqual(svc.lock_dir, d)
        self.assertEqual(svc.store.root, self.home / ".cache/narrate-mlx/jobs")
        self.assertEqual(server.default_service({"PATH": "/usr/bin"}, self.home).lock_dir, self.home / ".cache/narrate-mlx")
        self.assertEqual(server.default_service({"NARRATE_LOCK_DIR": "", "PATH": "/usr/bin"}, self.home).lock_dir, self.home / ".cache/narrate-mlx")
        with self.assertRaises(ValueError):
            server.default_service({"NARRATE_LOCK_DIR": "rel"}, self.home)
        os.chmod(d, 0o777)
        with self.assertRaises(OSError):
            server.default_service({"NARRATE_LOCK_DIR": str(d)}, self.home)

    async def test_children_get_the_chosen_lock_dir(self):
        d = self.home / "mylocks"
        svc = self.make_service(lock_dir=d)
        async with Client(server.create_server(svc)) as c:
            jid = sc(await c.call_tool("job_start", {"kind": "speak", "params": {"text": "hi"}}))["job"]["id"]
            for _ in range(20):
                r = await c.call_tool("job_status", {"id": jid, "wait_s": 2})
                if sc(r)["job"]["state"] == "succeeded":
                    break
        self.assertEqual(sc(r)["job"]["state"], "succeeded")
        self.assertTrue((d / "heavy.lock").exists())  # the fake took the real lock where the server said
        self.assertFalse((self.base / "heavy.lock").exists())

    def run_launcher(self, mode="ok"):
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}
        return subprocess.run([sys.executable, str(support.HERE / "fake_server_main.py"), mode], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, env=env, timeout=30)

    def test_symlinked_job_root_is_a_clear_nonzero_exit(self):
        self.base.mkdir(parents=True, mode=0o700)
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, self.root)
        r = self.run_launcher()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")  # stdout is the protocol channel
        self.assertIn("narrate-mcp: cannot start", r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)

    def test_group_writable_job_root_and_lock_dir_are_refused(self):
        self.base.mkdir(parents=True, mode=0o700)
        self.root.mkdir(mode=0o700)
        os.chmod(self.root, 0o770)
        r = self.run_launcher()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("narrate-mcp: cannot start", r.stderr)
        os.chmod(self.root, 0o700)
        os.chmod(self.base, 0o775)
        r = self.run_launcher()
        self.assertNotEqual(r.returncode, 0)

    def test_healthy_start_exits_zero_on_eof(self):
        r = self.run_launcher()
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)


class Stdio(support.TempHome, unittest.IsolatedAsyncioTestCase):
    """The real process boundary: server.py over stdio, the fake CLI behind it, SIGTERM and EOF handling."""

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    def params(self, mode, **env_extra):
        from mcp.client.stdio import StdioServerParameters
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], **env_extra}
        return StdioServerParameters(command=sys.executable, args=[str(support.HERE / "fake_server_main.py"), mode], env=env)

    def reap_group(self, pgid):
        def kill():
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        self.addCleanup(kill)

    async def running_job(self, c, n=1):
        ids = [sc(await c.call_tool("job_start", {"kind": "speak", "params": {"text": "hello"}}))["job"]["id"] for _ in range(n)]
        for _ in range(20):
            r = await c.call_tool("job_status", {"id": ids[0], "wait_s": 2})
            if sc(r)["job"]["state"] == "running":
                break
        self.assertEqual(sc(r)["job"]["state"], "running")
        self.reap_group(self.store_rec(ids[0])["child"]["pgid"])
        return ids

    async def test_stdio_roundtrip_and_sigterm_cleanup(self):
        """NARRATE_MCP_DETACH=0 restores kill-on-close."""
        pidfile = self.home / "server.pid"
        async with Client(self.params("slow", NARRATE_MCP_DETACH="0")) as c:
            tools = await c.list_tools()
            self.assertEqual({t.name for t in tools.tools}, set(server.all_specs(True)))  # 4 job tools + the project tools
            r = await c.call_tool("job_start", {"kind": "speak", "params": {"text": "hello"}})
            jid = sc(r)["job"]["id"]
            for _ in range(20):
                r = await c.call_tool("job_status", {"id": jid, "wait_s": 2})
                if sc(r)["job"]["state"] == "running":
                    break
            self.assertEqual(sc(r)["job"]["state"], "running")
            child = self.store_rec(jid)["child"]["pid"]
            spid = int(pidfile.read_text())
            os.kill(spid, signal.SIGTERM)  # stdin stays open: the server must still leave
            t0 = time.monotonic()
            self.assertTrue(await until(lambda: self.store_rec(jid)["state"] == "cancelled", 15))
            self.assertTrue(await until(lambda: self.exited(spid), 15), "server did not exit after SIGTERM")
            self.assertLess(time.monotonic() - t0, 8)
        rec = self.store_rec(jid)
        self.assertEqual(rec["error"]["code"], "interrupted")
        self.assertFalse(pid_alive(child))

    async def test_stdin_eof_cleans_up(self):
        async with Client(self.params("slow", NARRATE_MCP_DETACH="off")) as c:
            r = await c.call_tool("job_start", {"kind": "speak", "params": {"text": "hello"}})
            jid = sc(r)["job"]["id"]
            for _ in range(20):
                r = await c.call_tool("job_status", {"id": jid, "wait_s": 2})
                if sc(r)["job"]["state"] == "running":
                    break
            child = self.store_rec(jid)["child"]["pid"]
        self.assertTrue(await until(lambda: self.store_rec(jid)["state"] == "cancelled", 15))
        self.assertFalse(pid_alive(child))

    async def test_sigterm_detaches_the_running_job_and_cancels_the_queued_one(self):
        pidfile = self.home / "server.pid"
        async with Client(self.params("slow")) as c:
            running, queued = await self.running_job(c, 2)
            rec = self.store_rec(running)
            child = rec["child"]
            spid = int(pidfile.read_text())
            os.kill(spid, signal.SIGTERM)
            self.assertTrue(await until(lambda: self.store_rec(queued)["state"] == "cancelled", 15))
            self.assertTrue(await until(lambda: self.exited(spid), 15), "server did not exit after SIGTERM")
        after = self.store_rec(running)
        self.assertEqual((after["state"], after["error"], after["owner"]), ("running", None, rec["owner"]))  # nothing written for it
        self.assertEqual(self.store_rec(queued)["error"]["code"], "interrupted")
        self.assertTrue(procid.identity_matches(child["pid"], child["started"], child["pgid"]))   # the supervisor lives on
        self.assertFalse(runner._group_gone(child["pgid"]))
        self.assertFalse((self.root / running / "cancel").exists())

    async def test_stdin_eof_detaches_the_running_job_and_cancels_the_queued_one(self):
        async with Client(self.params("slow")) as c:
            running, queued = await self.running_job(c, 2)
            child = self.store_rec(running)["child"]
        self.assertTrue(await until(lambda: self.store_rec(queued)["state"] == "cancelled", 15))
        await asyncio.sleep(1.0)
        self.assertEqual(self.store_rec(running)["state"], "running")
        self.assertTrue(procid.identity_matches(child["pid"], child["started"], child["pgid"]))
        self.assertFalse(runner._group_gone(child["pgid"]))

    def test_detach_switch_is_read_from_the_servers_own_environment(self):
        for v in (None, "", "1", "true", "yes", "on", "garbage"):
            self.assertTrue(server.detach_enabled({} if v is None else {"NARRATE_MCP_DETACH": v}), v)
        for v in ("0", "false", "no", "off", "OFF", " False "):
            self.assertFalse(server.detach_enabled({"NARRATE_MCP_DETACH": v}), v)

    @staticmethod
    def exited(pid):
        out = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return out == "" or out.startswith("Z")  # gone, or a zombie waiting for its parent

    def store_rec(self, jid):
        return jobs.JobStore(self.root).load(jid)


class Retention(ServerCase):
    async def test_prune_runs_at_start(self):
        s = self.store()
        s.ensure_root()
        rec = s.create("speak", {"voice": "af_heart", "speed": 1.0, "lang": "en", "chars": 1}, "x", {"pid": 1, "started": None}, 1000.0)
        rec = jobs.transition(jobs.transition(rec, jobs.JobState.RUNNING, now=1000.0), jobs.JobState.SUCCEEDED, now=1000.0)
        s.save(rec)
        async with Client(self.srv):
            pass
        self.assertFalse((self.root / rec["id"]).exists())


@unittest.skipUnless(os.environ.get("SMOKE") == "1", "SMOKE=1 runs one real Kokoro speak (GPU, alone)")
class Smoke(unittest.IsolatedAsyncioTestCase):
    async def test_real_speak(self):
        import wave
        home = Path(os.environ["HOME"])
        svc = server.default_service()
        self.assertIsNotNone(svc.uv, "uv not found")
        self.assertIsNotNone(svc.speak_dir, "skills/speak not found")
        async with Client(server.create_server(svc)) as c:
            r = await c.call_tool("job_start", {"kind": "speak", "params": {"text": "This is a short smoke test of the narrate MCP server."}})
            self.assertFalse(r.is_error, sc(r))
            jid = sc(r)["job"]["id"]
            end = time.monotonic() + 600
            while time.monotonic() < end:
                r = await c.call_tool("job_status", {"id": jid, "wait_s": 25})
                if sc(r)["job"]["state"] in ("succeeded", "failed", "cancelled"):
                    break
        self.assertEqual(sc(r)["job"]["state"], "succeeded", sc(r))
        wav = Path(sc(r)["job"]["artifacts"][0]["path"])
        with wave.open(str(wav)) as w:
            self.assertGreater(w.getnframes() / w.getframerate(), 0.5)
        self.assertEqual(r.content[1].type, "resource_link")


if __name__ == "__main__":
    unittest.main()
