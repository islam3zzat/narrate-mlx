"""Tests for the opt-in NDJSON event stream (events.py), typed die() codes, and the Node progress writer."""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import audio
import env
import events
import render

HERE = Path(__file__).resolve().parent


def _wav(path: Path, seconds: float = 0.5) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\x00\x00" * int(seconds * 24000))


class Collect:
    """Injectable sink: keeps every line and parses it."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, line: str) -> None:
        self.lines.append(line)

    @property
    def evs(self) -> list[dict]:
        return [json.loads(x) for x in self.lines]


class EventsBase(unittest.TestCase):
    def setUp(self) -> None:
        events.reset()
        self.addCleanup(events.reset)
        self.sink = Collect()


class EventWriterTests(EventsBase):
    def test_off_by_default_writes_nothing(self) -> None:
        events.stage("audio", "demo")
        events.progress("audio", "demo", 1, 2)
        events.artifact("wav", "/x/y.wav")
        events.error("usage", "no")
        events.done(False)
        self.assertFalse(events.enabled())
        self.assertEqual(self.sink.lines, [])

    def test_line_format_is_compact_ndjson_with_version(self) -> None:
        events.set_sink(self.sink)
        events.stage("audio", "demo")
        events.progress("audio", "demo", 2, 5, 3.14159)
        events.progress("audio", None, 0, 0)
        self.assertEqual(self.sink.lines[0], '{"v":1,"ev":"stage","name":"audio","vid":"demo"}\n')
        self.assertEqual(self.sink.lines[1],
                         '{"v":1,"ev":"progress","stage":"audio","vid":"demo","done":2,"total":5,"eta_s":3.1}\n')
        self.assertEqual(self.sink.evs[2]["eta_s"], None)
        self.assertTrue(all(x.endswith("\n") and x.count("\n") == 1 for x in self.sink.lines))

    def test_done_is_last_and_written_once(self) -> None:
        events.set_sink(self.sink)
        events.stage("render", "v")
        events.done(True)
        events.done(False)
        events.stage("mux", "v")
        events.error("internal", "late")
        self.assertEqual([e["ev"] for e in self.sink.evs], ["stage", "done"])
        self.assertIs(self.sink.evs[-1]["ok"], True)

    def test_artifact_paths_are_absolute_and_confined(self) -> None:
        events.set_sink(self.sink)
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp).resolve()
            os.makedirs(wd / "out")
            elsewhere = wd.parent / f"{wd.name}-elsewhere"
            elsewhere.mkdir()
            self.addCleanup(shutil.rmtree, elsewhere, True)
            events.artifact("mp4", wd / "out/../out/a.mp4", wd)
            events.artifact("mp4", wd.parent / "x.mp4", wd)                    # outside the root: dropped, warned
            events.artifact("mp4", wd / "../etc/x.mp4", wd)                    # `..` escape: dropped
            (wd / "link").symlink_to(elsewhere)                                # symlinked directory (out -> fast disk)
            events.artifact("png", wd / "link/b.png", wd)                      # reported lexically, with a warning
            (elsewhere / "t.png").write_bytes(b"x")
            (wd / "f.png").symlink_to(elsewhere / "t.png")                     # symlinked file: dropped
            events.artifact("png", wd / "f.png", wd)
            events.artifact("png", "relative.png")                             # no root: made absolute
        arts = [e["path"] for e in self.sink.evs if e["ev"] == "artifact"]
        self.assertEqual(arts[:2], [str(wd / "out/a.mp4"), str(wd / "link/b.png")])
        self.assertEqual(len(arts), 3)
        self.assertTrue(all(os.path.isabs(p) for p in arts))
        codes = [e["code"] for e in self.sink.evs if e["ev"] == "warning"]
        self.assertEqual(codes, ["artifact_outside_root", "artifact_outside_root", "path_symlinked", "path_symlinked"])

    def test_wire_form_is_total_for_bad_bytes_and_surrogates(self) -> None:
        events.set_sink(self.sink)
        events.artifact("wav", os.fsdecode(b"/tmp/bad\xff.wav"))
        events.error("tts_failed", "lone \ud800 surrogate and \u00e9 and \U0001F600")
        events.done(False)
        self.assertEqual([e["ev"] for e in self.sink.evs], ["artifact", "error", "done"])   # the stream survived
        for line in self.sink.lines:
            line.encode("ascii")                                                        # pure ASCII on the wire
        self.assertEqual(self.sink.evs[1]["msg"][-1], "\U0001F600")

    def test_text_fields_are_capped(self) -> None:
        events.set_sink(self.sink)
        events.error("render_failed", "x" * 100_000)
        msg = self.sink.evs[0]["msg"]
        self.assertLess(len(msg), events.MAX_TEXT + 40)
        self.assertTrue(msg.endswith("...[truncated]"))

    def test_unusable_event_files_turn_events_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fifo, target, link = (os.path.join(tmp, n) for n in ("fifo", "target", "link"))
            os.mkfifo(fifo)
            Path(target).write_text("keep")
            os.symlink(target, link)
            reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)              # a FIFO WITH a reader: opens, then rejected
            self.addCleanup(os.close, reader)
            for path in (fifo, link):
                events.reset()
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertFalse(events.configure(False, path), path)
                self.assertIn("events are off", err.getvalue())
                self.assertFalse(events.enabled())
            os.close(reader)
            reader = os.open(target, os.O_RDONLY)                              # a FIFO WITHOUT a reader must not hang
            events.reset()
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(events.configure(False, fifo))
            self.assertEqual(Path(target).read_text(), "keep")                  # never written through the symlink

    def test_unknown_code_is_reported_as_generic_error(self) -> None:
        events.set_sink(self.sink)
        events.error("made_up", "m")
        self.assertEqual(self.sink.evs[0]["code"], "error")

    def test_sink_failure_disables_events_without_raising(self) -> None:
        def broken(_line: str) -> None:
            raise BrokenPipeError

        events.set_sink(broken)
        events.stage("audio", "v")
        self.assertFalse(events.enabled())

    def test_progress_ticker_eta(self) -> None:
        events.set_sink(self.sink)
        t = iter([0.0, 2.0, 4.0])
        p = events.Progress("audio", "v", 4, clock=lambda: next(t))
        p.advance()
        p.advance()
        self.assertEqual([(e["done"], e["total"], e["eta_s"]) for e in self.sink.evs], [(1, 4, 6.0), (2, 4, 4.0)])

    def test_configure_file_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            for k in (events.ENV_EVENTS, events.ENV_FILE):
                os.environ.pop(k, None)
            os.environ[events.ENV_FILE] = "/nonexistent-dir/x"                  # an unusable env file is still removed
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(events.configure(False, None))
            self.assertNotIn(events.ENV_FILE, os.environ)
            self.assertFalse(events.configure(False, None))
            f = os.path.join(tmp, "e.ndjson")
            self.assertTrue(events.configure(False, f))
            self.assertNotIn(events.ENV_FILE, os.environ)                       # not inherited by ordinary children
            self.assertEqual(events.child_env(), {events.ENV_FILE: f})          # only the render worker gets it
            events.stage("audio", "v")
            events.done(True)
            lines = Path(f).read_text().splitlines()
            self.assertEqual([json.loads(x)["ev"] for x in lines], ["stage", "done"])
            self.assertEqual(os.stat(f).st_mode & 0o777, 0o600)
            events.reset()
            self.assertTrue(events.configure(True, None))
            self.assertNotIn(events.ENV_EVENTS, os.environ)
            self.assertEqual(events.child_env(), {events.ENV_EVENTS: "1"})
            events.reset()
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertFalse(events.configure(False, os.path.join(tmp, "no/such/dir/e")))
            self.assertIn("events are off", err.getvalue())


def _png(path: Path, w: int, h: int) -> None:
    import struct
    import zlib
    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)))


class VerifyFailedTests(EventsBase):
    """T-013 QA-3: a verify mismatch is typed `verify_failed`; the message and exit status stay as before."""

    def _run(self, grab_size: tuple[int, int]) -> tuple[str, list[dict]]:
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp)
            (wd / "out").mkdir()
            (wd / "out/demo.mp4").write_bytes(b"x")
            _png(wd / "out/stills/demo-100-video.png", *grab_size)
            _png(wd / "out/stills/demo-100.png", 1920, 1080)
            events.set_sink(self.sink)
            with (
                mock.patch.object(render, "prepare_still", return_value={}),
                mock.patch.object(render, "_verify_scenes", return_value=["s01", "s02"]),
                self.assertRaises(SystemExit) as cm,
            ):
                render.cmd_verify(wd, "demo")
        return str(cm.exception.code), self.sink.evs

    def test_mismatch_code_message_and_draft_hint(self) -> None:
        msg, evs = self._run((1920, 1080))
        self.assertEqual(msg, "explainer: demo: the video differs from its stills in s01, s02; compare out/stills/*-video.png with the stills")
        self.assertEqual([(e["ev"], e.get("code")) for e in evs if e["ev"] in ("error", "warning")], [("error", "verify_failed")])
        self.sink.lines.clear()
        msg2, evs2 = self._run((1280, 720))
        self.assertEqual(msg2, msg)
        self.assertEqual([(e["ev"], e.get("code")) for e in evs2 if e["ev"] in ("error", "warning")],
                         [("warning", "verify_draft_video"), ("error", "verify_failed")])


class DieCodeTests(EventsBase):
    def test_die_codes_are_documented(self) -> None:
        used: set[str] = set()
        for p in HERE.glob("*.py"):
            if p.name.startswith("test_"):
                continue
            used |= set(re.findall(r'code="([a-z_]+)"', p.read_text(encoding="utf-8")))
        self.assertTrue(used)
        self.assertEqual(used - set(events.ERROR_CODES), set())

    def test_die_message_and_status_do_not_depend_on_code(self) -> None:
        for code in ("error", "script_invalid"):
            with self.assertRaises(SystemExit) as cm:
                env.die("boom", code=code)
            self.assertEqual(cm.exception.code, "explainer: boom")

    def test_die_requires_a_code(self) -> None:
        with self.assertRaises(TypeError):
            env.die("boom")  # type: ignore[call-arg]

    def test_every_die_call_passes_a_code(self) -> None:
        """AST lint: no `die(...)` / `ex.die(...)` call omits `code=`. Callbacks named `die` (lock.acquire_or_die's
        parameter) are skipped: that one is the caller's callable, not env.die."""
        missing: list[str] = []
        for p in sorted(list(HERE.glob("*.py")) + list((HERE.parent / "narrate-mcp").glob("*.py"))):
            if p.name.startswith("test_"):
                continue
            tree = ast.parse(p.read_text(encoding="utf-8"))
            shadowed: set[int] = set()
            for fn in ast.walk(tree):
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(a.arg == "die" for a in fn.args.args + fn.args.kwonlyargs):
                    shadowed |= {id(n) for n in ast.walk(fn)}
            for n in ast.walk(tree):
                if not isinstance(n, ast.Call) or id(n) in shadowed:
                    continue
                name = n.func.id if isinstance(n.func, ast.Name) else n.func.attr if isinstance(n.func, ast.Attribute) else None
                if name == "die" and not any(k.arg == "code" for k in n.keywords):
                    missing.append(f"{p.name}:{n.lineno}")
        self.assertEqual(missing, [])

    def test_die_emits_error_then_done_false_once(self) -> None:
        events.set_sink(self.sink)
        with self.assertRaises(SystemExit):
            env.die("no scripts", code="workdir_invalid")
        events.done(True)   # a later done (the CLI wrapper) must not add a second line
        self.assertEqual(self.sink.evs, [
            {"v": 1, "ev": "error", "code": "workdir_invalid", "msg": "no scripts"},
            {"v": 1, "ev": "done", "ok": False},
        ])

    def test_load_scripts_codes(self) -> None:
        events.set_sink(self.sink)
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp)
            with self.assertRaises(SystemExit):
                env.load_scripts(wd, [])
            events.set_sink(self.sink)
            (wd / "scripts").mkdir()
            (wd / "scripts/a.json").write_text("{nope", encoding="utf-8")
            with self.assertRaises(SystemExit):
                env.load_scripts(wd, [])
        codes = [e["code"] for e in self.sink.evs if e["ev"] == "error"]
        self.assertEqual(codes, ["workdir_invalid", "script_invalid"])

    def test_lock_busy_and_unusable_codes(self) -> None:
        import lock
        got = []
        with mock.patch("lock.heavy", side_effect=lock.LockBusy("heavy lock is held by pid 1")):
            lock.acquire_or_die("x", True, lambda m: None, lambda m, c: got.append((m, c)))
        with mock.patch("lock.heavy", side_effect=OSError("nope")):
            lock.acquire_or_die("x", True, lambda m: None, lambda m, c: got.append((m, c)))
        self.assertEqual([c for _, c in got], ["lock_busy", "lock_unusable"])
        plain = []   # the old one-argument contract still works
        with mock.patch("lock.heavy", side_effect=lock.LockBusy("busy")):
            lock.acquire_or_die("x", True, plain.append)
        self.assertEqual(plain, ["busy"])


