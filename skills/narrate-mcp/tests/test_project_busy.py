"""T-013 M2: one explainer job (queued or running) per project, visible across servers; write tools get `project_busy`."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import unittest

from mcp import Client

import support  # puts the skill directory on sys.path before the skill modules
import cli
import jobs
import policy
import procid
import runner
import server
from content import Content
from project_tools import ProjectService
from support import until
from test_render_jobs import RenderCase, FakeExplainerModes, SKILL, sc

SCRIPT = {"title": "Demo", "scenes": [{"id": "s01", "narration": "Hi.", "visual": {"type": "title", "text": "Hi"}}]}


class ProjectBusy(RenderCase):
    def setUp(self):
        super().setUp()
        self.proj_store.create("other")
        (self.projects_root / "other/scripts").mkdir()
        (self.projects_root / "other/scripts/other.json").write_text(json.dumps(SCRIPT))

    async def start(self, c, project="demo", kind="render", **extra):
        return await c.call_tool("job_start", {"kind": kind, "params": {"project": project, **extra}})

    async def test_second_job_same_project_rejected_other_project_fine(self):
        self.ev_modes.mode = "hang-grandchild"
        async with Client(self.srv) as c:
            first = await self.start(c)
            self.assertFalse(first.is_error, sc(first))
            jid = sc(first)["job"]["id"]
            for kind in ("audio", "all", "review", "verify", "still", "render"):
                extra = {"id": "demo", "scene": "s01"} if kind == "still" else {"id": "demo"} if kind in ("review", "verify") else {}
                r = await self.start(c, kind=kind, **extra)
                self.assertTrue(r.is_error, kind)
                self.assertEqual(sc(r)["error"]["code"], "project_busy", kind)
                self.assertIn(jid, sc(r)["error"]["message"])
                self.assertIn("job_cancel", sc(r)["error"]["message"])
            other = await self.start(c, "other")
            self.assertFalse(other.is_error, sc(other))
            self.assertEqual(len(self.svc.store.list()), 2)  # the rejected starts left no record behind
            for j in (jid, sc(other)["job"]["id"]):
                await c.call_tool("job_cancel", {"id": j})

    async def test_write_tools_busy_reads_still_work_then_released_after_cancel(self):
        self.ev_modes.mode = "hang-grandchild"
        async with Client(self.srv) as c:
            jid = sc(await self.start(c))["job"]["id"]
            calls = [
                ("script_write", {"project": "demo", "id": "demo", "expected_sha256": None, "script": SCRIPT}),
                ("ledger_write", {"project": "demo", "expected_sha256": None, "ledger": {"facts": []}}),
                ("transcript_normalize", {"project": "demo", "text": "Hello there."}),
                ("report_write", {"project": "demo"}),
                ("pronounce_set", {"word": "kubectl", "spoken": "cube control", "scope": "project", "project": "demo"}),
                ("pronounce_remove", {"word": "kubectl", "scope": "project", "project": "demo"}),
            ]
            for name, args in calls:
                r = await c.call_tool(name, args)
                self.assertTrue(r.is_error, name)
                self.assertEqual(sc(r)["error"]["code"], "project_busy", (name, sc(r)))
                self.assertIn(jid, sc(r)["error"]["message"])
            self.assertFalse((self.projects_root / "demo/source.txt").exists())
            # another project is not affected, and reads keep working
            ok = await c.call_tool("transcript_normalize", {"project": "other", "text": "Hello there."})
            self.assertFalse(ok.is_error, sc(ok))
            for name, args in (("project_status", {"project": "demo"}), ("script_get", {"project": "demo", "id": "demo"}), ("projects_list", {}),
                               ("job_status", {"id": jid})):
                r = await c.call_tool(name, args)
                self.assertFalse(r.is_error, (name, sc(r)))
            await c.call_tool("job_cancel", {"id": jid})
            r = await c.call_tool("transcript_normalize", {"project": "demo", "text": "Hello there."})
            self.assertFalse(r.is_error, sc(r))

    async def test_claim_released_after_succeeded_failed_cancelled(self):
        async with Client(self.srv) as c:
            for mode, want in (("ok", "succeeded"), ("not-ready", "failed")):
                self.ev_modes.mode = mode
                r = await self.start(c, kind="verify", id="demo")
                fin = await self.wait_done(c, sc(r)["job"]["id"])
                self.assertEqual(sc(fin)["job"]["state"], want)
                self.assertIsNone(await self.svc.project_claim("demo"))
            self.ev_modes.mode = "hang-grandchild"
            jid = sc(await self.start(c))["job"]["id"]
            self.assertEqual((await self.svc.project_claim("demo"))["id"], jid)
            await c.call_tool("job_cancel", {"id": jid})
            self.assertIsNone(await self.svc.project_claim("demo"))
            again = await self.start(c, kind="verify", id="demo")
            self.assertFalse(again.is_error, sc(again))

    async def test_queued_job_holds_the_claim(self):
        self.ev_modes.mode = "hang-grandchild"
        async with Client(self.srv) as c:
            a = sc(await self.start(c, "other"))["job"]["id"]       # runs (one at a time per server)
            b = sc(await self.start(c, "demo"))["job"]["id"]        # queued behind it
            self.assertEqual(self.svc.store.load(b)["state"], "queued")
            r = await c.call_tool("script_write", {"project": "demo", "id": "demo", "expected_sha256": None, "script": SCRIPT})
            self.assertEqual(sc(r)["error"]["code"], "project_busy")
            self.assertEqual(sc(await self.start(c, "demo"))["error"]["code"], "project_busy")
            for j in (b, a):
                await c.call_tool("job_cancel", {"id": j})

    async def test_dead_owner_claim_is_ignored(self):
        self.svc.preflight()
        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            started = await asyncio.to_thread(procid.ps_started, victim.pid)
            rec = self.svc.store.create("render", {"project": "demo"}, None, {"pid": victim.pid, "started": started}, self.svc.clock())
            self.assertEqual((await self.svc.project_claim("demo"))["id"], rec["id"])
            os.kill(victim.pid, signal.SIGKILL)  # a server killed with -9
            victim.wait()
            self.assertIsNone(await self.svc.project_claim("demo"))
            async with Client(self.srv) as c:
                self.ev_modes.mode = "ok"
                r = await self.start(c, kind="verify", id="demo")
                self.assertFalse(r.is_error, sc(r))
                fin = await self.wait_done(c, sc(r)["job"]["id"])
                self.assertEqual(sc(fin)["job"]["state"], "succeeded")
                w = await c.call_tool("transcript_normalize", {"project": "demo", "text": "Hello there."})
                self.assertFalse(w.is_error, sc(w))
            self.assertEqual(self.svc.store.load(rec["id"])["state"], "failed")   # reaped by the next job_start
        finally:
            if victim.poll() is None:
                victim.kill()
                victim.wait()

    async def test_pid_reuse_does_not_keep_a_claim(self):
        self.svc.preflight()
        rec = self.svc.store.create("render", {"project": "demo"}, None, {"pid": os.getpid(), "started": "Thu Jan  1 00:00:00 1970"}, self.svc.clock())
        self.assertIsNone(jobs.project_claim([rec], "demo", procid.alive))

    async def test_two_servers_sharing_one_store(self):
        self.ev_modes.mode = "hang-grandchild"
        svc2 = self.make_service(self.spk_modes, environ={"PATH": os.environ["PATH"], "HOME": str(self.home)},
                                 explainer_argv_builder=self.ev_modes.argv, project_store=self.proj_store, poll_s=0.05, grace_s=0.6)
        cli2 = cli.CliRunner(skill_dir=SKILL, environ={"PATH": os.environ["PATH"], "HOME": str(self.home)},
                             lock_dir=self.base, scratch_base=self.base / "cli2", grace_s=1.0)
        ps2 = ProjectService(self.proj_store, cli2, Content(cli2), SKILL, self.home)
        ps2.preflight()
        srv2 = server.create_server(svc2, ps2)
        async with Client(self.srv) as c1, Client(srv2) as c2:
            jid = sc(await self.start(c1))["job"]["id"]
            r = await self.start(c2)
            self.assertEqual(sc(r)["error"]["code"], "project_busy")
            self.assertIn(jid, sc(r)["error"]["message"])
            w = await c2.call_tool("ledger_write", {"project": "demo", "expected_sha256": None, "ledger": {"facts": []}})
            self.assertEqual(sc(w)["error"]["code"], "project_busy")
            ok = await self.start(c2, "other")
            self.assertFalse(ok.is_error, sc(ok))
            await c1.call_tool("job_cancel", {"id": jid})
            await c2.call_tool("job_cancel", {"id": sc(ok)["job"]["id"]})
            self.assertFalse((await self.start(c2, kind="verify", id="demo")).is_error)

    async def test_concurrent_starts_on_one_project_create_one_job(self):
        self.ev_modes.mode = "hang-grandchild"
        async with Client(self.srv) as c:
            res = await asyncio.gather(*(self.start(c) for _ in range(4)))
            ok = [r for r in res if not r.is_error]
            self.assertEqual(len(ok), 1, [sc(r) for r in res])
            self.assertTrue(all(sc(r)["error"]["code"] == "project_busy" for r in res if r.is_error))
            await c.call_tool("job_cancel", {"id": sc(ok[0])["job"]["id"]})

    async def test_claim_is_the_record_not_this_server_state(self):
        """A later single process may serve many clients: the busy decision must not read `_active` or `_is_mine`."""
        self.ev_modes.mode = "hang-grandchild"
        async with Client(self.srv) as c:
            jid = sc(await self.start(c))["job"]["id"]
            self.svc._active.clear()
            self.svc.owner = {"pid": 1, "started": "elsewhere"}      # nothing about "mine" may matter
            self.assertEqual((await self.svc.project_claim("demo"))["id"], jid)
            r = await self.start(c)
            self.assertEqual(sc(r)["error"]["code"], "project_busy")
            self.svc.owner = {"pid": os.getpid(), "started": await asyncio.to_thread(procid.ps_started, os.getpid())}
            self.svc._active.add(jid)
            await c.call_tool("job_cancel", {"id": jid})

    async def test_concurrent_starts_across_two_servers_create_one_job(self):
        self.ev_modes.mode = "hang-grandchild"
        svc2 = self.make_service(self.spk_modes, environ={"PATH": os.environ["PATH"], "HOME": str(self.home)},
                                 explainer_argv_builder=self.ev_modes.argv, project_store=self.proj_store, poll_s=0.05, grace_s=0.6)
        cli2 = cli.CliRunner(skill_dir=SKILL, environ={"PATH": os.environ["PATH"], "HOME": str(self.home)},
                             lock_dir=self.base, scratch_base=self.base / "cli2", grace_s=1.0)
        ps2 = ProjectService(self.proj_store, cli2, Content(cli2), SKILL, self.home)
        ps2.preflight()
        srv2 = server.create_server(svc2, ps2)
        async with Client(self.srv) as c1, Client(srv2) as c2:
            res = await asyncio.gather(*(self.start(c) for c in (c1, c2, c1, c2)))
            ok = [r for r in res if not r.is_error]
            self.assertEqual(len(ok), 1, [sc(r) for r in res])
            self.assertTrue(all(sc(r)["error"]["code"] == "project_busy" for r in res if r.is_error))
            await c1.call_tool("job_cancel", {"id": sc(ok[0])["job"]["id"]})

    def test_code_registered(self):
        self.assertIn("project_busy", policy.SERVER_CODES)
        self.assertNotIn("project_busy", support.load_events().ERROR_CODES)


if __name__ == "__main__":
    unittest.main()
