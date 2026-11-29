import asyncio
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

import support
import jobs
import policy
import artifacts
import lockwatch
import procid
import runner
from jobs import JobState as S
from support import Modes, until, pid_alive

TEXT = "Hello there. This is a test."
PARAMS = policy.SpeakParams(TEXT, "af_heart", 1.0)


class RunnerCase(support.TempHome, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.store = jobs.JobStore(self.root)
        self.store.ensure_root()
        self.seen = []
        self.modes = Modes()

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    def make_runner(self, **kw):
        env = policy.child_env({"PATH": "/usr/bin:/bin", "HOME": str(self.home)}, self.base, self.root)
        args = dict(argv_builder=self.modes.argv, env=env, lock_dir=self.base, poll_s=0.1, grace_s=0.5)
        args.update(kw)
        return runner.JobRunner(self.store, lambda r: self.seen.append((r["state"], r.get("stage"))), **args)

    def new_job(self, text=TEXT):
        return self.store.create("speak", PARAMS.public(), text, {"pid": os.getpid(), "started": None}, time.time())

    async def run_job(self, mode, cancel_after=None, **kw):
        self.modes.mode = mode
        self.modes.hold = kw.pop("hold", 0.8)
        r = self.make_runner(**kw)
        rec = self.new_job()
        token = runner.CancelToken()
        task = asyncio.create_task(r.run(rec, PARAMS, token))
        if cancel_after is not None:
            await asyncio.sleep(cancel_after)
            token.set("user")
        return rec, await asyncio.wait_for(task, 30)

    def child_pid(self, rec):
        return self.store.load(rec["id"])["child"]["pid"]


class Outcomes(RunnerCase):
    async def test_ok(self):
        rec, fin = await self.run_job("ok")
        self.assertEqual(fin["state"], "succeeded", fin)
        art = fin["artifacts"][0]
        jd = self.root / rec["id"]
        self.assertEqual(art["path"], str(jd / "out.wav"))
        self.assertGreater(art["bytes"], 44)
        self.assertEqual((jd / "stdin.txt").read_text(), TEXT)  # text arrived on stdin
        self.assertEqual(os.stat(jd / "stderr.log").st_mode & 0o777, 0o600)
        self.assertEqual(fin["exit"], {"code": 0, "signal": None})
        self.assertIn(("running", "synthesizing"), self.seen)  # inferred from the real heavy-lock holder
        self.assertIn(("running", "verifying"), self.seen)
        self.assertEqual(self.seen[-1][0], "succeeded")
        self.assertEqual(self.store.load(rec["id"])["state"], "succeeded")
        self.assertIsNotNone(self.store.load(rec["id"])["child"]["started"])

    async def test_bad_artifacts_fail(self):
        for mode in ("badwav", "tiny", "symlink-out"):
            _, fin = await self.run_job(mode, hold=0.1)
            self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "tts_failed"), mode)
            self.assertEqual(fin["artifacts"], [], mode)

    async def test_exit_codes(self):
        _, fin = await self.run_job("exit2")
        self.assertEqual((fin["state"], fin["error"]["code"], fin["exit"]["code"]), ("failed", "usage", 2))
        _, fin = await self.run_job("exit1")
        self.assertEqual((fin["error"]["code"], fin["exit"]["code"]), ("tts_failed", 1))
        d = fin["error"]["detail"]
        self.assertIn("boom", d)
        self.assertNotRegex(d, r"[\x00-\x08\x0b-\x1f\x7f]")  # control characters stripped
        self.assertNotIn("\n", d)

    async def test_stderr_never_changes_state(self):
        # exit 0 with a scary stderr must still need a valid wav; here "ok" never writes stderr, "exit1" does and fails by exit code
        _, fin = await self.run_job("ok")
        self.assertEqual(fin["state"], "succeeded")

    async def test_stderr_flood_is_capped(self):
        rec, fin = await self.run_job("flood")
        self.assertEqual(fin["error"]["code"], "tts_failed")
        self.assertLessEqual(os.stat(self.root / rec["id"] / "stderr.log").st_size, runner.MAX_LOG_BYTES)
        self.assertLessEqual(len(fin["error"]["detail"]), jobs.MAX_DETAIL)
        self.assertLess((self.root / rec["id"] / "job.json").stat().st_size, 10_000)

    async def test_tool_missing(self):
        self.modes.argv = lambda jd, p: ["/nonexistent/uv", "run"]
        r = self.make_runner(argv_builder=self.modes.argv)
        fin = await r.run(self.new_job(), PARAMS, runner.CancelToken())
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "tool_missing"))

    async def test_lock_dir_unusable(self):
        os.makedirs(self.base, exist_ok=True)
        os.chmod(self.base, 0o777)
        try:
            fin = await self.make_runner().run(self.new_job(), PARAMS, runner.CancelToken())
        finally:
            os.chmod(self.base, 0o700)
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "lock_unusable"))
        self.assertIsNone(fin["child"])  # nothing was spawned

    async def test_unexpected_exception_ends_the_job(self):
        def boom(jd, p):
            raise RuntimeError("builder exploded")
        fin = await self.make_runner(argv_builder=boom).run(self.new_job(), PARAMS, runner.CancelToken())
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "internal"))


