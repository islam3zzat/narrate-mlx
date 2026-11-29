"""Tests for T-009 explainer render/audio MCP jobs: policy, schema, events, deliverables, cancel, security, caps."""
import asyncio
import base64
import json
import os
import random
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

from mcp import Client

import support
import cli
import jobs
import policy
import project_tools
import artifacts
import lockwatch
import runner
import server
import toolspec
from content import Content
from project_tools import ProjectService
from projects import ProjectStore
from support import pid_alive, until

FAKE_EV = support.HERE / "fake_explainer.py"
SKILL = support.REPO / "skills/explainer-video"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def sc(r):
    return r.structured_content


class FakeExplainerModes:
    def __init__(self, mode="ok", delay=0.0, lock=False):
        self.mode = mode
        self.delay = delay
        self.lock = lock
        self.calls: list[list[str]] = []

    def argv(self, workdir: Path, p: policy.ExplainerJobParams, events_file: str) -> list[str]:
        base = policy.explainer_job_argv(sys.executable, Path("/unused"), workdir, p, events_file=events_file)
        # Swap script path to fake_explainer.py and append test-only switches before `--`.
        sep = base.index("--")
        extra = ["--fake-mode", self.mode, "--fake-delay", str(self.delay)]
        if self.lock:
            extra.append("--fake-lock")
        cmd = [sys.executable, str(FAKE_EV), p.kind, *base[3:sep], *extra, *base[sep:]]
        self.calls.append(cmd)
        return cmd


