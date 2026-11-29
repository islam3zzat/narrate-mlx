import itertools
import json
import os
import time
import unittest
from pathlib import Path

import support
import jobs
import policy
import procid
import runner
from jobs import JobState as S

NOW = 1_000_000.0


def rec_in(state, **kw):
    r = jobs.new_record("j_0123456789abcdef", "speak", {"voice": "af_heart", "speed": 1.0, "lang": "en", "chars": 5}, {"pid": 4242, "started": "t0"}, NOW)
    r["state"] = state.value
    r.update(kw)
    return r


class Transitions(unittest.TestCase):
    def test_table(self):
        self.assertEqual(set(jobs.TRANSITIONS), set(S))
        for a, b in itertools.product(S, S):
            r = rec_in(a)
            if b in jobs.TRANSITIONS[a]:
                new = jobs.transition(r, b, now=NOW + 5)
                self.assertEqual((new["state"], new["updated"]), (b.value, NOW + 5))
                self.assertEqual(r["state"], a.value)  # input untouched
            else:
                with self.assertRaises(jobs.IllegalTransition, msg=f"{a}->{b}"):
                    jobs.transition(r, b, now=NOW)

    def test_shape_of_the_machine(self):
        self.assertEqual(jobs.TRANSITIONS[S.QUEUED], {S.RUNNING, S.CANCELLED, S.FAILED})
        self.assertIn(S.WAITING_LOCK, jobs.TRANSITIONS[S.RUNNING])
        self.assertIn(S.RUNNING, jobs.TRANSITIONS[S.WAITING_LOCK])
        for t in jobs.TERMINAL:
            self.assertEqual(jobs.TRANSITIONS[t], frozenset())
        self.assertNotIn(S.QUEUED, jobs.TRANSITIONS[S.RUNNING])  # never back to the queue

    def test_fields(self):
        r = jobs.transition(rec_in(S.RUNNING), S.FAILED, now=NOW, error={"code": "x"}, exit={"code": 1, "signal": None})
        self.assertEqual(r["error"], {"code": "x"})
        with self.assertRaises(TypeError):
            jobs.transition(rec_in(S.RUNNING), S.FAILED, now=NOW, owner={"pid": 1})  # owner is not settable
        with self.assertRaises(jobs.IllegalTransition):
            jobs.with_stage(rec_in(S.SUCCEEDED), "x", now=NOW)


class Orphans(unittest.TestCase):
    def test_orphan_rules(self):
        live = lambda pid, started: True   # noqa: E731
        dead = lambda pid, started: False  # noqa: E731
        for st in (S.QUEUED, S.RUNNING, S.WAITING_LOCK):
            self.assertTrue(jobs.is_orphan(rec_in(st), dead))
            self.assertFalse(jobs.is_orphan(rec_in(st), live))
        for st in jobs.TERMINAL:
            self.assertFalse(jobs.is_orphan(rec_in(st), dead))
        self.assertTrue(jobs.is_orphan(rec_in(S.RUNNING, owner={}), live))
        self.assertTrue(jobs.is_orphan(rec_in(S.RUNNING, owner={"pid": "7"}), live))

    def test_reused_pid_is_dead(self):
        me = os.getpid()
        started = procid.ps_started(me)
        self.assertTrue(started)
        self.assertTrue(procid.alive(me, started))
        self.assertFalse(procid.alive(me, "Thu Jan  1 00:00:00 1970"))  # same pid, different start: reused
        r = rec_in(S.RUNNING, owner={"pid": me, "started": "Thu Jan  1 00:00:00 1970"})
        self.assertTrue(jobs.is_orphan(r, procid.alive))
        r = rec_in(S.RUNNING, owner={"pid": me, "started": started})
        self.assertFalse(jobs.is_orphan(r, procid.alive))
        self.assertFalse(procid.alive(2**22 + 12345, None))