class Killing(RunnerCase):
    async def test_cancel_escalates_to_sigkill(self):
        t0 = time.monotonic()
        rec, fin = await self.run_job("hang", cancel_after=1.0)
        self.assertEqual(fin["state"], "cancelled")
        self.assertIsNone(fin["error"])
        self.assertEqual(fin["exit"]["signal"], int(signal.SIGKILL))  # SIGTERM was ignored
        self.assertLess(time.monotonic() - t0, 6)
        self.assertFalse(pid_alive(self.child_pid(rec)))

    async def test_shutdown_reason_is_interrupted(self):
        self.modes.mode = "slow"
        r = self.make_runner()
        rec = self.new_job()
        token = runner.CancelToken()
        task = asyncio.create_task(r.run(rec, PARAMS, token))
        await asyncio.sleep(1.0)
        token.set("shutdown")
        fin = await asyncio.wait_for(task, 10)
        self.assertEqual((fin["state"], fin["error"]["code"], fin["exit"]["signal"]), ("cancelled", "interrupted", int(signal.SIGTERM)))

    async def test_grandchild_group_is_killed(self):
        rec, fin = await self.run_job("grandchild", cancel_after=1.5)
        self.assertEqual(fin["state"], "cancelled")
        gc = int((self.root / rec["id"] / "gc.pid").read_text())
        self.assertTrue(await until(lambda: not pid_alive(gc), 15), "grandchild survived the group kill")

    async def test_wall_clock_timeout(self):
        rec, fin = await self.run_job("hang", timeout_s=0.6)
        self.assertEqual((fin["state"], fin["error"]["code"]), ("failed", "timeout"))
        self.assertFalse(pid_alive(self.child_pid(rec)))

    async def test_kill_group_refuses_dangerous_groups(self):
        for g in (0, 1, -5, os.getpgrp()):
            with self.assertRaises(ValueError):
                await runner.kill_group(g, 0.1)

    async def test_reap_orphan_child_checks_identity(self):
        p = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
        try:
            started = procid.ps_started(p.pid)
            owner = {"pid": 1, "started": "x"}
            wrong = {"owner": owner, "child": {"pid": p.pid, "pgid": p.pid, "started": "Thu Jan  1 00:00:00 1970"}}
            self.assertFalse(await runner.reap_orphan_child(wrong, 0.2))  # reused pid: not ours
            self.assertIsNone(p.poll())
            wrong_group = {"owner": owner, "child": {"pid": p.pid, "pgid": os.getpgrp(), "started": started}}
            self.assertFalse(await runner.reap_orphan_child(wrong_group, 0.2))
            self.assertIsNone(p.poll())
            good = {"owner": owner, "child": {"pid": p.pid, "pgid": p.pid, "started": started}}
            # unknown start time (child or owner) cannot prove identity: nothing is killed even though everything else matches
            self.assertFalse(await runner.reap_orphan_child({**good, "child": {**good["child"], "started": None}}, 0.2))
            self.assertFalse(await runner.reap_orphan_child({**good, "owner": {"pid": 1, "started": None}}, 0.2))
            self.assertIsNone(p.poll())
            self.assertTrue(await runner.reap_orphan_child(good, 0.2))
            self.assertTrue(await until(lambda: p.poll() is not None, 15))
            self.assertFalse(await runner.reap_orphan_child({"child": None}, 0.2))
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()


    async def test_reap_unrecorded_child_never_signals_a_group_leader_that_is_not_a_supervisor(self):
        """T-015a security finding: an interactive `tail -f .../events.ndjson` (or any leader naming the job's files) must survive."""
        jd = self.root / "j_0123456789abcdef"
        jd.mkdir(parents=True)
        (jd / "events.ndjson").write_text("")
        lead = lambda tag: subprocess.Popen(["/bin/sh", "-c", "sleep 300; :", str(jd / tag)], start_new_session=True)  # noqa: E731
        tail = subprocess.Popen(["/usr/bin/tail", "-f", str(jd / "events.ndjson")], start_new_session=True)
        mine, other = lead("out.wav"), lead("not-ours.wav")
        try:
            await asyncio.sleep(0.3)
            rec = {"owner": {"pid": 1, "started": "x"}, "child": None, "began": time.time() - 30}
            self.assertEqual(await runner.reap_unrecorded_child(rec, jd, 0.2), 0)
            for p in (tail, mine, other):
                self.assertIsNone(p.poll())
                self.assertTrue(runner._group_gone(p.pid) is False)
            self.assertEqual(await runner.reap_unrecorded_child({**rec, "owner": {"pid": 1, "started": None}}, jd, 0.2), 0)
        finally:
            for p in (tail, mine, other):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()

    async def test_post_exit_cleanup_skips_an_empty_group(self):
        p = subprocess.Popen(["/usr/bin/true"], start_new_session=True)
        p.wait()
        self.assertTrue(runner._group_gone(p.pid))