def _script(n: int = 2) -> dict:
    return {"title": "Events", "scenes": [
        {"id": f"s0{i}", "narration": f"Scene number {i} speaks.", "visual": {"type": "title", "kicker": "K", "headline": "H"}}
        for i in range(1, n + 1)]}


@contextlib.contextmanager
def _audio_patches(wd: Path, n: int = 2):
    def fake_synth(speak, text, wav, model, voice, speed, lang="en"):
        _wav(wav, 0.6)

    with (
        mock.patch("audio.find_speak", return_value=wd),
        mock.patch("audio.validate_all", return_value=[]),
        mock.patch("audio.check_mermaid", return_value=([], {})),
        mock.patch("audio.stage_figures", return_value=([], {})),
        mock.patch("audio.synth", side_effect=fake_synth),
        mock.patch("audio.align_scenes", return_value={}),
        mock.patch("audio.describe_visuals", return_value=[{"slots": [], "carried": []} for _ in range(n)]),
    ):
        yield


def _run_audio(wd: Path) -> tuple[str, str]:
    (wd / "scripts").mkdir(parents=True)
    (wd / "scripts/demo.json").write_text(json.dumps(_script()), encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    with _audio_patches(wd), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        audio.cmd_audio(wd, ["demo"], None, None, None)
    return out.getvalue(), err.getvalue()


class AudioEventsTests(EventsBase):
    def test_audio_stream_and_byte_identical_human_output(self) -> None:
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            wd_off, wd_on = Path(a).resolve(), Path(b).resolve()
            off_out, off_err = _run_audio(wd_off)
            events.set_sink(self.sink)
            on_out, on_err = _run_audio(wd_on)
            self.assertEqual((off_out, off_err), (on_out, on_err))   # events never touch stdout/stderr text

            evs = self.sink.evs
            self.assertEqual(evs[0], {"v": 1, "ev": "stage", "name": "audio", "vid": "demo"})
            prog = [(e["done"], e["total"]) for e in evs if e["ev"] == "progress"]
            self.assertEqual(prog, [(1, 2), (2, 2)])
            arts = [(e["kind"], e["path"]) for e in evs if e["ev"] == "artifact"]
            self.assertEqual(arts, [
                ("wav", str(wd_on / "public/audio/demo/s01.wav")),
                ("wav", str(wd_on / "public/audio/demo/s02.wav")),
                ("json", str(wd_on / "public/data/demo.json")),
                ("md", str(wd_on / "transcripts/demo.md")),
            ])
            for _, p in arts:
                self.assertTrue(os.path.isfile(p))                    # only files that exist, just written

    def test_cached_scenes_emit_no_artifacts_for_old_files(self) -> None:
        with tempfile.TemporaryDirectory() as a:
            wd = Path(a).resolve()
            _run_audio(wd)                                            # first run, events off
            events.set_sink(self.sink)
            with _audio_patches(wd), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                audio.cmd_audio(wd, ["demo"], None, None, None)
            kinds = [e["kind"] for e in self.sink.evs if e["ev"] == "artifact"]
            self.assertEqual(kinds, ["json", "md"])                   # the cached wavs were not written now
            self.assertFalse([e for e in self.sink.evs if e["ev"] == "progress"])


class RenderEventsTests(EventsBase):
    def test_draft_render_stage_and_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp).resolve()
            (wd / "scripts").mkdir()
            (wd / "scripts/v1.json").write_text(json.dumps({"title": "t", "scenes": []}), encoding="utf-8")
            (wd / "public/data").mkdir(parents=True)
            data = {"id": "v1", "fps": 30, "totalFrames": 30, "scenes": [{"id": "s01", "frames": 30, "leadFrames": 0, "durationSec": 1.0, "visual": {"type": "title"}}]}
            (wd / "public/data/v1.json").write_text(json.dumps(data), encoding="utf-8")

            def fake_mux(chunks, tracks, total, fps, out):
                out.write_bytes(b"mp4")

            def run() -> tuple[str, str]:
                out, err = io.StringIO(), io.StringIO()
                with (
                    mock.patch("render.check_mermaid", return_value=([], {})),
                    mock.patch("render.stage_figures", return_value=([], {})),
                    mock.patch("render.sync_svgs"),
                    mock.patch("render.sync_figures"),
                    mock.patch("render.sync_presentation", return_value=data),
                    mock.patch("render.schedule_for", return_value=None),
                    mock.patch("render.render_videos_worker") as worker,
                    mock.patch("render.mux_chunks", side_effect=fake_mux),
                    mock.patch("render.ffprobe_duration", return_value=1.0),
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
                ):
                    render.cmd_render(wd, ["v1"], draft=True)
                self.assertEqual(worker.call_count, 1)
                return out.getvalue(), err.getvalue()

            off = run()
            events.set_sink(self.sink)
            on = run()
            self.assertEqual(off, on)
            self.assertIn("[draft] 720p", on[0])
            self.assertEqual(self.sink.evs, [
                {"v": 1, "ev": "stage", "name": "mux", "vid": "v1"},
                {"v": 1, "ev": "artifact", "kind": "mp4", "path": str(wd / "out/v1.mp4")},
                {"v": 1, "ev": "artifact", "kind": "json", "path": str(wd / "out/v1.manifest.json")},
            ])   # the render stage and its progress come from the Node worker