class PolicyAndSchemaTests(unittest.TestCase):
    def test_validate_explainer_job_valid_and_rejects(self):
        voices = ["af_heart", "am_adam"]
        p = policy.validate_explainer_job("audio", {"project": "demo", "ids": ["v1"], "model": "qwen3", "voice": "Ryan", "speed": 1.25, "strict": True}, voices)
        self.assertIsInstance(p, policy.ExplainerJobParams)
        self.assertEqual(p.public(), {"project": "demo", "ids": ["v1"], "model": "qwen3", "voice": "Ryan", "speed": 1.25, "strict": True})
        self.assertIsInstance(policy.validate_explainer_job("audio", {"project": "demo", "voice": "af_heart"}, voices), policy.ExplainerJobParams)
        self.assertIsInstance(policy.validate_explainer_job("audio", {"project": "demo", "voice": "default"}, voices), policy.ExplainerJobParams)
        self.assertIsInstance(policy.validate_explainer_job("audio", {"project": "demo", "model": "qwen3", "voice": "Aiden"}, voices), policy.ExplainerJobParams)
        self.assertIsInstance(policy.validate_explainer_job("audio", {"project": "demo", "model": "qwen3"}, voices), policy.ExplainerJobParams)
        self.assertIsInstance(policy.validate_explainer_job("render", {"project": "demo", "draft": True}, voices), policy.ExplainerJobParams)
        self.assertIsInstance(policy.validate_explainer_job("all", {"project": "demo", "model": "silma", "voice": "default", "draft": True}, voices), policy.ExplainerJobParams)
        self.assertIsInstance(policy.validate_explainer_job("review", {"project": "demo", "id": "v1"}, voices), policy.ExplainerJobParams)
        self.assertIsInstance(policy.validate_explainer_job("verify", {"project": "demo", "id": "v1"}, voices), policy.ExplainerJobParams)
        self.assertIsInstance(policy.validate_explainer_job("still", {"project": "demo", "id": "v1", "scene": "S01_intro"}, voices), policy.ExplainerJobParams)
        self.assertIsInstance(policy.validate_explainer_job("still", {"project": "demo", "id": "v1", "frame": 0}, voices), policy.ExplainerJobParams)

        bad_cases = [
            ("unknown", {"project": "demo"}),
            ("audio", "not-a-dict"),
            ("audio", {}),
            ("audio", {"project": "../evil"}),
            ("audio", {"project": "demo", "draft": True}),              # wrong kind field
            ("render", {"project": "demo", "voice": "af_heart"}),       # wrong kind field
            ("audio", {"project": "demo", "voice": "/tmp/clone.wav"}),  # never a path
            ("audio", {"project": "demo", "model": "silma", "voice": "/tmp/ar.wav"}),
            ("audio", {"project": "demo", "model": "silma", "voice": "af_heart"}),
            ("audio", {"project": "demo", "model": "qwen3", "voice": "af_heart"}),
            ("audio", {"project": "demo", "model": "kokoro", "voice": "Ryan"}),
            ("audio", {"project": "demo", "model": "kokoro", "voice": "default"}),
            ("audio", {"project": "demo", "voice": "Ryan"}),
            ("all", {"project": "demo", "voice": "Aiden"}),
            ("audio", {"project": "demo", "speed": float("nan")}),
            ("audio", {"project": "demo", "speed": True}),
            ("audio", {"project": "demo", "strict": "yes"}),
            ("audio", {"project": "demo", "ids": ["v1"] * (policy.MAX_SCRIPT_IDS + 1)}),
            ("render", {"project": "demo", "ids": ["../bad"]}),
            ("review", {"project": "demo"}),
            ("still", {"project": "demo", "id": "v1", "scene": "s01", "frame": 10}),
            ("still", {"project": "demo", "id": "v1", "scene": "-bad"}),
            ("still", {"project": "demo", "id": "v1", "frame": -1}),
            ("still", {"project": "demo", "id": "v1", "frame": True}),
            ("still", {"project": "demo", "id": "v1", "frame": policy.MAX_STILL_FRAME + 1}),
        ]
        for kind, raw in bad_cases:
            res = policy.validate_explainer_job(kind, raw, voices)
            self.assertIsInstance(res, policy.PolicyError, f"expected PolicyError for {kind}: {raw!r}")
        qwen_err = policy.validate_explainer_job("audio", {"project": "demo", "voice": "Ryan"}, voices)
        self.assertIsInstance(qwen_err, policy.PolicyError)
        self.assertIn("qwen3", qwen_err.message)

    def test_fuzz_scene_ids(self):
        rng = random.Random(9)
        alphabet = list("abcABC019_-./\\ \x00\n~$")
        seen = 0
        for _ in range(20000):
            s = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 6)))
            if policy.is_scene_id(s):
                seen += 1
                self.assertFalse(s.startswith("-"), s)
                self.assertNotIn("/", s)
                self.assertNotIn("..", s)
                self.assertTrue(s.isascii() and s.isprintable())
        self.assertGreater(seen, 100)

    def test_explainer_job_argv_puts_workdir_after_double_dash(self):
        p = policy.ExplainerJobParams(kind="all", project="demo", ids=("v1", "v2"), model="kokoro", voice="af_heart", speed=1.1, strict=True, draft=True)
        argv = policy.explainer_job_argv("/usr/bin/python3", Path("/skill"), Path("/wd/demo"), p, events_file="/ev.ndjson")
        self.assertEqual(argv[:6], ["/usr/bin/python3", "/skill/explainer.py", "all", "--events-file", "/ev.ndjson", "--strict"])
        sep = argv.index("--")
        self.assertEqual(argv[sep + 1:], ["/wd/demo", "v1", "v2"])

    def test_discriminated_union_schema_and_speak_only_schema(self):
        voices = ["af_heart", "am_adam"]
        speak_only = server.all_specs(False, voices=voices)["job_start"]
        self.assertEqual(speak_only.schema["properties"]["kind"]["const"], "speak")
        self.assertIs(speak_only.schema["properties"]["params"]["additionalProperties"], False)
        self.assertEqual(speak_only.schema["properties"]["params"]["properties"]["voice"]["enum"], voices)

        with_proj = server.all_specs(True, voices=voices)["job_start"]
        top_params = with_proj.schema["properties"]["params"]["properties"]
        self.assertTrue({"ids", "id", "draft", "model", "voice", "project", "text"}.issubset(top_params))
        self.assertEqual(top_params["model"]["enum"], list(policy.EXPLAINER_MODELS))
        self.assertEqual(top_params["voice"]["enum"], [*voices, *policy.QWEN3_VOICES, "default"])

        val = with_proj.validator()
        self.assertIsNone(toolspec.precheck(with_proj, {"kind": "render", "params": {"project": "demo", "draft": True}}, val))
        self.assertIsNone(toolspec.precheck(with_proj, {"kind": "still", "params": {"project": "demo", "id": "v1", "scene": "s01"}}, val))
        self.assertIsNotNone(toolspec.precheck(with_proj, {"kind": "render", "params": {"project": "demo", "text": "x"}}, val))
        self.assertIsNotNone(toolspec.precheck(with_proj, {"kind": "review", "params": {"project": "demo"}}, val))
        self.assertIsNotNone(toolspec.precheck(with_proj, {"kind": "speak", "params": {"project": "demo"}}, val))

        bad_all = toolspec.precheck(with_proj, {"kind": "all", "params": {"project": "demo", "id": "secret-val"}}, val)
        self.assertIsNotNone(bad_all)
        self.assertNotIn("oneOf", bad_all)
        self.assertNotIn("secret-val", bad_all)
        self.assertIn("id", bad_all)
        self.assertIn("allowed:", bad_all)
        self.assertIn("ids", bad_all)
        self.assertIn("kind='all'", bad_all)

        bad_rev = toolspec.precheck(with_proj, {"kind": "review", "params": {"project": "demo"}}, val)
        self.assertIsNotNone(bad_rev)
        self.assertIn("missing required fields: id", bad_rev)
        self.assertIn("kind='review'", bad_rev)