class LockInference(RunnerCase):
    async def test_waiting_lock_then_running(self):
        env = {**os.environ, "NARRATE_LOCK_DIR": str(self.base)}
        os.makedirs(self.base, mode=0o700, exist_ok=True)
        holder = subprocess.Popen([sys.executable, str(support.FAKE), "--mode", "lock", "--out", str(self.home / "x.wav")],
                                  stdin=subprocess.DEVNULL, start_new_session=True, env=env, cwd=self.home)
        try:
            lock_file = self.base / "heavy.lock"
            self.assertTrue(await until(lambda: lockwatch.read_holder(lock_file) is not None, 15), "holder never took the lock")
            self.modes.mode = "ok"
            r = self.make_runner()
            rec = self.new_job()
            task = asyncio.create_task(r.run(rec, PARAMS, runner.CancelToken()))
            self.assertTrue(await until(lambda: ("waiting_lock", "starting") in self.seen, 15), self.seen)
            self.assertFalse(task.done())
            os.killpg(holder.pid, signal.SIGKILL)  # the kernel drops the flock with the process
            holder.wait()
            fin = await asyncio.wait_for(task, 20)
            self.assertEqual(fin["state"], "succeeded", fin)
            states = [s for s, _ in self.seen]
            self.assertLess(states.index("waiting_lock"), len(states) - states[::-1].index("running") - 1)
        finally:
            if holder.poll() is None:
                os.killpg(holder.pid, signal.SIGKILL)
                holder.wait()