class CliTests(unittest.TestCase):
    """End to end through explainer.py, on paths that never reach TTS, Chrome or the lock."""

    def run_cli(self, *args: str, env_extra: dict | None = None) -> subprocess.CompletedProcess:
        e = {k: v for k, v in os.environ.items() if not k.startswith("NARRATE_EVENTS")}
        e.update(env_extra or {})
        return subprocess.run([sys.executable, str(HERE / "explainer.py"), *args], capture_output=True, text=True, env=e, timeout=60)

    def test_failure_on_stderr_mode_ends_with_error_then_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            r = self.run_cli("check", tmp, "--events")
        self.assertEqual(r.returncode, 1)
        self.assertIn("explainer: no scripts in", r.stderr)               # the human line is still there
        evs = [json.loads(x) for x in r.stderr.splitlines() if x.startswith("{")]
        self.assertEqual([(e["ev"], e.get("code"), e.get("ok")) for e in evs], [("error", "workdir_invalid", None), ("done", None, False)])
        self.assertEqual(r.stdout, "")

    def test_success_and_file_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = os.path.join(tmp, "ev.ndjson")
            r = self.run_cli("--events-file", f, "features", "--json")      # flag before the subcommand works too
            self.assertEqual(r.returncode, 0, r.stderr)
            json.loads(r.stdout)                                            # stdout is still the result
            self.assertEqual(r.stderr, "")                                  # file mode keeps stderr untouched
            self.assertEqual(Path(f).read_text(), '{"v":1,"ev":"done","ok":true}\n')

    def test_usage_error_is_an_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = os.path.join(tmp, "ev.ndjson")
            r = self.run_cli("nosuchcommand", "--events-file", f)
            self.assertEqual(r.returncode, 2)
            evs = [json.loads(x) for x in Path(f).read_text().splitlines()]
            self.assertEqual([(e["ev"], e.get("code")) for e in evs], [("error", "usage"), ("done", None)])
            self.assertIs(evs[-1]["ok"], False)

    def test_env_switch_and_default_off(self) -> None:
        on = self.run_cli("features", "--json", env_extra={"NARRATE_EVENTS": "1"})
        self.assertEqual(on.stderr, '{"v":1,"ev":"done","ok":true}\n')
        off = self.run_cli("features", "--json")
        self.assertEqual(off.stderr, "")
        self.assertEqual(off.stdout, on.stdout)


