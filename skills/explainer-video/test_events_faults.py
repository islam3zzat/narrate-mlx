"""T-025: fault injection through explainer.main(): every command that has stages ends its event file with exactly one
final `done` (ok:false) however the stage fails, and a SIGKILLed run leaves none.

Each case is a real `explainer.py`-equivalent process (a tiny driver that replaces one command function with a fault and
then calls explainer.main(), so the real argument parsing, heavy lock, SIGTERM handler and `done` funnel all run). Zero GPU,
Chrome and TTS; the heavy lock lives in a private directory. No sleeps: the driver announces readiness on stdout."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent

DRIVER = r'''
import os, signal, subprocess, sys
sys.path.insert(0, %(here)r)
import env, events, explainer, render, visual_host

target, fault, code, stage = sys.argv[1:5]
argv = sys.argv[5:]
visual_host.sync_local_visuals = lambda *a, **k: None   # would scan ~/.config; irrelevant here

def ok_stage(*a, **k):
    events.stage("audio", "demo")

def faulty(*a, **k):
    events.stage(stage, "demo")
    events.progress(stage, "demo", 1, 3)
    if fault == "ok":
        return
    if fault == "die":
        env.die("injected failure", code=code)
    elif fault == "exception":
        raise RuntimeError("injected bug")
    elif fault == "calledprocess":
        raise subprocess.CalledProcessError(7, ["ffmpeg", "-x"])
    elif fault == "exit-string":
        sys.exit("injected exit message")
    elif fault in ("sigterm", "sigkill"):
        print("ready", flush=True)
        if fault == "sigkill":
            os.kill(os.getpid(), signal.SIGKILL)
        sys.stdin.read()          # parked until the parent's SIGTERM unwinds it
    else:
        raise SystemExit("unknown fault " + fault)

owner, _, attr = target.rpartition(".")
setattr(visual_host if owner == "visual_host" else explainer, attr, faulty)
if target == "cmd_render" and "all" in argv[:1]:
    explainer.cmd_audio = ok_stage
sys.argv = ["explainer.py"] + argv
explainer.main()
'''

# (label, patched function, stage name, argv after the driver args (the command line), die code to use)
CASES = [
    ("check", "cmd_check", "check", ["check", "{wd}"], "script_invalid"),
    ("audio", "cmd_audio", "audio", ["audio", "{wd}"], "tts_failed"),
    ("render", "cmd_render", "render", ["render", "{wd}"], "render_failed"),
    ("all (audio fails)", "cmd_audio", "audio", ["all", "{wd}"], "tts_failed"),
    ("all (render fails after audio)", "cmd_render", "render", ["all", "{wd}"], "render_failed"),
    ("still", "cmd_still", "still", ["still", "{wd}", "demo"], "render_failed"),
    ("review", "cmd_review", "review", ["review", "{wd}", "demo"], "render_failed"),
    ("verify", "cmd_verify", "verify", ["verify", "{wd}", "demo"], "verify_failed"),
]
VISUAL_CASE = ("visual check", "visual_host.cmd_visual_check", "visual_check", ["visual", "check", "demo"], "render_failed")

EXPECT = {   # fault -> (error code, exit status)
    "exception": ("internal", 1),
    "calledprocess": ("render_failed", 1),
    "exit-string": ("error", 1),
    "sigterm": ("interrupted", -signal.SIGTERM),
}


class EventsFaultTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        (self.tmp / "wd").mkdir()
        self.driver = self.tmp / "driver.py"
        self.driver.write_text(DRIVER % {"here": str(HERE)}, encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NARRATE_EVENTS") and k not in ("NARRATE_LOCK_HELD", "NARRATE_LOCK_NOWAIT")}
        self.env["NARRATE_LOCK_DIR"] = str(self.tmp / "locks")
        self.n = 0

    def start(self, case, fault: str, *, stderr_mode: bool = False):
        _, target, stage, argv, code = case
        self.n += 1
        events_file = self.tmp / f"events-{self.n}.ndjson"
        argv = [a.format(wd=self.tmp / "wd") for a in argv]
        argv += ["--events"] if stderr_mode else ["--events-file", str(events_file)]
        p = subprocess.Popen([sys.executable, str(self.driver), target, fault, code, stage, *argv],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env)
        self.addCleanup(lambda: (p.kill() if p.poll() is None else None, p.wait(), p.stdin.close(), p.stdout.close(), p.stderr.close()))
        return p, events_file

    def finish(self, p):
        out, err = p.communicate(timeout=60)
        return p.returncode, out, err

    def lines(self, events_file: Path, stderr: str = "") -> list[dict]:
        raw = events_file.read_text(encoding="utf-8").splitlines() if events_file.exists() else [x for x in stderr.splitlines() if x.startswith("{")]
        return [json.loads(x) for x in raw]

    def assert_one_final_done(self, evs, expected_code, case_label):
        kinds = [e["ev"] for e in evs]
        self.assertEqual(kinds.count("done"), 1, f"{case_label}: {kinds}")
        self.assertEqual(kinds[-1], "done", f"{case_label}: {kinds}")
        self.assertIs(evs[-1]["ok"], False, case_label)
        self.assertEqual(kinds.count("error"), 1, f"{case_label}: {kinds}")
        self.assertEqual(kinds.index("error"), len(kinds) - 2, f"{case_label}: error must directly precede done: {kinds}")
        self.assertEqual(evs[kinds.index("error")]["code"], expected_code, case_label)
        self.assertEqual(evs[0]["ev"], "stage")                        # the stage began before it failed
        self.assertTrue(all(e["v"] == 1 for e in evs))

    def test_die_in_each_stage_emits_error_then_a_single_done(self) -> None:
        for case in CASES + [VISUAL_CASE]:
            with self.subTest(case[0]):
                p, f = self.start(case, "die")
                rc, out, err = self.finish(p)
                self.assertEqual(rc, 1, err)
                self.assertIn("explainer: injected failure", err)          # the human line is unchanged
                self.assert_one_final_done(self.lines(f), case[4], case[0])

    def test_unhandled_failures_in_each_stage_still_end_with_one_done(self) -> None:
        for fault in ("exception", "calledprocess", "exit-string"):
            code, status = EXPECT[fault]
            for case in CASES + [VISUAL_CASE]:
                with self.subTest(case[0], fault=fault):
                    p, f = self.start(case, fault)
                    rc, out, err = self.finish(p)
                    self.assertEqual(rc, status, err)
                    self.assert_one_final_done(self.lines(f), code, f"{case[0]}/{fault}")

    def test_sigterm_in_each_stage_ends_with_interrupted_and_one_done(self) -> None:
        for case in CASES + [VISUAL_CASE]:
            with self.subTest(case[0]):
                p, f = self.start(case, "sigterm")
                self.assertEqual(p.stdout.readline().strip(), "ready")
                p.send_signal(signal.SIGTERM)
                rc, out, err = self.finish(p)
                self.assertEqual(rc, -signal.SIGTERM, err)                  # it still dies by the signal, as an unwrapped run would
                self.assert_one_final_done(self.lines(f), "interrupted", case[0])

    def test_sigkill_in_each_stage_leaves_no_done(self) -> None:
        for case in CASES + [VISUAL_CASE]:
            with self.subTest(case[0]):
                p, f = self.start(case, "sigkill")
                rc, out, err = self.finish(p)
                self.assertEqual(rc, -signal.SIGKILL)
                evs = self.lines(f)
                kinds = [e["ev"] for e in evs]
                self.assertEqual(kinds[-2:], ["stage", "progress"], case[0])   # events so far are intact; EOF without done = failure
                self.assertNotIn("done", kinds)
                self.assertNotIn("error", kinds)

    def test_stderr_mode_failure_ends_with_one_done_too(self) -> None:
        for fault in ("die", "exception"):
            with self.subTest(fault):
                p, f = self.start(CASES[1], fault, stderr_mode=True)
                rc, out, err = self.finish(p)
                self.assertEqual(rc, 1)
                self.assert_one_final_done(self.lines(f, err), "tts_failed" if fault == "die" else "internal", fault)

    def test_clean_stage_is_the_control_one_done_ok_true(self) -> None:
        """Control for the matrix: the driver goes through the real funnel, so a clean stage yields exactly one done ok:true."""
        # `audio` and `all (audio fails)` are skipped: audio's success path continues into real follow-up steps
        for case in [c for c in CASES + [VISUAL_CASE] if c[0] not in ("audio", "all (audio fails)")]:
            with self.subTest(case[0]):
                p, f = self.start(case, "ok")
                rc, out, err = self.finish(p)
                self.assertEqual(rc, 0, err)
                kinds = [e["ev"] for e in self.lines(f)]
                self.assertEqual(kinds.count("done"), 1)
                self.assertEqual(self.lines(f)[-1], {"v": 1, "ev": "done", "ok": True})
                self.assertNotIn("error", kinds)


if __name__ == "__main__":
    unittest.main()