class RealHeavylockFormat(support.TempHome):
    """Guards the coupling to skills/speak/heavylock.py's unversioned holder record: if its format changes, this fails."""

    def test_reads_a_real_holder(self):
        spec = importlib.util.spec_from_file_location("real_heavylock", support.REPO / "skills/speak/heavylock.py")
        hl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hl)
        os.makedirs(self.base, mode=0o700)
        old = {k: os.environ.get(k) for k in ("NARRATE_LOCK_DIR", "NARRATE_LOCK_HELD")}
        os.environ["NARRATE_LOCK_DIR"] = str(self.base)
        os.environ.pop("NARRATE_LOCK_HELD", None)
        try:
            lock_file = self.base / "heavy.lock"
            self.assertEqual(hl.lock_path(), lock_file)
            self.assertIsNone(lockwatch.read_holder(lock_file))
            self.assertEqual(lockwatch.holder_relation(lock_file, os.getpgrp()), "none")
            with hl.heavy("speak kokoro"):
                info = lockwatch.read_holder(lock_file)
                self.assertEqual(info["pid"], os.getpid())
                self.assertEqual(info["label"], "speak kokoro")
                self.assertTrue(lockwatch.lock_holder_in_group(lock_file, os.getpgrp()))
                self.assertEqual(lockwatch.holder_relation(lock_file, os.getpgrp() + 12345), "other")
            self.assertIsNone(lockwatch.read_holder(lock_file))  # truncated on release
            self.assertFalse(lockwatch.lock_holder_in_group(lock_file, os.getpgrp()))
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_stale_record_with_reused_pid_is_not_a_wait(self):
        os.makedirs(self.base, mode=0o700)
        lf = self.base / "heavy.lock"
        p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        try:
            time.sleep(1.2)
            now = int(time.time())
            lf.write_text(json.dumps({"pid": p.pid, "label": "speak kokoro", "started": now}))
            self.assertEqual(lockwatch.holder_relation(lf, os.getpgrp()), "other")  # process older than the record: a real holder
            lf.write_text(json.dumps({"pid": p.pid, "label": "speak kokoro", "started": now - 3600}))
            self.assertEqual(lockwatch.holder_relation(lf, os.getpgrp()), "none")  # record predates the process: reused pid
            lf.write_text(json.dumps({"pid": p.pid, "label": "speak kokoro", "started": now - 3600}))
            self.assertEqual(lockwatch.holder_relation(lf, p.pid), "ours")  # our own group is never doubted
        finally:
            p.kill()
            p.wait()

    def test_stale_or_hostile_holder_files(self):
        os.makedirs(self.base, mode=0o700)
        lf = self.base / "heavy.lock"
        for content in (b"", b"{bad", b'[1]', b'{"pid": "7"}', b'{"pid": true}', b'{"pid": -1}', b'{"pid": 99999999}'):
            lf.write_bytes(content)
            self.assertEqual(lockwatch.holder_relation(lf, os.getpgrp()), "none", content)
        lf.unlink()
        os.symlink(self.home, lf)
        self.assertIsNone(lockwatch.read_holder(lf))  # never followed