class NodeWriterTests(unittest.TestCase):
    def test_node_event_writer_and_tracker(self) -> None:
        tenv = render.tool_env()
        node = shutil.which("node", path=tenv.get("PATH"))
        self.assertIsNotNone(node)
        script = """
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createEventWriter, createProgressTracker } from './src/render-progress.mjs';

assert.equal(createEventWriter({ env: {} }), null);
assert.equal(createEventWriter({ env: { NARRATE_EVENTS: '0' } }), null);

const err = [];
const emitErr = createEventWriter({ env: { NARRATE_EVENTS: '1' }, stderrWrite: (s) => err.push(s) });
emitErr({ ev: 'stage', name: 'render', vid: 'demo' });
assert.deepEqual(err, ['{"v":1,"ev":"stage","name":"render","vid":"demo"}\\n']);

const calls = [];
const io = { constants: fs.constants, openSync: (p, f, m) => { calls.push(['open', p, m]); return 7; },
  fstatSync: () => ({ isFile: () => true, uid: process.getuid() }), closeSync: () => {}, writeSync: (fd, l) => calls.push(['write', fd, l]) };
const emitFile = createEventWriter({ env: { NARRATE_EVENTS_FILE: '/p/e.ndjson', NARRATE_EVENTS: '1' }, stderrWrite: () => assert.fail('stderr'), io });
emitFile({ ev: 'stage', name: 'render', vid: 'd\u00e9mo' });
emitFile({ ev: 'stage', name: 'render', vid: 'again' });
assert.deepEqual(calls.map((c) => c[0]), ['open', 'write', 'write']);   // opened once, then one fd
assert.equal(calls[0][2], 0o600);
assert.equal(calls[1][2], '{"v":1,"ev":"stage","name":"render","vid":"d\\\\u00e9mo"}\\n');

// real files: a FIFO, a symlink and a foreign-owner stand-in are refused, a plain file works
const warn = [];
for (const bad of [process.env.T_FIFO, process.env.T_LINK]) {
  assert.equal(createEventWriter({ env: { NARRATE_EVENTS_FILE: bad }, stderrWrite: (s) => warn.push(s) }), null);
}
assert.equal(warn.length, 2);
assert.match(warn[0], /events are off/);
const okw = createEventWriter({ env: { NARRATE_EVENTS_FILE: process.env.T_PLAIN } });
okw({ ev: 'done', ok: true });
assert.equal(fs.readFileSync(process.env.T_PLAIN, 'utf8'), '{"v":1,"ev":"done","ok":true}\\n');
assert.equal(fs.readFileSync(process.env.T_TARGET, 'utf8'), 'keep');

const throwing = createEventWriter({ env: { NARRATE_EVENTS: '1' }, stderrWrite: () => { throw new Error('closed'); } });
throwing({ ev: 'stage' });   // a dead reader never breaks the render

let clock = 0;
const lines = [];
const evs = [];
const t = createProgressTracker({ vid: 'demo', totalFrames: 100, now: () => clock, write: (s) => lines.push(s), emit: (o) => evs.push(o) });
clock = 2000;
for (let i = 0; i < 5; i++) t.onFrame(1);
assert.equal(lines.length, 1);   // the human text is unchanged by emit
assert.deepEqual(evs, [{ ev: 'progress', stage: 'render', vid: 'demo', done: 5, total: 100, eta_s: 38 }]);
clock = 20000;
t.onFrame(95);
t.finish();
assert.equal(lines.at(-1), '[render] demo: 100/100 frames (100%) in 20s\\n');
assert.deepEqual(evs.at(-1), { ev: 'progress', stage: 'render', vid: 'demo', done: 100, total: 100, eta_s: 0 });
"""
        with tempfile.TemporaryDirectory() as tmp:
            fifo, target, link, plain = (os.path.join(tmp, n) for n in ("fifo", "target", "link", "plain"))
            os.mkfifo(fifo)
            Path(target).write_text("keep")
            os.symlink(target, link)
            reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            self.addCleanup(os.close, reader)
            tenv = {**tenv, "T_FIFO": fifo, "T_LINK": link, "T_PLAIN": plain, "T_TARGET": target}
            subprocess.run([node, "--input-type=module", "-e", script], cwd=render.SKILL, env=tenv, check=True, timeout=60)