class Rendering(unittest.TestCase):
    def test_text_templates(self):
        t = jobs.render_text(rec_in(S.WAITING_LOCK, began=NOW), NOW + 42)
        self.assertEqual(t, "Job j_0123456789abcdef (speak): waiting for the GPU lock (held by another render/TTS), 42s elapsed. Call job_status(id, wait_s=25) again.")
        art = [{"kind": "wav", "path": "/abs/out.wav", "bytes": 100}]
        t = jobs.render_text(rec_in(S.SUCCEEDED, began=NOW, updated=NOW + 18, artifacts=art), NOW + 99)
        self.assertEqual(t, "Job j_0123456789abcdef (speak): succeeded in 18s. WAV: /abs/out.wav")
        err = {"code": "tts_failed", "message": "Speech synthesis failed.", "detail": "boom"}
        t = jobs.render_text(rec_in(S.FAILED, error=err), NOW)
        self.assertEqual(t, "Job j_0123456789abcdef (speak): failed [tts_failed]: Speech synthesis failed. Detail (untrusted tool output): boom")
        self.assertIn("first run", jobs.render_text(rec_in(S.QUEUED), NOW, "first run downloads ~160 MB"))
        self.assertNotIn("first run", jobs.render_text(rec_in(S.SUCCEEDED, artifacts=art), NOW, "first run downloads ~160 MB"))

    def test_text_is_capped(self):
        err = {"code": "tts_failed", "message": "m", "detail": "x" * 100000}
        self.assertLessEqual(len(jobs.render_text(rec_in(S.FAILED, error=err), NOW)), jobs.MAX_STATUS_TEXT)

    def test_sanitize(self):
        s = jobs.sanitize("a\x1b[31mb\x07\r\nline2‮\x00" + "z" * 5000)
        self.assertNotRegex(s, r"[\x00-\x08\x0b-\x1f\x7f‮]")
        self.assertLessEqual(len(s), jobs.MAX_DETAIL)
        self.assertTrue(s.endswith("z"))  # the tail is kept

    def test_sanitize_strips_invisible_formatting(self):
        bad = "\u200b\u200c\u200d\u200e\u200f\u2028\u2029\u202a\u202e\u2060\u2061\u2064\u2066\u2069\ufeff"
        self.assertEqual(jobs.sanitize(f"a{bad}b"), "ab")

    def test_view_has_no_owner_or_text(self):
        v = jobs.to_view(rec_in(S.RUNNING, stage="synthesizing"), NOW + 3)
        self.assertNotIn("owner", v)
        self.assertNotIn("child", v)
        self.assertEqual(v["stage"], "synthesizing")
        self.assertIsNotNone(v["hint"])
        self.assertIsNone(jobs.to_view(rec_in(S.FAILED), NOW)["hint"])