class VerifyWav(support.TempHome):
    def wav(self, d, name="out.wav", frames=2400, rate=24000, width=2, channels=1):
        import wave
        p = d / name
        with wave.open(str(p), "wb") as w:
            w.setnchannels(channels)
            w.setsampwidth(width)
            w.setframerate(rate)
            w.writeframes(b"\x00" * (frames * width * channels))
        return p

    def test_cases(self):
        jd = self.home / "job"
        jd.mkdir()
        p = self.wav(jd)
        self.assertEqual(artifacts.verify_wav(jd, p), p)
        for name, mk in {
            "short": lambda q: q.write_bytes(b"RIFF....WAVE"),
            "riff-only": lambda q: q.write_bytes(b"RIFF" + b"\0" * 80),
            "empty": lambda q: q.write_bytes(b""),
            "junk-with-magic": lambda q: q.write_bytes(b"RIFF\x24\0\0\0WAVE" + b"x" * 64),
        }.items():
            q = jd / "bad.wav"
            mk(q)
            self.assertIsNone(artifacts.verify_wav(jd, q), name)
        # symlink to a valid wav (even one inside the job dir) is refused
        os.symlink(p, jd / "link.wav")
        self.assertIsNone(artifacts.verify_wav(jd, jd / "link.wav"))
        # a valid wav outside the job dir
        other = self.home / "other"
        other.mkdir()
        self.assertIsNone(artifacts.verify_wav(jd, self.wav(other)))
        # a file in a subdirectory of the job dir
        sub = jd / "sub"
        sub.mkdir()
        self.assertIsNone(artifacts.verify_wav(jd, self.wav(sub)))
        self.assertIsNone(artifacts.verify_wav(jd, jd / "missing.wav"))
        # a symlinked parent component
        os.symlink(jd, self.home / "jobl")
        self.assertIsNone(artifacts.verify_wav(self.home / "jobl", self.home / "jobl" / "link.wav"))

    def test_header_is_parsed(self):
        jd = self.home / "job2"
        jd.mkdir()
        good = self.wav(jd, "good.wav")
        header_only = self.wav(jd, "h.wav", frames=0)
        self.assertGreaterEqual(header_only.stat().st_size, 44)
        self.assertIsNone(artifacts.verify_wav(jd, header_only))  # valid header, no samples
        trunc = self.wav(jd, "t.wav")
        trunc.write_bytes(trunc.read_bytes()[:-1000])  # header still declares the full data length
        self.assertIsNone(artifacts.verify_wav(jd, trunc))
        self.assertIsNone(artifacts.verify_wav(jd, self.wav(jd, "r.wav", rate=1000)))
        self.assertIsNone(artifacts.verify_wav(jd, self.wav(jd, "c.wav", channels=6)))
        self.assertEqual(artifacts.verify_wav(jd, self.wav(jd, "s.wav", channels=2, rate=44100)), jd / "s.wav")
        self.assertEqual(artifacts.verify_wav(jd, good), good)
        extra = self.wav(jd, "e.wav")
        extra.write_bytes(extra.read_bytes() + b"LIST" + b"\0" * 64)  # trailing chunks are fine
        self.assertEqual(artifacts.verify_wav(jd, extra), extra)


class LockDir(support.TempHome):
    def test_resolve(self):
        env = {}
        self.assertEqual(lockwatch.resolve_lock_dir(env, self.home), self.home / ".cache/narrate-mlx")
        d = self.home / "locks"
        self.assertEqual(lockwatch.resolve_lock_dir({"NARRATE_LOCK_DIR": str(d)}, self.home), d)
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        with self.assertRaises(ValueError):
            lockwatch.resolve_lock_dir({"NARRATE_LOCK_DIR": "relative/dir"}, self.home)
        with self.assertRaises(ValueError):
            lockwatch.resolve_lock_dir({"NARRATE_LOCK_DIR": "~/x"}, self.home)
        link = self.home / "locklink"
        os.symlink(d, link)
        with self.assertRaises(OSError):
            lockwatch.resolve_lock_dir({"NARRATE_LOCK_DIR": str(link)}, self.home)
        os.chmod(d, 0o775)
        with self.assertRaises(OSError):
            lockwatch.resolve_lock_dir({"NARRATE_LOCK_DIR": str(d)}, self.home)


