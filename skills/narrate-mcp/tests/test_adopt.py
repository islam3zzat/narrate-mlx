"""T-015b: a running job survives its server and the next server adopts it. Zero GPU and Chrome: the fake CLIs sleep.

Servers that die are real processes (tests/fake_owner.py); the adopting servers are in-process `Service`s whose owner identity
is a live stand-in process, so that several of them can look at one job store as distinct servers."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import support
import jobs
import jobsup
import policy
import artifacts
import procid
import runner
import server
from jobs import JobState as S
from support import until, pid_alive
from test_jobsup import sleep_cli, group_gone
from test_render_jobs import RenderCase, sc

PARAMS = policy.SpeakParams("hello", "af_heart", 1.0)
LONG = "Thu Jan  1 00:00:00 1970"
FAKE_OWNER = support.HERE / "fake_owner.py"


def terminal(rec):
    return rec is not None and jobs.is_terminal(rec)


class AdoptCase(support.TempHome, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    def setUp(self):
        super().setUp()
        self.store = jobs.JobStore(self.root)
        self.procs = []
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for rec in self.store.list():
            child = rec.get("child") or {}
            if isinstance(child.get("pgid"), int) and child["pgid"] > 1:
                try:
                    os.killpg(child["pgid"], signal.SIGKILL)
                except OSError:
                    pass
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()

    def jd(self, jid):
        return self.root / jid

    def stand_in(self):
        """A live process that plays a server: only its pid and start time matter."""
        p = subprocess.Popen(["/bin/sleep", "600"])
        self.procs.append(p)
        return p

    async def server_as(self, proc=None, start=True, environ=None, **kw):
        svc = self.make_service(**({"environ": {"PATH": "/usr/bin:/bin", "HOME": str(self.home), **(environ or {})}}), **kw)
        if proc is not None:
            svc.owner["pid"] = proc.pid
        if start:
            await svc.start()
        return svc

    async def owner(self, mode="ok", hold=3.0, action="kill", n=1, timeout=None, env=None):
        """Run a server-like process that starts `n` jobs and then dies (`kill`) or shuts down (`shutdown`)."""
        cmd = [sys.executable, str(FAKE_OWNER), mode, str(hold), action, str(n)] + ([str(timeout)] if timeout else [])
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, env={"HOME": str(self.home), "PATH": os.environ["PATH"], **(env or {})})
        self.procs.append(p)
        ids = [(await asyncio.to_thread(p.stdout.readline)).strip() for _ in range(n)]
        self.assertTrue(all(policy.is_job_id(i) for i in ids), ids)
        if action == "kill":
            self.assertEqual(await asyncio.to_thread(p.wait, 15), -signal.SIGKILL)
        else:
            self.assertEqual((await asyncio.to_thread(p.stdout.readline)).strip(), "done")
            self.assertEqual(await asyncio.to_thread(p.wait, 15), 0)
        return ids

    def sup_alive(self, jid):
        c = self.store.load(jid)["child"]
        return procid.identity_matches(c["pid"], c["started"], c["pgid"])

    async def finish(self, svc, jid, timeout=30):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r = await svc.job_status(jid, 2)
            if sc(r)["job"]["state"] in ("succeeded", "failed", "cancelled"):
                return r
        self.fail(f"{jid} never ended: {self.store.load(jid)}")

    def plant(self, state, owner, child=None, kind="speak", params=None, updated=None, **kw):
        self.store.ensure_root()
        rec = self.store.create(kind, params or PARAMS.public(), "abc" if kind == "speak" else None, owner, time.time())
        rec = {**rec, "state": state, "child": child, **kw}
        if state != "queued":
            rec["began"] = time.time() - 5
        if updated is not None:
            rec["updated"] = updated
        self.store.save(rec)
        return rec

    def dead_pid(self):
        p = subprocess.Popen(["/usr/bin/true"])
        p.wait()
        return p.pid

    def start_supervisor(self, jid_rec, cli, grace=0.5, deadline=None):
        """Start a real supervisor by hand for a planted record (the way a server that is gone once did). Returns sup.json."""
        jd = self.jd(jid_rec["id"])
        log = os.open(jd / "stderr.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        subprocess.Popen([sys.executable, "-I", str(support.PKG / "jobsup.py"), str(jd), repr(deadline or time.time() + 600), "--grace", str(grace), "--", *cli],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log, start_new_session=True, cwd=jd).wait(10)
        os.close(log)
        sup = None
        end = time.monotonic() + 10
        while sup is None and time.monotonic() < end:
            sup = jobsup.read_sup(jd)
            time.sleep(0.05)
        self.assertIsNotNone(sup)
        started = procid.ps_started(sup["pid"])
        child = {"pid": sup["pid"], "pgid": sup["pgid"], "started": started, "sup": True}
        self.store.save({**self.store.load(jid_rec["id"]), "child": child})
        return child


class Adoption(AdoptCase):
    async def test_job_of_a_sigkilled_server_is_adopted_and_succeeds_with_verified_artifacts(self):
        [jid] = await self.owner("ok", 2.5, "kill")
        rec = self.store.load(jid)
        self.assertEqual(rec["state"], "running")                      # nobody wrote anything for it
        self.assertTrue(self.sup_alive(jid))                           # supervisor and CLI survived the server
        self.assertFalse(procid.alive(rec["owner"]["pid"], rec["owner"]["started"]))
        svc = await self.server_as()
        self.assertIn(jid, svc._adopted)
        r = await self.finish(svc, jid)
        job = sc(r)["job"]
        self.assertEqual(job["state"], "succeeded", job)
        wav = Path(job["artifacts"][0]["path"])
        self.assertIsNotNone(artifacts.verify_wav(self.jd(jid), wav))      # re-verified by the adopter
        self.assertEqual(r.content[1].type, "resource_link")
        self.assertIn("continued after the previous client closed", r.content[0].text)
        done = self.store.load(jid)
        self.assertEqual((done["owner"], done["adopted_by"]), (svc.owner, {"pid": os.getpid()}))
        self.assertIsInstance(done["adopted_at"], float)
        await svc.shutdown()

    async def test_adoption_is_lazy_from_status_wait_list_and_cancel(self):
        svc = await self.server_as()                                   # already open: nothing to adopt yet
        for tool in ("job_status", "job_wait", "jobs_list", "job_cancel"):
            [jid] = await self.owner("slow", 0, "kill")
            self.assertNotIn(jid, svc._adopted)
            if tool in ("job_status", "job_wait"):
                r = await svc.job_status(jid, 1 if tool == "job_wait" else 0)
                self.assertEqual(sc(r)["job"]["state"], "running")
                self.assertIn(jid, svc._adopted, tool)
            elif tool == "jobs_list":
                await svc.jobs_list()
                self.assertIn(jid, svc._adopted, tool)
            else:
                r = await svc.job_cancel(jid)
                self.assertEqual(sc(r)["job"]["state"], "cancelled")
            await svc.job_cancel(jid)
        await svc.shutdown()

    async def test_lost_race_leaves_the_job_to_the_winner_and_exactly_one_adopts(self):
        a, b = self.stand_in(), self.stand_in()
        s1, s2 = await self.server_as(a), await self.server_as(b)
        [jid] = await self.owner("ok", 2.0, "kill")
        rec = self.store.load(jid)
        r1, r2 = await asyncio.gather(s1._reap_if_orphan(rec), s2._reap_if_orphan(rec))
        winners = [s for s in (s1, s2) if jid in s._adopted]
        self.assertEqual(len(winners), 1)
        w = winners[0]
        self.assertEqual(self.store.load(jid)["owner"]["pid"], w.owner["pid"])
        loser = s2 if w is s1 else s1
        r = await self.finish(loser, jid)                              # the loser only observes, read-only
        self.assertEqual(sc(r)["job"]["state"], "succeeded")
        self.assertNotIn(jid, loser._adopted)
        await s1.shutdown()
        await s2.shutdown()

    def test_compare_and_swap_has_one_winner_among_threads(self):
        self.store.ensure_root()
        rec = self.store.create("speak", PARAMS.public(), "abc", {"pid": 1, "started": "x"}, time.time())
        rec = {**rec, "state": "running"}
        self.store.save(rec)
        wins, barrier = [], threading.Barrier(8)

        def go(i):
            barrier.wait()
            ok, _ = self.store.compare_and_swap(rec["id"], lambda c: c["owner"]["pid"] == 1, lambda c: {**c, "owner": {"pid": 100 + i, "started": "y"}})
            if ok:
                wins.append(i)

        ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(wins), 1)
        self.assertEqual(self.store.load(rec["id"])["owner"]["pid"], 100 + wins[0])

    async def test_deadline_is_the_original_one_and_fires_with_no_server(self):
        [jid] = await self.owner("hang", 0, "kill", timeout=1.5)       # the CLI ignores SIGTERM: the supervisor escalates by itself
        self.assertEqual(self.store.load(jid)["child"]["deadline"] > time.time() - 5, True)
        await asyncio.sleep(0.3)
        svc = await self.server_as()
        r = await self.finish(svc, jid, 20)
        self.assertEqual((sc(r)["job"]["state"], sc(r)["job"]["error"]["code"]), ("failed", "timeout"))
        self.assertTrue(group_gone(self.store.load(jid)["child"]["pgid"]))
        await svc.shutdown()

    async def test_record_without_a_stored_deadline_falls_back_to_began_plus_timeout(self):
        [jid] = await self.owner("hang", 0, "kill", timeout=1.0)
        rec = self.store.load(jid)
        child = {k: v for k, v in rec["child"].items() if k != "deadline"}
        self.store.save({**rec, "child": child, "began": time.time() - 100})   # long past: the backstop (grace + 5.5 s) must not wait for a fresh timer
        svc = await self.server_as(timeout_s=1.0)
        r = await self.finish(svc, jid, 20)
        self.assertEqual(sc(r)["job"]["state"], "failed")
        await svc.shutdown()


class Detach(AdoptCase):
    async def test_shutdown_detaches_the_running_job_and_cancels_the_queued_one(self):
        running, queued = await self.owner("ok", 2.5, "shutdown", n=2)
        a, b = self.store.load(running), self.store.load(queued)
        self.assertEqual((a["state"], a["error"], a["exit"]), ("running", None, None))
        self.assertTrue(self.sup_alive(running))
        self.assertFalse((self.jd(running) / "cancel").exists())
        self.assertEqual((b["state"], b["error"]["code"]), ("cancelled", "interrupted"))
        svc = await self.server_as()
        self.assertEqual(sc(await self.finish(svc, running))["job"]["state"], "succeeded")
        await svc.shutdown()

    async def test_detach_off_restores_kill_on_close(self):
        for off in ("0", "false"):
            running, queued = await self.owner("slow", 0, "shutdown", n=2, env={"NARRATE_MCP_DETACH": off})
            a = self.store.load(running)
            self.assertEqual((a["state"], a["error"]["code"]), ("cancelled", "interrupted"), off)
            self.assertTrue(group_gone(a["child"]["pgid"]), off)

    async def test_shutdown_of_an_adopting_server_detaches_or_kills_by_the_switch(self):
        for env, survives in (({}, True), ({"NARRATE_MCP_DETACH": "0"}, False)):
            [jid] = await self.owner("slow", 0, "kill")
            first = self.stand_in()
            svc = await self.server_as(first, environ=env)
            self.assertIn(jid, svc._adopted)
            await svc.shutdown()
            rec = self.store.load(jid)
            pgid = rec["child"]["pgid"]
            if survives:
                self.assertEqual(rec["state"], "running")
                self.assertTrue(self.sup_alive(jid))
                first.kill()
                first.wait()
                svc2 = await self.server_as()                          # and the next server takes it over once more
                self.assertIn(jid, svc2._adopted)
                await svc2.job_cancel(jid)
                await svc2.shutdown()
            else:
                self.assertEqual((rec["state"], rec["error"]["code"]), ("cancelled", "interrupted"))
            self.assertTrue(await until(lambda: group_gone(pgid), 15))


class Cancel(AdoptCase):
    async def test_cancel_after_adoption_from_a_third_server_writes_the_marker_first(self):
        a, b = self.stand_in(), self.stand_in()
        adopter = await self.server_as(a, start=False)
        third = await self.server_as(b)
        [jid] = await self.owner("slow", 0, "kill")
        await adopter.start()
        self.assertIn(jid, adopter._adopted)
        seen = []
        real = runner.signal_supervisor

        def spy(pid, started, pgid):
            seen.append((self.jd(jid) / "cancel").exists())
            return real(pid, started, pgid)

        with mock.patch.object(runner, "signal_supervisor", spy):
            r = await third.job_cancel(jid)
        self.assertEqual(seen, [True])                                  # marker first, then the pid fast path
        self.assertEqual((sc(r)["job"]["state"], sc(r)["job"]["error"]), ("cancelled", None))
        self.assertTrue(group_gone(self.store.load(jid)["child"]["pgid"]))
        self.assertTrue(jobsup.read_exit(self.jd(jid))["cancelled"])
        await adopter.shutdown()
        await third.shutdown()

    async def test_cancel_by_a_server_that_neither_owns_nor_adopts_stops_the_job(self):
        a, b = self.stand_in(), self.stand_in()
        third = await self.server_as(b)
        [jid] = await self.owner("slow", 0, "kill")
        rec = self.store.load(jid)
        self.store.save({**rec, "owner": {"pid": a.pid, "started": procid.ps_started(a.pid)}})   # another live server holds it, but nobody watches
        task = asyncio.create_task(third.job_cancel(jid))
        pgid = rec["child"]["pgid"]
        self.assertTrue(await until(lambda: group_gone(pgid) and jobsup.read_exit(self.jd(jid)) is not None, 6), "the supervisor ignored the marker")
        self.assertTrue((self.jd(jid) / "cancel").exists())
        self.assertNotIn(jid, third._adopted)
        a.kill()                                                        # the observer is gone: the cancelling server finishes the job off
        a.wait()
        r = await asyncio.wait_for(task, 20)
        self.assertEqual(sc(r)["job"]["state"], "cancelled")
        await third.shutdown()

    async def test_cancel_marker_is_enough_when_the_identity_cannot_be_proved(self):
        a = self.stand_in()
        svc = await self.server_as(a)
        rec = self.plant("running", {"pid": self.dead_pid(), "started": "x"})
        child = self.start_supervisor(rec, sleep_cli(60, 0, "--pidfile", str(self.home / "cli.pid")))
        self.store.save({**self.store.load(rec["id"]), "owner": {"pid": a.pid, "started": procid.ps_started(a.pid)},
                         "child": {**child, "started": LONG}})          # recorded start time does not match: no signal may be sent
        sent = []
        with mock.patch.object(os, "kill", lambda *a_: sent.append(a_)):
            task = asyncio.create_task(svc.job_cancel(rec["id"]))
            self.assertTrue(await until(lambda: group_gone(child["pgid"]), 15), "the supervisor ignored the marker")
        self.assertEqual([x for x in sent if x[0] == child["pid"]], [])
        a.kill()
        a.wait()
        await asyncio.wait_for(task, 20)
        await svc.shutdown()

    async def test_queued_job_of_another_live_server_is_cancelled_through_its_record(self):
        a = self.stand_in()
        svc = await self.server_as()
        rec = self.plant("queued", {"pid": a.pid, "started": procid.ps_started(a.pid)})
        r = await svc.job_cancel(rec["id"])
        self.assertEqual(sc(r)["job"]["state"], "cancelled")
        r = await svc.job_cancel(rec["id"])                             # idempotent
        self.assertEqual(sc(r)["job"]["state"], "cancelled")
        done = self.plant("failed", {"pid": a.pid, "started": None}, error={"code": "x", "message": "m", "detail": None})
        r = await svc.job_cancel(done["id"])
        self.assertEqual(sc(r)["error"]["code"], "not_cancellable")
        await svc.shutdown()


class DeadSupervisor(AdoptCase):
    async def test_supervisor_sigkilled_with_a_dead_owner_fails_server_restarted_and_sweeps_the_provable_group(self):
        [jid] = await self.owner("slow", 0, "kill")                    # the CLI's command line names the job directory
        child = self.store.load(jid)["child"]
        os.kill(child["pid"], signal.SIGKILL)
        self.assertTrue(await until(lambda: not pid_alive(child["pid"]), 15))
        self.assertFalse(group_gone(child["pgid"]))                     # the CLI is still there, unsupervised, holding the lock
        svc = await self.server_as()
        rec = self.store.load(jid)
        self.assertEqual((rec["state"], rec["error"]["code"]), ("failed", "server_restarted"))
        self.assertTrue(await until(lambda: group_gone(child["pgid"]), 15))
        self.assertFalse((self.jd(jid) / "cancel").exists())
        await svc.shutdown()

    async def test_unprovable_leftovers_of_a_dead_supervisor_are_left_alone(self):
        rec = self.plant("running", {"pid": self.dead_pid(), "started": "x"})
        child = self.start_supervisor(rec, sleep_cli(60, 0, "--pidfile", str(self.home / "cli.pid")))   # no job directory on its command line
        os.kill(child["pid"], signal.SIGKILL)
        self.assertTrue(await until(lambda: not pid_alive(child["pid"]), 15))
        self.assertFalse(group_gone(child["pgid"]))
        svc = await self.server_as()
        done = self.store.load(rec["id"])
        self.assertEqual((done["state"], done["error"]["code"]), ("failed", "server_restarted"))
        self.assertFalse(group_gone(child["pgid"]))                     # nothing proved it ours: not signalled
        await svc.shutdown()

    async def test_group_with_a_member_older_than_the_supervisor_is_left_alone(self):
        rec = self.plant("running", {"pid": self.dead_pid(), "started": "x"})
        # a group whose leader died and whose only member started BEFORE the start time recorded for the supervisor
        leader = subprocess.Popen(["/bin/sh", "-c", 'sh -c "sleep 300; :" "$0" & echo $! ; wait', str(self.jd(rec["id"]))],
                                  stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.procs.append(leader)
        member = int(leader.stdout.readline())
        started = procid.ps_started(leader.pid)
        later = procid.lstart_epoch(started) + 5                        # a recorded start later than the member's: not provably ours
        fake = time.strftime("%a %b %e %H:%M:%S %Y", time.gmtime(later))
        os.kill(leader.pid, signal.SIGKILL)
        leader.wait()
        self.assertTrue(await until(lambda: not pid_alive(leader.pid), 15))
        r = await runner.reap_dead_supervisor_group({**rec, "child": {"pid": leader.pid, "pgid": leader.pid, "started": fake, "sup": True}}, self.jd(rec["id"]))
        self.assertEqual(r, "left")
        self.assertTrue(pid_alive(member))
        os.killpg(leader.pid, signal.SIGKILL)
        self.assertTrue(await until(lambda: group_gone(leader.pid), 15))
        self.assertEqual(await runner.reap_dead_supervisor_group({**rec, "child": {"pid": leader.pid, "pgid": leader.pid, "started": fake, "sup": True}}, self.jd(rec["id"])), "none")

    async def test_unrelated_process_at_the_recorded_pid_is_never_adopted_or_signalled(self):
        victim = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
        self.procs.append(victim)
        dead = {"pid": self.dead_pid(), "started": "x"}
        for started in (LONG, None):
            rec = self.plant("running", dead, child={"pid": victim.pid, "pgid": victim.pid, "started": started, "sup": True})
            svc = await self.server_as()
            done = self.store.load(rec["id"])
            self.assertEqual((done["state"], done["error"]["code"]), ("failed", "server_restarted"), started)
            self.assertNotIn(rec["id"], svc._adopted)
            self.assertIsNone(victim.poll())
            self.assertFalse((self.jd(rec["id"]) / "cancel").exists())
            await svc.shutdown()
        # reused pid as the OWNER: not alive either
        rec = self.plant("running", {"pid": victim.pid, "started": LONG})
        svc = await self.server_as()
        self.assertEqual(self.store.load(rec["id"])["error"]["code"], "server_restarted")
        self.assertIsNone(victim.poll())
        await svc.shutdown()


class Liveness(AdoptCase):
    async def test_project_claim_holds_while_only_the_supervisor_is_alive(self):
        rec = self.plant("running", {"pid": self.dead_pid(), "started": "x"}, kind="render", params={"project": "demo"})
        child = self.start_supervisor(rec, sleep_cli(60, 0))
        rec = self.store.load(rec["id"])
        self.assertEqual(jobs.project_claim([rec], "demo", procid.alive, procid.identity_matches)["id"], rec["id"])
        self.assertIsNone(jobs.project_claim([rec], "demo", procid.alive))                          # owner-only view: orphan
        self.assertIsNone(jobs.project_claim([rec], "other", procid.alive, procid.identity_matches))
        svc = await self.server_as(start=False)
        svc.preflight()
        self.assertEqual((await svc.project_claim("demo"))["id"], rec["id"])
        os.kill(child["pid"], signal.SIGKILL)
        self.assertTrue(await until(lambda: not pid_alive(child["pid"]), 15))
        os.killpg(child["pgid"], signal.SIGKILL)
        self.assertIsNone(await svc.project_claim("demo"))                                          # supervisor dead and owner dead: not live

    async def test_global_cap_counts_jobs_only_their_supervisor_serves(self):
        rec = self.plant("running", {"pid": self.dead_pid(), "started": "x"})
        child = self.start_supervisor(rec, sleep_cli(60, 0))
        svc = await self.server_as(start=False, global_cap=1)
        svc.preflight()
        made, active, busy = svc._try_create_under_global_lock("speak", PARAMS.public(), "x")
        self.assertEqual((made, active, busy), (None, 1, None))
        os.killpg(child["pgid"], signal.SIGKILL)
        self.assertTrue(await until(lambda: group_gone(child["pgid"]), 15))
        made, active, busy = svc._try_create_under_global_lock("speak", PARAMS.public(), "x")
        self.assertIsNotNone(made)

    def test_adoption_status_table(self):
        live, dead = (lambda pid, st: True), (lambda pid, st: False)
        sup_live, sup_dead = (lambda pid, st, g: True), (lambda pid, st, g: False)
        sup = {"pid": 4000, "pgid": 4000, "started": "t", "sup": True}
        run = lambda **kw: {**jobs.new_record("j_0123456789abcdef", "speak", {}, {"pid": 4242, "started": "t0"}, 1000.0), "state": "running", **kw}  # noqa: E731
        st = lambda rec, alive, sa, ex: jobs.adoption_status(rec, alive, sa, ex, 1001.0)  # noqa: E731
        self.assertEqual(st(run(child=sup), live, sup_dead, False), "alive_owner")
        self.assertEqual(st(run(child=sup), dead, sup_live, False), "adopt")
        self.assertEqual(st(run(child=sup), dead, sup_live, True), "adopt")          # still running although it wrote its exit: observe sees it at once
        self.assertEqual(st(run(child=sup), dead, sup_dead, True), "finalize")
        self.assertEqual(st(run(child=sup), dead, sup_dead, False), "fail_restarted")
        self.assertEqual(st(run(child={"pid": 4000, "pgid": 4000, "started": "t"}), dead, sup_live, True), "legacy_kill")   # v1: no supervisor
        self.assertEqual(st(run(child=None), dead, sup_live, False), "legacy_kill")
        self.assertEqual(st(run(child={**sup, "pgid": 5}), dead, sup_live, False), "legacy_kill")   # a supervisor always leads its group
        self.assertEqual(st(run(child={**sup, "pid": 1, "pgid": 1}), dead, sup_live, False), "legacy_kill")
        self.assertEqual(st(run(child={**sup, "started": None}), dead, lambda p, s, g: s is not None, True), "finalize")   # unknown start: unprovable
        self.assertFalse(jobs.is_live({**run(child=sup), "state": "succeeded"}, live, sup_live))
        self.assertFalse(jobs.is_orphan(run(child=sup), dead, sup_live, 1001.0))
        self.assertTrue(jobs.is_orphan(run(child=sup), dead, sup_dead, 1001.0))

    def test_owner_with_an_unknown_start_time_is_presumed_dead_after_a_timeout(self):
        live = lambda pid, st: True  # noqa: E731
        rec = lambda **kw: {**jobs.new_record("j_0123456789abcdef", "speak", {}, {"pid": 4242, "started": None}, 1000.0), "state": "running", **kw}  # noqa: E731
        t = jobs.OWNER_UNKNOWN_START_TIMEOUT_S
        self.assertFalse(jobs.is_orphan(rec(updated=1000.0), live, None, 1000.0 + t - 1))
        self.assertTrue(jobs.is_orphan(rec(updated=1000.0), live, None, 1000.0 + t + 1))
        known = {**rec(updated=1000.0), "owner": {"pid": 4242, "started": "t0"}}
        self.assertFalse(jobs.is_orphan(known, live, None, 1000.0 + 10 * t))               # a known owner is never aged out
        for bad in (True, "7", 0, -3, None):
            self.assertTrue(jobs.is_orphan({**known, "owner": {"pid": bad, "started": "t0"}}, live, None, 1000.0))

    async def test_server_leaves_a_fresh_unknown_start_owner_and_reaps_a_stale_one(self):
        owner = self.stand_in()
        fresh = self.plant("running", {"pid": owner.pid, "started": None})
        stale = self.plant("running", {"pid": owner.pid, "started": None}, updated=time.time() - 3600)
        svc = await self.server_as()
        self.assertEqual(self.store.load(fresh["id"])["state"], "running")
        self.assertEqual(self.store.load(stale["id"])["error"]["code"], "server_restarted")
        self.assertIsNone(owner.poll())                                                      # the live process behind the pid is not touched
        await svc.shutdown()


class PsEnvironment(unittest.TestCase):
    def test_ps_runs_with_a_pinned_locale_and_time_zone(self):
        seen = []
        real = subprocess.run

        def spy(*a, **kw):
            seen.append(kw.get("env"))
            return real(*a, **kw)

        with mock.patch.object(procid.subprocess, "run", spy):
            procid.ps_started(os.getpid())
            procid.ps_table()
        self.assertEqual(len(seen), 2)
        for env in seen:
            self.assertEqual((env["LC_ALL"], env["TZ"]), ("C", "UTC"))
        self.assertEqual(procid.PS_ENV["TZ"], "UTC")

    def test_start_time_does_not_depend_on_the_callers_time_zone_and_old_local_records_still_match(self):
        p = subprocess.Popen(["/bin/sleep", "30"])
        old_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "Asia/Tokyo"
            time.tzset()
            cur = procid.ps_started(p.pid)
            epoch = procid.lstart_epoch(cur)
            self.assertAlmostEqual(epoch, time.time(), delta=5)
            local = time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(epoch))   # what a server without the pin recorded
            self.assertNotEqual(local, cur)
            self.assertTrue(procid.same_start(local, cur))
            self.assertTrue(procid.alive(p.pid, local))
            self.assertFalse(procid.same_start(LONG, cur))
            self.assertFalse(procid.same_start(None, cur))
            self.assertFalse(procid.same_start("garbage", cur))
            self.assertTrue(procid.identity_matches(p.pid, local))
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()
            p.kill()
            p.wait()


class AdoptedExplainer(RenderCase):
    async def test_events_are_replayed_from_the_start_and_the_deliverable_is_verified(self):
        self.ev_modes.delay = 2.0
        async with __import__("mcp").Client(self.srv) as c:
            r = await c.call_tool("job_start", {"kind": "render", "params": {"project": "demo", "ids": ["demo"]}})
            jid = sc(r)["job"]["id"]
            self.assertTrue(await until(lambda: ((self.svc.store.load(jid) or {}).get("progress") or {}).get("done") == 5, 10))
        rec = self.svc.store.load(jid)                                  # the client closed: detached
        self.assertEqual(rec["state"], "running")
        self.assertTrue(procid.identity_matches(rec["child"]["pid"], rec["child"]["started"], rec["child"]["pgid"]))
        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        self.svc.store.save({**rec, "owner": {"pid": dead.pid, "started": "x"}})   # the server that started it is gone
        svc2 = self.make_service(self.spk_modes, environ={"PATH": os.environ["PATH"], "HOME": str(self.home)},
                                 explainer_argv_builder=self.ev_modes.argv, project_store=self.proj_store, poll_s=0.05, grace_s=0.6)
        await svc2.start()
        self.assertIn(jid, svc2._adopted)
        self.assertEqual(self.svc.store.load(jid)["progress"]["done"], 5)         # replay reproduces the progress right away
        claim = await svc2.project_claim("demo")
        self.assertEqual(claim["id"], jid)
        end = time.monotonic() + 20
        while time.monotonic() < end:
            res = await svc2.job_status(jid, 3)
            if sc(res)["job"]["state"] in ("succeeded", "failed"):
                break
        job = sc(res)["job"]
        self.assertEqual(job["state"], "succeeded", job)
        self.assertEqual([a["kind"] for a in job["artifacts"]], ["mp4"])
        self.assertIn("continued after the previous client closed", res.content[0].text)
        await svc2.shutdown()


class ReviewRegressions(AdoptCase):
    async def test_probe_reads_exit_after_supervisor_check_preventing_finish_toctou(self):
        rec = self.plant("running", {"pid": self.dead_pid(), "started": "x"},
                         child={"pid": 4000, "pgid": 4000, "started": "t", "sup": True})
        svc = await self.server_as(start=False)
        svc.preflight()
        jd = self.jd(rec["id"])
        order = []

        def fake_identity(pid, started, pgid=None):
            order.append("sup")
            # Simulate supervisor writing exit.json right before exiting: only visible after identity_matches returns False
            jobsup.write_json_atomic(str(jd), jobsup.EXIT_FILE,
                                     {"v": 1, "code": 0, "signal": None, "timed_out": False, "cancelled": False, "finished": time.time()})
            return False

        with mock.patch.object(procid, "identity_matches", fake_identity):
            status = svc._probe(rec)
        self.assertEqual(order, ["sup"])
        self.assertEqual(status, jobs.STATUS_FINALIZE)

    async def test_observe_does_not_stall_when_sup_pid_reused_after_exit(self):
        reused = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
        self.procs.append(reused)
        rec = self.plant("running", {"pid": os.getpid(), "started": None},
                         child={"pid": reused.pid, "pgid": reused.pid, "started": LONG, "sup": True, "deadline": time.time() + 60})
        jd = self.jd(rec["id"])
        jobsup.write_json_atomic(str(jd), jobsup.EXIT_FILE,
                                 {"v": 1, "code": 1, "signal": None, "timed_out": False, "cancelled": False, "finished": time.time()})
        r = runner.JobRunner(self.store, lambda _: None, env={}, lock_dir=self.base, grace_s=12.0, poll_s=0.1)
        sup = runner.Sup(reused.pid, reused.pid, LONG, time.time() + 60)
        t0 = time.monotonic()
        outcome = await r.observe(rec, jd, sup, None, {"seen_ours": False}, None, deadline=sup.deadline)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertIsNotNone(outcome.exit)
        self.assertIsNone(reused.poll())
        self.assertFalse((jd / "cancel").exists())

    async def test_dispatch_aborts_if_foreign_cancel_won_before_run(self):
        svc = await self.server_as(start=False)
        svc.preflight()
        rec = self.store.create("speak", PARAMS.public(), "hello", svc.owner, time.time())
        # Another server cancels the queued job before runner.run starts
        ok, cur = self.store.compare_and_swap(
            rec["id"], lambda c: S(c["state"]) is S.QUEUED,
            lambda c: jobs.transition(c, S.CANCELLED, now=time.time(), stage=None, progress=None))
        self.assertTrue(ok)
        spawned = []
        r = runner.JobRunner(self.store, lambda _: None, argv_builder=lambda jd, p: spawned.append(1) or ["/bin/true"],
                             env={}, lock_dir=self.base, poll_s=0.1)
        fin = await r.run(rec, PARAMS, runner.CancelToken())
        self.assertEqual(fin["state"], "cancelled")
        self.assertEqual(spawned, [])
        self.assertEqual(self.store.load(rec["id"])["state"], "cancelled")

    async def test_ownership_lost_during_observe_stops_without_killing_supervisor(self):
        [jid] = await self.owner("slow", 0, "kill")
        rec = self.store.load(jid)
        child = rec["child"]
        # Old owner running observe() when another server swaps ownership away
        old_owner = {"pid": self.dead_pid(), "started": None}
        rec = {**rec, "owner": old_owner}
        self.store.save(rec)
        # Swap owner to a live stand-in on disk before old runner's _observe commits a stage change
        standin = self.stand_in()
        new_owner = {"pid": standin.pid, "started": procid.ps_started(standin.pid)}
        self.store.compare_and_swap(jid, lambda _: True, lambda c: {**c, "owner": new_owner})
        r = runner.JobRunner(self.store, lambda _: None, env={}, lock_dir=self.base, poll_s=0.05, grace_s=0.5)
        sup = runner.Sup(child["pid"], child["pgid"], child["started"], child["deadline"])
        # Force _observe to attempt a commit by starting rec in WAITING_LOCK
        stale_rec = {**rec, "state": "waiting_lock", "stage": "starting"}
        fin = await r.resume(stale_rec, runner.CancelToken())
        self.assertEqual(fin["owner"], new_owner)
        self.assertTrue(procid.identity_matches(child["pid"], child["started"], child["pgid"]))
        self.assertEqual(self.store.load(jid)["owner"], new_owner)

    async def test_await_exit_wakes_when_sup_pid_reused_by_new_group_leader(self):
        reused = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
        self.procs.append(reused)
        rec = self.plant("running", {"pid": os.getpid(), "started": None},
                         child={"pid": reused.pid, "pgid": reused.pid, "started": LONG, "sup": True, "deadline": time.time() + 3600})
        sup = runner.Sup(reused.pid, reused.pid, LONG, time.time() + 3600)
        t0 = time.monotonic()
        res = await asyncio.wait_for(runner._await_exit(self.jd(rec["id"]), sup), 6.0)
        self.assertIsNone(res)
        self.assertLess(time.monotonic() - t0, 4.0)

    async def test_adopted_jobs_do_not_exhaust_new_servers_local_queue_cap(self):
        # Adopt 4 detached jobs (== queue_cap), then verify job_start still accepts a new job up to global_cap
        ids = await self.owner("slow", 0, "kill", n=1)
        recs = [self.store.load(ids[0])]
        for _ in range(3):
            r = self.plant("running", {"pid": self.dead_pid(), "started": "x"})
            c = self.start_supervisor(r, sleep_cli(60, 0))
            recs.append(self.store.load(r["id"]))
        svc = await self.server_as(queue_cap=4, global_cap=8)
        self.assertEqual(len(svc._adopted), 4)
        self.assertEqual(len(svc._active), 0)
        res = await svc.job_start("speak", {"text": "new job"})
        self.assertFalse(res.is_error, sc(res))
        for jid in list(svc._adopted) + [sc(res)["job"]["id"]]:
            await svc.job_cancel(jid)
        await svc.shutdown()


if __name__ == "__main__":
    unittest.main()