class Store(support.TempHome):
    def store(self):
        s = jobs.JobStore(self.root)
        s.ensure_root()
        return s

    def mk(self, s, text="hi", now=NOW):
        return s.create("speak", {"voice": "af_heart", "speed": 1.0, "lang": "en", "chars": len(text)}, text, {"pid": 1, "started": None}, now)

    def test_root_perms_and_checks(self):
        s = self.store()
        self.assertEqual(os.stat(self.root).st_mode & 0o777, 0o700)
        os.chmod(self.root, 0o770)
        with self.assertRaises(OSError):
            s.ensure_root()
        os.chmod(self.root, 0o700)
        os.rmdir(self.root)
        os.symlink(self.home, self.root)
        with self.assertRaises(OSError):
            jobs.JobStore(self.root).ensure_root()

    def test_create_load_save(self):
        s = self.store()
        r = self.mk(s, "héllo")
        self.assertTrue(policy.is_job_id(r["id"]))
        d = self.root / r["id"]
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(d / "job.json").st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(d / "input.txt").st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(d / "tmp").st_mode & 0o777, 0o700)
        self.assertEqual(s.read_input(r["id"]), "héllo")
        self.assertNotIn("héllo", (d / "job.json").read_text())  # text never in the record
        self.assertEqual(json.loads((d / "job.json").read_text())["v"], 2)
        r2 = jobs.transition(r, S.RUNNING, now=NOW + 1, stage="starting")
        s.save(r2)
        self.assertEqual(s.load(r["id"])["state"], "running")
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["input.txt", "job.json", "tmp"])  # no temp litter

    def test_ids_are_unique_and_collision_retries(self):
        s = self.store()
        ids = {self.mk(s)["id"] for _ in range(20)}
        self.assertEqual(len(ids), 20)
        seq = iter(["j_" + "00" * 8, "j_" + "00" * 8, "j_" + "11" * 8])
        s = jobs.JobStore(self.root, id_gen=lambda: next(seq))
        a = self.mk(s)
        b = self.mk(s)  # first draw collides, second succeeds
        self.assertEqual((a["id"], b["id"]), ("j_" + "00" * 8, "j_" + "11" * 8))

    def test_atomic_save_survives_corrupt_record(self):
        s = self.store()
        r = self.mk(s)
        p = self.root / r["id"] / "job.json"
        p.write_text("{not json")
        self.assertIsNone(s.load(r["id"]))
        self.assertEqual(s.list(), [])  # corrupt records are skipped, not fatal
        s.save(r)  # replaces the corrupt file atomically
        self.assertEqual(s.load(r["id"])["id"], r["id"])
        p.write_text(json.dumps({**r, "id": "j_ffffffffffffffff"}))  # wrong id inside
        self.assertIsNone(s.load(r["id"]))
        p.write_text(json.dumps({**r, "v": 99}))
        self.assertIsNone(s.load(r["id"]))
        p.write_text("x" * (jobs.MAX_RECORD_BYTES + 1))
        self.assertIsNone(s.load(r["id"]))

    def test_load_refuses_bad_ids_and_symlinked_files(self):
        s = self.store()
        r = self.mk(s)
        for bad in ("../x", "j_zz", "", None):
            self.assertIsNone(s.load(bad))
        with self.assertRaises(ValueError):
            s.job_dir("../etc")
        p = self.root / r["id"] / "job.json"
        data = p.read_text()
        outside = self.home / "outside.json"
        outside.write_text(data)
        p.unlink()
        os.symlink(outside, p)
        self.assertIsNone(s.load(r["id"]))

    def test_prune(self):
        s = self.store()
        old = jobs.transition(jobs.transition(self.mk(s, now=NOW), S.RUNNING, now=NOW), S.SUCCEEDED, now=NOW)
        s.save(old)
        live_old = jobs.transition(self.mk(s, now=NOW), S.RUNNING, now=NOW)  # non-terminal and old: kept
        s.save(live_old)
        fresh = jobs.transition(self.mk(s, now=NOW + 8 * 86400), S.CANCELLED, now=NOW + 8 * 86400)
        s.save(fresh)
        # things prune must not touch
        sym = self.root / "j_aaaaaaaaaaaaaaaa"
        target = self.home / "victim"
        target.mkdir()
        (target / "keep.txt").write_text("keep")
        os.symlink(target, sym)
        other = self.root / "not-a-job"
        other.mkdir()
        os.utime(other, (1, 1))
        removed = s.prune(NOW + 8 * 86400)
        self.assertEqual(removed, [old["id"]])
        self.assertTrue((self.root / live_old["id"]).exists())
        self.assertTrue((self.root / fresh["id"]).exists())
        self.assertTrue(os.path.islink(sym))
        self.assertTrue((target / "keep.txt").exists())
        self.assertTrue(other.exists())

    def test_prune_keeps_at_most_n_terminal(self):
        s = self.store()
        ids = []
        for i in range(7):
            r = self.mk(s, now=NOW + i)
            r = jobs.transition(jobs.transition(r, S.RUNNING, now=NOW + i), S.SUCCEEDED, now=NOW + i)
            s.save(r)
            ids.append(r["id"])
        removed = s.prune(NOW + 10, keep=3)
        self.assertEqual(sorted(removed), sorted(ids[:4]))
        self.assertEqual(sorted(r["id"] for r in s.list()), sorted(ids[4:]))

    def test_prune_removes_old_corrupt_dirs_without_following_links(self):
        s = self.store()
        r = self.mk(s)
        d = self.root / r["id"]
        (d / "job.json").write_text("garbage")
        victim = self.home / "victim2"
        victim.mkdir()
        (victim / "f").write_text("x")
        os.symlink(victim, d / "tmp" / "link")
        os.utime(d, (1, 1))
        self.assertEqual(s.prune(NOW), [r["id"]])
        self.assertTrue((victim / "f").exists())

    def test_clean_tmp_removes_artifacts_without_following_symlinks(self):
        s = self.store()
        r = self.mk(s)
        d = self.root / r["id"]
        (d / "tmp" / "puppeteer_dev_chrome_profile-123" / "Default").mkdir(parents=True)
        (d / "tmp" / "puppeteer_dev_chrome_profile-123" / "Default" / "Cache").write_text("x")
        (d / "tmp" / "remotion-abc").mkdir()
        (d / "tmp" / "remotion-abc" / "bundle.js").write_text("y")
        victim = self.home / "victim_tmp"
        victim.mkdir()
        (victim / "keep").write_text("safe")
        os.symlink(victim, d / "tmp" / "sym")
        (d / "stderr.log").write_text("log")
        (d / "out.wav").write_bytes(b"RIFF")

        s.clean_tmp(r["id"])
        self.assertTrue((d / "tmp").is_dir())
        self.assertEqual(list((d / "tmp").iterdir()), [])
        self.assertTrue((victim / "keep").exists())
        self.assertTrue((d / "job.json").is_file())
        self.assertTrue((d / "stderr.log").is_file())
        self.assertTrue((d / "out.wav").is_file())

        # Saving a terminal transition also auto-cleans tmp/ without following symlinks
        r2 = self.mk(s)
        d2 = self.root / r2["id"]
        (d2 / "tmp" / "scratch.txt").write_text("temp")
        os.symlink(victim, d2 / "tmp" / "sym2")
        s.save(jobs.transition(r2, jobs.JobState.CANCELLED, now=NOW + 1))
        self.assertEqual(list((d2 / "tmp").iterdir()), [])
        self.assertTrue((victim / "keep").exists())

    def test_project_claim_caches_alive_per_pid(self):
        calls = []

        def fake_alive(pid, started):
            calls.append((pid, started))
            return False

        recs = [
            {**jobs.new_record(f"j_{i:016x}", "render", {"project": "demo"}, {"pid": 4242, "started": "Mon Jan  1 00:00:00 2026"}, NOW + i),
             "state": "running"}
            for i in range(4)
        ]
        # Malformed unhashable owner.started is normalized safely without TypeError
        recs.append({**jobs.new_record("j_0000000000000099", "render", {"project": "demo"}, {"pid": 4343, "started": ["bad"]}, NOW + 9),
                     "state": "running"})
        self.assertIsNone(jobs.project_claim(recs, "demo", fake_alive))
        self.assertEqual(calls, [(4242, "Mon Jan  1 00:00:00 2026"), (4343, None)])


class ErrorCodes(unittest.TestCase):
    def test_no_clash_with_events(self):
        ev = support.load_events()
        self.assertEqual(set(policy.SERVER_CODES) & set(ev.ERROR_CODES), set())
        for c in policy.SHARED_CODES:
            self.assertIn(c, ev.ERROR_CODES)
        known = set(policy.SERVER_CODES) | set(policy.SHARED_CODES)
        for c in runner.ERROR_MESSAGES:
            self.assertIn(c, known)


if __name__ == "__main__":
    unittest.main()