class ProcessTests(unittest.TestCase):
    def run_cli(self, *args: str, extra_env: dict | None = None, **kw) -> subprocess.CompletedProcess:
        e = {k: v for k, v in os.environ.items() if not k.startswith("NARRATE_EVENTS")}
        e.update(extra_env or {})
        return subprocess.run([sys.executable, str(HERE / "explainer.py"), *args], capture_output=True, text=True, env=e, timeout=60, **kw)

    def test_dead_stderr_reader_keeps_exit_status_zero(self) -> None:
        e = {k: v for k, v in os.environ.items() if not k.startswith("NARRATE_EVENTS")}
        p = subprocess.Popen([sys.executable, str(HERE / "explainer.py"), "features", "--json", "--events"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=e)
        p.stderr.close()                                            # the reader is gone before the first event
        self.assertEqual(p.wait(timeout=60), 0)

    def _signalled(self, sig: int) -> None:
        import signal
        import time
        with tempfile.TemporaryDirectory() as tmp:
            f, ready = os.path.join(tmp, "ev"), os.path.join(tmp, "ready")
            code = ("import sys, time, pathlib\nsys.path.insert(0, %r)\nimport explainer\n"
                    "def slow():\n    pathlib.Path(%r).write_text('x')\n    time.sleep(60)\n"
                    "explainer._run = slow\nsys.argv = ['explainer.py', 'features', '--events-file', %r]\nexplainer.main()\n") % (str(HERE), ready, f)
            e = {k: v for k, v in os.environ.items() if not k.startswith("NARRATE_EVENTS")}
            p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=e)
            for _ in range(300):
                if os.path.exists(ready):
                    break
                time.sleep(0.1)
            p.send_signal(sig)
            _, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, -sig)                    # killed by the signal, like an unwrapped run
            self.assertNotIn("Traceback", err)
            evs = [json.loads(x) for x in Path(f).read_text().splitlines()]
            self.assertEqual([(x["ev"], x.get("code"), x.get("ok")) for x in evs], [("error", "interrupted", None), ("done", None, False)])

    def test_sigterm_and_sigint_end_with_error_done_and_die_by_the_signal(self) -> None:
        import signal
        self._signalled(signal.SIGTERM)
        self._signalled(signal.SIGINT)

    def test_features_query_exit_one_is_not_an_error_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = os.path.join(tmp, "ev")
            r = self.run_cli("features", "--enabled", "transcripts", "--features=-transcripts", "--events-file", f)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(Path(f).read_text(), '{"v":1,"ev":"done","ok":false}\n')

    def test_children_do_not_inherit_the_stream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = os.path.join(tmp, "ev")
            code = ("import sys, os, subprocess\nsys.path.insert(0, %r)\nimport explainer\n"
                    "def run():\n    r = subprocess.run(['env'], capture_output=True, text=True)\n"
                    "    sys.stdout.write('LEAK' if 'NARRATE_EVENTS' in r.stdout else 'clean')\n"
                    "explainer._run = run\nsys.argv = ['explainer.py', 'features']\nexplainer.main()\n") % str(HERE)
            e = {k: v for k, v in os.environ.items() if not k.startswith("NARRATE_EVENTS")}
            for env_extra in ({"NARRATE_EVENTS_FILE": f}, {"NARRATE_EVENTS": "1"}):
                r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**e, **env_extra}, timeout=60)
                self.assertEqual(r.stdout, "clean", r.stderr)

    def test_golden_child_env_drops_event_variables(self) -> None:
        sys.path.insert(0, str(HERE / "tests"))
        import golden
        with mock.patch.dict(os.environ, {"NARRATE_EVENTS": "1", "NARRATE_EVENTS_FILE": "/x"}):
            e = golden.env()
        self.assertFalse([k for k in e if k.startswith("NARRATE_EVENTS")])
        self.assertEqual(e["HF_HUB_OFFLINE"], "1")