class Discovery(support.TempHome):
    def test_find_speak_dir_and_uv(self):
        here = support.PKG
        self.assertEqual(runner.find_speak_dir({}, here), (support.REPO / "skills/speak").resolve())
        d = self.home / "tts"
        d.mkdir()
        self.assertEqual(runner.find_speak_dir({"EXPLAINER_TTS_DIR": str(d)}, here), (support.REPO / "skills/speak").resolve())  # needs speak.py
        (d / "speak.py").write_text("")
        self.assertEqual(runner.find_speak_dir({"EXPLAINER_TTS_DIR": str(d)}, here), d.resolve())
        self.assertIsNone(runner.find_speak_dir({}, self.home / "pkg"))
        uv = self.home / ".local/bin/uv"
        uv.parent.mkdir(parents=True)
        uv.write_text("#!/bin/sh\n")
        uv.chmod(0o755)
        self.assertEqual(runner.find_uv("/nonexistent", self.home), str(uv))

    def test_hf_cache_check(self):
        env = {"HF_HUB_CACHE": str(self.home / "hub")}
        self.assertFalse(runner.hf_model_cached(env, self.home))
        (self.home / "hub/models--mlx-community--Kokoro-82M-bf16/snapshots/abc").mkdir(parents=True)
        self.assertTrue(runner.hf_model_cached(env, self.home))
        self.assertFalse(runner.hf_model_cached({}, self.home))


if __name__ == "__main__":
    unittest.main()


class EmbedPngLimits(support.TempHome):
    """T-013 L2: the IHDR decides before ffmpeg ever sees the bytes."""

    def png(self, w, h, pad=0, name="a.png", ihdr=True):
        import struct, zlib
        body = struct.pack(">II", w, h) + b"\x08\x06\x00\x00\x00"
        chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
        raw = artifacts.PNG_MAGIC + (chunk(b"IHDR", body) if ihdr else chunk(b"tEXt", body)) + chunk(b"IDAT", zlib.compress(b"\0" * 8)) + chunk(b"IEND", b"")
        raw += b"\0" * pad
        self.home.mkdir(parents=True, exist_ok=True)
        p = self.home / name
        p.write_bytes(raw)
        return p

    def fake_ffmpeg(self):
        d = self.home / "bin"
        d.mkdir(exist_ok=True)
        marker = self.home / "ffmpeg.ran"
        f = d / "ffmpeg"
        f.write_text(f"#!/bin/sh\necho ran >> {marker}\ncat >/dev/null\nexit 1\n")
        f.chmod(0o755)
        return {"PATH": str(d)}, marker

    def test_dimension_reader(self):
        self.assertEqual(artifacts.png_dimensions(self.png(640, 360).read_bytes()), (640, 360))
        self.assertIsNone(artifacts.png_dimensions(self.png(640, 360, ihdr=False).read_bytes()))
        self.assertIsNone(artifacts.png_dimensions(artifacts.PNG_MAGIC + b"\0" * 8))

    def test_small_png_embeds_unchanged(self):
        p = self.png(640, 360)
        self.assertEqual(artifacts.embed_png(p), p.read_bytes())

    def test_huge_claimed_size_refused_before_ffmpeg(self):
        env, marker = self.fake_ffmpeg()
        for w, h in ((60000, 60000), (8193, 10), (10, 8193), (0xFFFFFFFF, 1)):
            for pad in (0, 2_000_000):   # tiny (returned inline otherwise) and over the 1 MB embed cap (would go to ffmpeg)
                with self.assertRaises(artifacts.EmbedRefused) as cm:
                    artifacts.embed_png(self.png(w, h, pad), environ=env)
                self.assertEqual(cm.exception.code, "too_large", (w, h))
        self.assertFalse(marker.exists(), "ffmpeg must not run for a refused image")

    def test_zero_and_missing_ihdr_refused(self):
        env, marker = self.fake_ffmpeg()
        for p in (self.png(0, 10, 2_000_000), self.png(10, 0), self.png(10, 10, ihdr=False)):
            with self.assertRaises(artifacts.EmbedRefused):
                artifacts.embed_png(p, environ=env)
        self.assertFalse(marker.exists())

    def test_limit_itself_is_allowed(self):
        p = self.png(8192, 8192)
        self.assertEqual(artifacts.embed_png(p), p.read_bytes())
