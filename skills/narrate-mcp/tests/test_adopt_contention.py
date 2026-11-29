"""T-025: cross-process compare_and_swap contention and pid-reuse refusals (no signal may reach a process we cannot prove ours).

Complements test_adopt.py, which pins the in-process thread race and the end-to-end unrelated-process case."""
import asyncio
import os
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

import support
import jobs
import policy
import procid
import runner

PARAMS = policy.SpeakParams("hello", "af_heart", 1.0)
STALE_START = "Thu Jan  1 00:00:00 1970"

CAS_WORKER = """
import sys, time
sys.path.insert(0, {pkg!r})
import jobs
store = jobs.JobStore({root!r})
print("ready", flush=True)
sys.stdin.readline()                     # start gate: released by the parent once every worker is ready
ok, rec = store.compare_and_swap({jid!r}, lambda c: c["owner"]["pid"] == 1,
                                 lambda c: {{**c, "owner": {{"pid": {me}, "started": "y"}}}})
print("win" if ok else "lose:" + str(rec["owner"]["pid"]), flush=True)
"""


class CrossProcessCas(support.TempHome):
    def test_exactly_one_of_several_processes_wins_the_swap(self):
        store = jobs.JobStore(self.root)
        store.ensure_root()
        rec = {**store.create("speak", PARAMS.public(), "abc", {"pid": 1, "started": "x"}, time.time()), "state": "running"}
        store.save(rec)
        n = 5
        workers = []
        for me in range(100, 100 + n):
            p = subprocess.Popen([sys.executable, "-c", CAS_WORKER.format(pkg=str(support.PKG), root=str(self.root), jid=rec["id"], me=me)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            self.addCleanup(lambda p=p: (p.kill() if p.poll() is None else None, p.wait(), p.stdin.close(), p.stdout.close()))
            workers.append((me, p))
        for _, p in workers:
            self.assertEqual(p.stdout.readline().strip(), "ready")
        for _, p in workers:
            p.stdin.write("go\n")
            p.stdin.flush()
        results = {me: p.stdout.readline().strip() for me, p in workers}
        winners = [me for me, r in results.items() if r == "win"]
        self.assertEqual(len(winners), 1, results)
        for me, r in results.items():
            if me != winners[0]:
                self.assertEqual(r, f"lose:{winners[0]}")      # every loser is handed the winner's record
        self.assertEqual(store.load(rec["id"])["owner"]["pid"], winners[0])


class PidReuseRefusesSignals(support.TempHome, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.procs = []
        self.addCleanup(self._reap)
        self.sent = []

    def _reap(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()

    def leader(self):
        p = subprocess.Popen(["/bin/sleep", "600"], start_new_session=True)   # pgid == pid, like a supervisor
        self.procs.append(p)
        return p

    def record_signals(self):
        """Patch os.kill / os.killpg to record real signals; signal 0 (existence probes) passes through."""
        real_kill, real_killpg = os.kill, os.killpg

        def kill(pid, sig):
            if sig == 0:
                return real_kill(pid, 0)
            self.sent.append(("kill", pid, sig))

        def killpg(pgid, sig):
            if sig == 0:
                return real_killpg(pgid, 0)
            self.sent.append(("killpg", pgid, sig))

        return mock.patch.multiple(os, kill=kill, killpg=killpg)

    async def test_kill_supervised_refuses_when_the_start_time_differs(self):
        victim = self.leader()
        real = procid.ps_started(victim.pid)
        self.assertTrue(procid.identity_matches(victim.pid, real, victim.pid))        # control: the true record would be signalled
        job_dir = self.root / "j_0123456789abcdef"
        job_dir.mkdir(parents=True, mode=0o700)
        with self.record_signals():
            ok = await runner.kill_supervised(runner.Sup(victim.pid, victim.pid, STALE_START), grace_s=0.1, job_dir=job_dir)
        self.assertFalse(ok)
        self.assertEqual(self.sent, [])
        self.assertIsNone(victim.poll())
        self.assertTrue((job_dir / "cancel").exists())                              # the marker alone is what the cancel falls back to

    async def test_kill_supervised_refuses_when_pid_does_not_lead_the_group(self):
        group = self.leader()                    # live group whose id we claim as the pgid
        other = self.leader()                    # a live process with a correct start time, but pgid != pid
        record = runner.Sup(other.pid, group.pid, procid.ps_started(other.pid))
        self.assertFalse(procid.identity_matches(record.pid, record.started, record.pgid))
        with self.record_signals():
            self.assertFalse(await runner.kill_supervised(record, grace_s=0.1))
            self.assertFalse(runner.signal_supervisor(record.pid, record.started, record.pgid))
        self.assertEqual(self.sent, [])
        self.assertIsNone(group.poll())
        self.assertIsNone(other.poll())

    async def test_signal_supervisor_refuses_unknown_or_missing_start_time(self):
        victim = self.leader()
        with self.record_signals():
            for started in (None, "", STALE_START):
                self.assertFalse(runner.signal_supervisor(victim.pid, started, victim.pid), started)
        self.assertEqual(self.sent, [])
        with self.record_signals():                              # control: with the true start time the SIGTERM is sent
            self.assertTrue(runner.signal_supervisor(victim.pid, procid.ps_started(victim.pid), victim.pid))
        self.assertEqual(self.sent, [("kill", victim.pid, signal.SIGTERM)])

    async def test_reap_dead_supervisor_group_leaves_a_live_process_at_the_recorded_pid(self):
        victim = self.leader()
        rec = {"id": "j_0123456789abcdef", "state": "running",
               "child": {"pid": victim.pid, "pgid": victim.pid, "started": STALE_START, "sup": True}}
        with self.record_signals():
            self.assertEqual(await runner.reap_dead_supervisor_group(rec, self.root / rec["id"]), "left")
        self.assertEqual(self.sent, [])
        self.assertIsNone(victim.poll())


if __name__ == "__main__":
    unittest.main()