class MainWrapperTests(EventsBase):
    def test_check_validation_failure_is_script_invalid(self) -> None:
        import explainer
        events.set_sink(self.sink)
        with (
            mock.patch.object(sys, "argv", ["explainer.py", "check", "/tmp"]),
            mock.patch("explainer.visual_host.sync_local_visuals"),
            mock.patch("explainer.load_scripts", return_value=[("v", {})]),
            mock.patch("explainer.validate_all", return_value=["bad scene"]),
        ):
            with self.assertRaises(SystemExit):
                explainer.main()
        self.assertEqual([(e["ev"], e.get("code")) for e in self.sink.evs], [("error", "script_invalid"), ("done", None)])

    def test_called_process_error_maps_to_render_failed(self) -> None:
        import explainer
        events.set_sink(self.sink)
        err = subprocess.CalledProcessError(1, ["ffmpeg", "-i", "x"])
        with mock.patch.object(sys, "argv", ["explainer.py", "features"]), mock.patch("explainer._run", side_effect=err):
            with self.assertRaises(subprocess.CalledProcessError):
                explainer.main()
        self.assertEqual(self.sink.evs[0]["code"], "render_failed")
        self.assertEqual(self.sink.evs[-1], {"v": 1, "ev": "done", "ok": False})

    def test_render_worker_gets_only_the_worker_variables(self) -> None:
        events.set_sink(self.sink)
        events._child_env.update({events.ENV_FILE: "/tmp/ev"})
        seen = {}

        def fake(cmd, **kw):
            seen.update(kw["env"])
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("render.tool_env", return_value={"PATH": os.environ.get("PATH", "")}),
            mock.patch("render.ensure_deps"), mock.patch("render.shutil.which", return_value="/usr/bin/node"),
            mock.patch("render.browser_exe", return_value=None), mock.patch("render.announce_browser_download_if_missing"),
            mock.patch("render.run_guarded", side_effect=fake),
        ):
            render.render_videos_worker(Path("/tmp"), [{"vid": "v"}])
        self.assertEqual(seen[events.ENV_FILE], "/tmp/ev")

    def test_visual_check_reports_neither_slug_nor_outside_paths(self) -> None:
        src = (HERE / "visual_host.py").read_text(encoding="utf-8")
        self.assertIn('events.stage("visual_check")', src)
        self.assertIn('events.artifact("contact-sheet", target_sheet, SKILL / "out")', src)


if __name__ == "__main__":
    unittest.main()