class RenderCase(support.TempHome, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.projects_root = self.home / "projects"
        self.proj_store = ProjectStore(self.projects_root)
        self.cli_runner = cli.CliRunner(skill_dir=SKILL, environ={"PATH": os.environ["PATH"], "HOME": str(self.home)},
                                        lock_dir=self.base, scratch_base=self.base / "cli", grace_s=1.0)
        self.ps = ProjectService(self.proj_store, self.cli_runner, Content(self.cli_runner), SKILL, self.home)
        self.ps.preflight()
        self.proj_store.create("demo")
        (self.projects_root / "demo/scripts").mkdir()
        (self.projects_root / "demo/scripts/demo.json").write_text(json.dumps({"title": "Demo", "scenes": [{"id": "s01", "narration": "Hi.", "visual": {"type": "title", "text": "Hi"}}]}))
        self.ev_modes = FakeExplainerModes()
        self.spk_modes = support.Modes(hold=0.2)
        self.svc = self.make_service(
            self.spk_modes,
            environ={"PATH": os.environ["PATH"], "HOME": str(self.home)},
            explainer_argv_builder=self.ev_modes.argv,
            project_store=self.proj_store,
            poll_s=0.05,
            grace_s=0.6,
        )
        self.srv = server.create_server(self.svc, self.ps)

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    async def wait_done(self, c, jid, timeout=15.0, progress_cb=None):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r = await c.call_tool("job_status", {"id": jid, "wait_s": 5}, progress_callback=progress_cb)
            st = sc(r)["job"]["state"]
            if st in ("succeeded", "failed", "cancelled"):
                return r
        self.fail(f"job {jid} did not finish")


class EndToEndRenderJobs(RenderCase):
    async def test_all_six_job_kinds_and_deliverables(self):
        async with Client(self.srv) as c:
            for kind, params, expect_kinds in [
                ("audio", {"project": "demo", "ids": ["demo"]}, {"wav", "json", "md"}),
                ("render", {"project": "demo", "ids": ["demo"], "draft": True}, {"mp4"}),
                ("all", {"project": "demo"}, {"wav", "json", "md", "mp4"}),
                ("still", {"project": "demo", "id": "demo", "scene": "s01"}, {"png"}),
                ("review", {"project": "demo", "id": "demo"}, {"contact-sheet"}),
                ("verify", {"project": "demo", "id": "demo"}, set()),
            ]:
                start = await c.call_tool("job_start", {"kind": kind, "params": params})
                self.assertFalse(start.is_error, sc(start))
                fin = await self.wait_done(c, sc(start)["job"]["id"])
                job = sc(fin)["job"]
                self.assertEqual(job["state"], "succeeded", (kind, job))
                self.assertEqual({a["kind"] for a in job["artifacts"]}, expect_kinds, kind)
                links = [item for item in fin.content if item.type == "resource_link"]
                self.assertEqual(len(links), len(job["artifacts"]), kind)
                imgs = [item for item in fin.content if item.type == "image"]
                if kind in ("still", "review"):
                    self.assertEqual(len(imgs), 1, kind)
                    raw = base64.b64decode(imgs[0].data)
                    self.assertTrue(raw.startswith(PNG_MAGIC))
                    self.assertLessEqual(len(raw), policy.EMBED_PNG_MAX_BYTES)
                else:
                    self.assertEqual(len(imgs), 0, kind)

    async def test_large_png_downscaled_to_under_1mb_via_ffmpeg(self):
        self.ev_modes.mode = "large-png"
        async with Client(self.srv) as c:
            start = await c.call_tool("job_start", {"kind": "still", "params": {"project": "demo", "id": "demo", "frame": 15}})
            fin = await self.wait_done(c, sc(start)["job"]["id"])
            raw_path = Path(sc(fin)["job"]["artifacts"][0]["path"])
            self.assertGreater(raw_path.stat().st_size, policy.EMBED_PNG_MAX_BYTES)
            imgs = [item for item in fin.content if item.type == "image"]
            self.assertEqual(len(imgs), 1)
            embedded = base64.b64decode(imgs[0].data)
            self.assertTrue(embedded.startswith(PNG_MAGIC))
            self.assertLessEqual(len(embedded), policy.EMBED_PNG_MAX_BYTES)

    async def test_huge_claimed_png_keeps_job_and_link_but_withholds_image(self):
        self.ev_modes.mode = "huge-png"
        async with Client(self.srv) as c:
            start = await c.call_tool("job_start", {"kind": "still", "params": {"project": "demo", "id": "demo", "frame": 15}})
            fin = await self.wait_done(c, sc(start)["job"]["id"])
            self.assertEqual(sc(fin)["job"]["state"], "succeeded")
            self.assertEqual([i.type for i in fin.content if i.type == "image"], [])
            self.assertEqual(len([i for i in fin.content if i.type == "resource_link"]), 1)
            self.assertTrue(any(i.type == "text" and "[too_large]" in i.text for i in fin.content))

    async def test_verify_not_ready_and_events_progress_and_waiting_lock(self):
        events_seen = []

        async def on_prog(progress, total, message):
            events_seen.append((progress, total, message))

        os.makedirs(self.base, mode=0o700, exist_ok=True)
        env = {**os.environ, "NARRATE_LOCK_DIR": str(self.base)}
        holder = None
        try:
            async with Client(self.srv) as c:
                self.ev_modes.mode = "not-ready"
                r = await c.call_tool("job_start", {"kind": "verify", "params": {"project": "demo", "id": "demo"}})
                fin = await self.wait_done(c, sc(r)["job"]["id"])
                self.assertEqual((sc(fin)["job"]["state"], sc(fin)["job"]["error"]["code"]), ("failed", "not_ready"))

                # Hold real heavy.lock while running render with --fake-lock and --events progress
                self.ev_modes.mode = "ok"
                self.ev_modes.lock = True
                self.ev_modes.delay = 0.25
                holder = subprocess.Popen([sys.executable, str(support.FAKE), "--mode", "lock", "--out", str(self.home / "hold.wav")],
                                          stdin=subprocess.DEVNULL, start_new_session=True, env=env, cwd=self.home)
                self.assertTrue(await until(lambda: lockwatch.read_holder(self.base / "heavy.lock") is not None, 15))
                r = await c.call_tool("job_start", {"kind": "render", "params": {"project": "demo"}})
                self.assertFalse(r.is_error, sc(r))
                jid = sc(r)["job"]["id"]
                self.assertTrue(await until(lambda: (self.svc.store.load(jid) or {}).get("state") == "waiting_lock", 10))
                os.killpg(holder.pid, signal.SIGKILL)
                holder.wait()
                fin = await self.wait_done(c, jid, progress_cb=on_prog)
                self.assertEqual(sc(fin)["job"]["state"], "succeeded")
                self.assertTrue(events_seen, "expected MCP progress notifications")
                self.assertTrue(any(tot == 10.0 for _, tot, _ in events_seen), events_seen)
        finally:
            if holder is not None and holder.poll() is None:
                os.killpg(holder.pid, signal.SIGKILL)
                holder.wait()

    async def test_cancel_mid_render_reaps_grandchildren(self):
        self.ev_modes.mode = "hang-grandchild"
        async with Client(self.srv) as c:
            r = await c.call_tool("job_start", {"kind": "render", "params": {"project": "demo"}})
            jid = sc(r)["job"]["id"]
            jd = self.root / jid
            self.assertTrue(await until(lambda: (jd / "tmp/gc.pid").exists(), 15))
            gc = int((jd / "tmp/gc.pid").read_text())
            self.assertTrue(pid_alive(gc))
            can = await c.call_tool("job_cancel", {"id": jid})
            self.assertEqual(sc(can)["job"]["state"], "cancelled")
            self.assertTrue(await until(lambda: not pid_alive(gc), 15), "grandchild survived cancel")


class SecurityAndCaps(RenderCase):
    async def test_symlinks_rejected_pre_dispatch_and_at_spawn_and_internal_dir_link(self):
        outside = self.home / "outside.png"
        outside.write_bytes(PNG_MAGIC + b"\x00" * 100)
        os.symlink(outside, self.projects_root / "demo/bad.png")
        async with Client(self.srv) as c:
            r = await c.call_tool("job_start", {"kind": "still", "params": {"project": "demo", "id": "demo"}})
            self.assertTrue(r.is_error)
            self.assertEqual(sc(r)["error"]["code"], "workdir_invalid")
            (self.projects_root / "demo/bad.png").unlink()

            # Plant symlink while queued behind a running speak job (TOCTOU scan before spawn)
            self.spk_modes.hold = 0.6
            s1 = await c.call_tool("job_start", {"kind": "speak", "params": {"text": "hold queue"}})
            r2 = await c.call_tool("job_start", {"kind": "render", "params": {"project": "demo"}})
            self.assertFalse(r2.is_error, sc(r2))
            os.symlink(outside, self.projects_root / "demo/toctou.png")
            fin = await self.wait_done(c, sc(r2)["job"]["id"])
            self.assertEqual((sc(fin)["job"]["state"], sc(fin)["job"]["error"]["code"]), ("failed", "workdir_invalid"))
            await self.wait_done(c, sc(s1)["job"]["id"])

        # Internal directory symlink inside workdir: out -> scripts
        scripts_real = self.projects_root / "demo/scripts/demo.json"
        out_link = self.projects_root / "demo/out"
        os.symlink(self.projects_root / "demo/scripts", out_link)
        self.assertIsNone(artifacts.verify_project_artifact(self.projects_root / "demo", "json", out_link / "demo.json"))
        self.assertIsNotNone(artifacts.verify_project_artifact(self.projects_root / "demo", "json", scripts_real))

    async def test_tampered_missing_done_and_bad_artifacts(self):
        async with Client(self.srv) as c:
            # 1) Exit 0 without `done`
            self.ev_modes.mode = "no-done"
            r = await c.call_tool("job_start", {"kind": "render", "params": {"project": "demo"}})
            fin = await self.wait_done(c, sc(r)["job"]["id"])
            self.assertEqual((sc(fin)["job"]["state"], sc(fin)["job"]["error"]["code"]), ("failed", "render_failed"))

            # 2) Bad artifact header
            self.ev_modes.mode = "bad-artifact"
            r = await c.call_tool("job_start", {"kind": "render", "params": {"project": "demo"}})
            fin = await self.wait_done(c, sc(r)["job"]["id"])
            self.assertEqual((sc(fin)["job"]["state"], sc(fin)["job"]["error"]["code"]), ("failed", "render_failed"))

            # 3) Symlink artifact
            self.ev_modes.mode = "symlink-artifact"
            r = await c.call_tool("job_start", {"kind": "render", "params": {"project": "demo"}})
            fin = await self.wait_done(c, sc(r)["job"]["id"])
            self.assertEqual((sc(fin)["job"]["state"], sc(fin)["job"]["error"]["code"]), ("failed", "render_failed"))
            (self.projects_root / "demo/out/demo.mp4").unlink()

            # 4) Tampered after succeeding -> withheld and path not in TextContent
            self.ev_modes.mode = "ok"
            r = await c.call_tool("job_start", {"kind": "render", "params": {"project": "demo"}})
            fin = await self.wait_done(c, sc(r)["job"]["id"])
            self.assertEqual(sc(fin)["job"]["state"], "succeeded", sc(fin))
            mp4 = Path(sc(fin)["job"]["artifacts"][0]["path"])
            mp4.write_bytes(b"corrupted" * 20)
            after = await c.call_tool("job_status", {"id": sc(fin)["job"]["id"]})
            self.assertTrue(after.is_error)
            self.assertEqual(sc(after)["error"]["code"], "internal")
            self.assertNotIn(str(mp4), after.content[0].text)

    async def test_global_active_cap_across_servers_and_orphan_reaping(self):
        # Two services sharing one job store, queue_cap=4 each, global_cap=5
        svc1 = self.make_service(support.Modes(hold=0.8), queue_cap=4, global_cap=5, poll_s=0.05)
        svc2 = self.make_service(support.Modes(hold=0.8), queue_cap=4, global_cap=5, poll_s=0.05)
        # Seed a dead-owner non-terminal orphan record: it must be reaped rather than eating cap
        svc1.store.ensure_root()
        dead = svc1.store.create("speak", {"voice": "af_heart", "speed": 1.0, "lang": "en", "chars": 1}, "x",
                                 {"pid": 2**22 + 99, "started": None}, time.time())
        dead = jobs.transition(dead, jobs.JobState.RUNNING, now=time.time(), stage="starting", began=time.time())
        svc1.store.save(dead)

        async with Client(server.create_server(svc1)) as c1, Client(server.create_server(svc2)) as c2:
            for _ in range(3):
                r = await c1.call_tool("job_start", {"kind": "speak", "params": {"text": "a"}})
                self.assertFalse(r.is_error, sc(r))
            for _ in range(2):
                r = await c2.call_tool("job_start", {"kind": "speak", "params": {"text": "b"}})
                self.assertFalse(r.is_error, sc(r))
            self.assertEqual(svc1.store.load(dead["id"])["state"], "failed")
            over = await c2.call_tool("job_start", {"kind": "speak", "params": {"text": "over"}})
            self.assertTrue(over.is_error)
            self.assertEqual(sc(over)["error"]["code"], "queue_full")

    async def test_renders_not_starved_by_queued_speak_jobs(self):
        self.spk_modes.hold = 0.35
        self.ev_modes.delay = 0.05
        async with Client(self.srv) as c:
            j1 = sc(await c.call_tool("job_start", {"kind": "speak", "params": {"text": "first"}}))["job"]["id"]
            self.assertTrue(await until(lambda: (self.svc.store.load(j1) or {}).get("state") in ("running", "waiting_lock"), 5))
            j2 = sc(await c.call_tool("job_start", {"kind": "speak", "params": {"text": "second"}}))["job"]["id"]
            j3 = sc(await c.call_tool("job_start", {"kind": "speak", "params": {"text": "third"}}))["job"]["id"]
            jr = sc(await c.call_tool("job_start", {"kind": "render", "params": {"project": "demo"}}))["job"]["id"]
            for jid in (j1, j2, j3, jr):
                await self.wait_done(c, jid)
            rec_r = self.svc.store.load(jr)
            rec_3 = self.svc.store.load(j3)
            # Class-alternation: render ran right after j1, ahead of the third speak job.
            self.assertLess(rec_r["began"], rec_3["began"], (rec_r, rec_3))


@unittest.skipUnless(os.environ.get("SMOKE") == "1", "SMOKE=1 runs one real explainer draft render (Chromium+TTS, alone)")
class SmokeRender(unittest.IsolatedAsyncioTestCase):
    async def test_real_draft_render(self):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="nm-smoke-") as tmp:
            root = Path(os.path.realpath(tmp))
            home = Path(os.environ["HOME"])
            svc = server.default_service(home=home)
            svc.store = jobs.JobStore(root / "jobs")
            cli_runner = cli.CliRunner(skill_dir=SKILL, environ=svc.environ, lock_dir=svc.lock_dir, scratch_base=root / "cli")
            ps = ProjectService(ProjectStore(root / "projects"), cli_runner, Content(cli_runner), SKILL, home)
            ps.preflight()
            async with Client(server.create_server(svc, ps)) as c:
                init_r = await c.call_tool("project_init", {"name": "smoke"})
                self.assertFalse(init_r.is_error, sc(init_r))
                start = await c.call_tool("job_start", {"kind": "all", "params": {"project": "smoke", "draft": True}})
                self.assertFalse(start.is_error, sc(start))
                jid = sc(start)["job"]["id"]
                end = time.monotonic() + 600
                while time.monotonic() < end:
                    r = await c.call_tool("job_status", {"id": jid, "wait_s": 25})
                    if sc(r)["job"]["state"] in ("succeeded", "failed", "cancelled"):
                        break
                self.assertEqual(sc(r)["job"]["state"], "succeeded", sc(r))


if __name__ == "__main__":
    unittest.main()
