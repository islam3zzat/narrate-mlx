"""The project tools end to end: in-memory MCP client, the real server module, the REAL explainer-video CLI (zero GPU, no Chrome:
no fixture has a mermaid scene, because `check` starts headless Chrome for those). Skipped when node_modules is missing."""
import asyncio
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import Client
from mcp_types import ElicitResult

import support
import cli
import policy
import project_tools
import projects
import server
from content import Content
from project_tools import ProjectService
from projects import ProjectStore, sha256_hex
from support import pid_alive, until

SKILL = support.REPO / "skills/explainer-video"
HAVE_CLI = (SKILL / "node_modules/.bin/tsx").exists() and shutil.which("node") is not None
PLAIN = json.loads((SKILL / "tests/cli_fixtures/plain/scripts/demo.json").read_text())
UNEXPANDED = "zzcommonlyunknownword"


def sc(r):
    return r.structured_content


class ToolsCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nm")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.base = self.home / ".cache/narrate-mlx"
        self.pfile = self.tmp / "global-pronounce.json"
        self.environ = {"PATH": os.environ["PATH"], "HOME": str(self.home), "EXPLAINER_PRONOUNCE_FILE": str(self.pfile)}
        self.svc = server.Service(root=self.base / "jobs", lock_dir=self.base, home=self.home, environ=self.environ, speak_dir=None, uv=None, voices=["af_heart"])
        self.runner = cli.CliRunner(skill_dir=SKILL, environ=self.environ, lock_dir=self.base, scratch_base=self.base / "cli", grace_s=1)
        self.ps = ProjectService(ProjectStore(self.tmp / "projects"), self.runner, Content(self.runner), SKILL, self.home)
        self.ps.preflight()
        self.srv = server.create_server(self.svc, self.ps)
        self.root = self.ps.store.root

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # debug mode logs every subprocess

    async def call(self, c, name, args=None):
        return await c.call_tool(name, args or {})

    def proj_files(self, name="demo"):
        return sorted(p.name for p in (self.root / name / "scripts").iterdir())


@unittest.skipUnless(HAVE_CLI, "needs node_modules (tsx) and node")
class RealCli(ToolsCase):
    async def make_plain_project(self, c, name="demo"):
        r = await self.call(c, "project_init", {"name": name})
        self.assertFalse(r.is_error, r.content)
        st = sc(await self.call(c, "project_status", {"project": name}))["data"]
        sha = st["scripts"][0]["sha256"]
        r = await self.call(c, "script_write", {"project": name, "id": "example", "script": PLAIN, "expected_sha256": sha})  # the template has a mermaid scene
        self.assertFalse(r.is_error, sc(r))
        return sc(r)["data"]["sha256"]

    async def test_advertised_with_strict_schemas_and_hints(self):
        async with Client(self.srv) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
        self.assertEqual(set(tools), set(server.all_specs(True)))
        for name, t in tools.items():
            self.assertFalse(t.input_schema.get("additionalProperties"), name)
            self.assertIn("ok", t.output_schema["properties"], name)
        ro = {"projects_list", "project_status", "script_get", "script_check", "styles_list", "visuals_list", "schema_get", "features", "pronounce_list",
              "project_file_get", "job_status", "jobs_list"}
        for name, t in tools.items():
            self.assertEqual(bool(t.annotations.read_only_hint), name in ro, name)
        self.assertTrue(tools["script_write"].annotations.destructive_hint)
        self.assertFalse(tools["project_init"].annotations.idempotent_hint)
        self.assertEqual(tools["script_write"].input_schema["required"], ["project", "id", "script", "expected_sha256"])
        self.assertEqual(tools["script_check"].input_schema["properties"]["ids"]["maxItems"], 50)

    async def test_init_status_get_write_check_conflict(self):
        async with Client(self.srv) as c:
            self.assertEqual(sc(await self.call(c, "projects_list"))["data"]["projects"], [])
            sha = await self.make_plain_project(c)
            self.assertEqual(sc(await self.call(c, "projects_list"))["data"]["projects"], [{"name": "demo", "scripts": 1}])
            st = sc(await self.call(c, "project_status", {"project": "demo"}))["data"]
            self.assertEqual(st["scripts"], [{"id": "example", "bytes": (self.root / "demo/scripts/example.json").stat().st_size, "sha256": sha}])
            self.assertTrue(any(f["name"] == "scripts" and f["kind"] == "dir" for f in st["files"]))
            got = sc(await self.call(c, "script_get", {"project": "demo", "id": "example"}))["data"]
            self.assertEqual((got["sha256"], got["script"], got["untrusted"]), (sha, PLAIN, ["script"]))
            self.assertEqual(sha256_hex((self.root / "demo/scripts/example.json").read_bytes()), sha)
            # the file is the canonical ASCII serialization
            raw = (self.root / "demo/scripts/example.json").read_bytes()
            self.assertEqual(raw, (json.dumps(PLAIN, ensure_ascii=True, indent=2) + "\n").encode())
            chk = sc(await self.call(c, "script_check", {"project": "demo"}))["data"]
            self.assertTrue(chk["ok"])
            self.assertEqual(chk["videos"]["example"]["scenes"], 2)
            self.assertTrue(any(w["scene"] == "s02" for w in chk["warnings"]))
            # edit with the right hash, then replay the stale one
            edited = json.loads(json.dumps(PLAIN))
            edited["title"] = "Edited"
            r = await self.call(c, "script_write", {"project": "demo", "id": "example", "script": edited, "expected_sha256": sha})
            self.assertFalse(r.is_error, sc(r))
            new = sc(r)["data"]["sha256"]
            self.assertNotEqual(new, sha)
            r = await self.call(c, "script_write", {"project": "demo", "id": "example", "script": PLAIN, "expected_sha256": sha})
            self.assertTrue(r.is_error)
            self.assertEqual(sc(r)["error"]["code"], "conflict")
            self.assertEqual(json.loads((self.root / "demo/scripts/example.json").read_text())["title"], "Edited")
            # create-only: null must not exist
            r = await self.call(c, "script_write", {"project": "demo", "id": "second", "script": PLAIN, "expected_sha256": None})
            self.assertFalse(r.is_error, sc(r))
            r = await self.call(c, "script_write", {"project": "demo", "id": "second", "script": PLAIN, "expected_sha256": None})
            self.assertEqual(sc(r)["error"]["code"], "conflict")
            self.assertEqual(self.proj_files(), ["example.json", "second.json"])
            only = sc(await self.call(c, "script_check", {"project": "demo", "ids": ["second"]}))["data"]
            self.assertEqual(list(only["videos"]), ["second"])
            r = await self.call(c, "script_check", {"project": "demo", "ids": ["nope"]})
            self.assertEqual(sc(r)["error"]["code"], "not_found")

    async def test_invalid_script_is_not_written_and_reports_where(self):
        async with Client(self.srv) as c:
            sha = await self.make_plain_project(c)
            bad = json.loads(json.dumps(PLAIN))
            bad["scenes"][1]["visual"] = {"type": "nonsense"}
            before = (self.root / "demo/scripts/example.json").read_bytes()
            r = await self.call(c, "script_write", {"project": "demo", "id": "example", "script": bad, "expected_sha256": sha})
            self.assertTrue(r.is_error)
            self.assertEqual(sc(r)["error"]["code"], "script_invalid")
            errs = sc(r)["data"]["check"]["errors"]
            self.assertEqual((errs[0]["video"], errs[0]["scene"]), ("example", "s02"))
            self.assertEqual((self.root / "demo/scripts/example.json").read_bytes(), before)
            self.assertEqual(self.proj_files(), ["example.json"])
            r = await self.call(c, "script_write", {"project": "demo", "id": "brandnew", "script": bad, "expected_sha256": None})
            self.assertEqual(sc(r)["error"]["code"], "script_invalid")
            self.assertEqual(self.proj_files(), ["example.json"])  # a new invalid script is not created either

    async def test_write_limits(self):
        async with Client(self.srv) as c:
            sha = await self.make_plain_project(c)
            big = json.loads(json.dumps(PLAIN))
            big["scenes"][0]["narration"] = "x" * (policy.MAX_SCRIPT_BYTES + 10)
            r = await self.call(c, "script_write", {"project": "demo", "id": "example", "script": big, "expected_sha256": sha})
            self.assertEqual(sc(r)["error"]["code"], "too_large")
            deep = cur = {}
            for _ in range(40):
                cur["a"] = {}
                cur = cur["a"]
            r = await self.call(c, "script_write", {"project": "demo", "id": "example", "script": deep, "expected_sha256": sha})
            self.assertEqual(sc(r)["error"]["code"], "invalid_params")
            bad = json.loads(json.dumps(PLAIN))
            bad["title"] = "lone \ud800 surrogate"
            r = await self.call(c, "script_write", {"project": "demo", "id": "example", "script": bad, "expected_sha256": sha})
            self.assertEqual(sc(r)["error"]["code"], "invalid_params")
            for body in ([1], "text", 3, None):
                r = await self.call(c, "script_write", {"project": "demo", "id": "example", "script": body, "expected_sha256": sha})
                self.assertEqual(sc(r)["error"]["code"], "invalid_params")
            self.assertEqual((self.root / "demo/scripts/example.json").read_bytes(), (json.dumps(PLAIN, ensure_ascii=True, indent=2) + "\n").encode())

    def test_serialize_script_edge_cases(self):
        self.assertIsInstance(project_tools.serialize_script({"a": "é"}), bytes)
        self.assertEqual(project_tools.serialize_script({"a": "é"}), b'{\n  "a": "\\u00e9"\n}\n')
        for bad in (float("nan"), float("inf")):
            self.assertTrue(project_tools.serialize_script({"a": bad}).is_error)
        self.assertTrue(project_tools.serialize_script({"a": {1, 2}}).is_error)
        self.assertTrue(project_tools.serialize_script({"\ud800": 1}).is_error)
        self.assertTrue(project_tools.serialize_script({"a": [[[[]]]] * 3}) is not None)

    async def test_input_validation_never_reaches_the_file_system(self):
        async with Client(self.srv) as c:
            await self.make_plain_project(c)
            cases = [("project_status", {"project": "../demo"}), ("project_status", {"project": "Demo"}), ("project_status", {"project": "demo/"}),
                     ("script_get", {"project": "demo", "id": "../example"}), ("script_get", {"project": "demo", "id": "example.json"}),
                     ("script_write", {"project": "demo", "id": "-x", "script": {}, "expected_sha256": None}),
                     ("script_write", {"project": "demo", "id": "x", "script": {}, "expected_sha256": "ABC"}),
                     ("script_write", {"project": "demo", "id": "x", "script": {}}),
                     ("script_check", {"project": "demo", "ids": ["a"] * 51}), ("script_check", {"project": "demo", "ids": ["../x"]}),
                     ("script_check", {"project": "demo", "extra": 1}), ("project_init", {"name": "-rf"}), ("project_init", {"name": "ok", "lang": "fr"}),
                     ("project_init", {"name": "ok", "style": "../../x"}), ("styles_list", {"name": "a b"}), ("visuals_list", {"type": "../x"}),
                     ("schema_get", {"kind": "other"}), ("schema_get", {}), ("projects_list", {"x": 1}), ("pronounce_set", {"word": "ok", "spoken": "x", "scope": "everywhere"})]
            for name, args in cases:
                r = await self.call(c, name, args)
                self.assertTrue(r.is_error and sc(r)["error"]["code"] == "invalid_params", (name, args, sc(r)))
            self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".locks", "demo"] if (self.root / ".locks").exists() else ["demo"])

    async def test_unknown_project_and_symlinks(self):
        async with Client(self.srv) as c:
            r = await self.call(c, "project_status", {"project": "ghost"})
            self.assertEqual(sc(r)["error"]["code"], "not_found")
            await self.make_plain_project(c)
            (self.root / "demo/ledger.json").symlink_to(self.tmp)
            # Write and CLI tools fail closed on any symlink inside the project, as does reading the symlink itself
            for name, args in (("script_check", {"project": "demo"}),
                               ("pronounce_list", {"project": "demo"}),
                               ("project_file_get", {"project": "demo", "area": "ledger"})):
                r = await self.call(c, name, args)
                self.assertEqual(sc(r)["error"]["code"], "workdir_invalid", name)
            # Inspection & unaffected regular files stay readable read-only, with offending path reported
            plist = sc(await self.call(c, "projects_list"))["data"]["projects"]
            self.assertEqual(plist[0]["name"], "demo")
            self.assertIn("ledger.json is a symlink", plist[0]["problem"])
            pst = sc(await self.call(c, "project_status", {"project": "demo"}))["data"]
            self.assertTrue(pst["read_only"])
            self.assertIn("ledger.json is a symlink", pst["problem"])
            self.assertEqual([s["id"] for s in pst["scripts"]], ["example"])
            self.assertIn({"name": "ledger.json", "kind": "symlink"}, pst["files"])
            sget = sc(await self.call(c, "script_get", {"project": "demo", "id": "example"}))
            self.assertTrue(sget["ok"])
            self.assertEqual(sget["data"]["id"], "example")

            (self.root / "demo/ledger.json").unlink()
            (self.root / "linked").symlink_to(self.root / "demo")
            for name, args in (("project_status", {"project": "linked"}),
                               ("script_get", {"project": "linked", "id": "example"}),
                               ("project_file_get", {"project": "linked", "area": "scripts", "name": "example"})):
                r = await self.call(c, name, args)
                self.assertEqual(sc(r)["error"]["code"], "workdir_invalid", name)
            self.assertEqual([p["name"] for p in sc(await self.call(c, "projects_list"))["data"]["projects"]], ["demo"])  # the link is not listed

            # Control / ANSI / bidi chars in an offending symlink filename are stripped in projects_list, project_status, and errors
            (self.root / "linked").unlink()
            bad_sym = self.root / "demo" / "bad\x1b[31m\u202esym"
            bad_sym.symlink_to(self.tmp)
            try:
                pl_bad = sc(await self.call(c, "projects_list"))["data"]["projects"][0]["problem"]
                ps_bad = sc(await self.call(c, "project_status", {"project": "demo"}))["data"]["problem"]
                chk_bad = sc(await self.call(c, "script_check", {"project": "demo"}))["error"]["message"]
                for msg in (pl_bad, ps_bad, chk_bad):
                    self.assertNotIn("\x1b", msg)
                    self.assertNotIn("\u202e", msg)
            finally:
                bad_sym.unlink()

    async def test_init_options_and_failures(self):
        async with Client(self.srv) as c:
            r = await self.call(c, "project_init", {"name": "arabic", "lang": "ar"})
            self.assertFalse(r.is_error, sc(r))
            self.assertEqual(json.loads((self.root / "arabic/scripts/example.json").read_text())["language"], "ar")
            r = await self.call(c, "project_init", {"name": "styled", "style": "quick-brief"})
            self.assertFalse(r.is_error, sc(r))
            self.assertEqual(json.loads((self.root / "styled/scripts/example.json").read_text())["style"], "quick-brief")
            r = await self.call(c, "project_init", {"name": "arabic"})
            self.assertEqual(sc(r)["error"]["code"], "project_exists")
            r = await self.call(c, "project_init", {"name": "nostyle", "style": "no-such-style"})
            self.assertEqual(sc(r)["error"]["code"], "not_found")
            self.assertFalse((self.root / "nostyle").exists())
            r = await self.call(c, "project_init", {"name": "arstyle", "lang": "ar", "style": "quick-brief"})
            self.assertEqual(sc(r)["error"]["code"], "invalid_params")
            self.assertFalse((self.root / "arstyle").exists())

    async def test_styles_visuals_schema_features_and_caching(self):
        calls = []
        orig = self.runner.explainer

        async def spy(cmd, *a, **kw):
            calls.append(cmd)
            return await orig(cmd, *a, **kw)
        self.runner.explainer = spy
        async with Client(self.srv) as c:
            names = [s["name"] for s in sc(await self.call(c, "styles_list"))["data"]["styles"]]
            self.assertIn("quick-brief", names)
            one = sc(await self.call(c, "styles_list", {"name": "quick-brief"}))["data"]
            self.assertEqual(one["style"]["name"], "quick-brief")
            self.assertIn("quick", one["playbook_untrusted"].lower())
            self.assertEqual(one["untrusted"], ["playbook_untrusted"])
            self.assertEqual(sc(await self.call(c, "styles_list", {"name": "nope"}))["error"]["code"], "not_found")
            allv = sc(await self.call(c, "visuals_list"))["data"]["types"]
            self.assertIn("title", [t["type"] for t in allv])
            one = sc(await self.call(c, "visuals_list", {"type": "title"}))["data"]["type"]
            self.assertEqual(set(one), {"type", "fields", "use", "rules", "capabilities"})
            self.assertEqual(sc(await self.call(c, "visuals_list", {"type": "nope"}))["error"]["code"], "not_found")
            before = len(calls)
            s1 = sc(await self.call(c, "schema_get", {"kind": "script"}))["data"]["schema"]
            s2 = sc(await self.call(c, "schema_get", {"kind": "script"}))["data"]["schema"]
            st = sc(await self.call(c, "schema_get", {"kind": "style"}))["data"]["schema"]
            self.assertEqual(s1, s2)
            self.assertEqual(calls[before:].count("schema"), 2)  # script once (cached), style once
            self.assertIn("scenes", s1["properties"])
            self.assertIn("bounds", st["properties"])
            feats = sc(await self.call(c, "features"))["data"]["features"]
            self.assertTrue(feats["transcripts"]["enabled"])
            self.assertTrue(feats["mcp"]["enabled"])
            self.assertFalse(feats["svg"]["enabled"])

    async def test_pronounce_project_scope_and_list(self):
        async with Client(self.srv) as c:
            await self.make_plain_project(c)
            r = await self.call(c, "pronounce_set", {"word": "ZQXV", "spoken": "zee quix", "scope": "project", "project": "demo"})
            self.assertFalse(r.is_error, sc(r))
            d = sc(r)["data"]
            self.assertEqual((d["affects"], d["previous"], d["target"]), (["example/s01"], None, str(self.root / "demo/pronounce.json")))
            self.assertFalse(self.pfile.exists())  # project scope never touches the global file
            lst = sc(await self.call(c, "pronounce_list", {"project": "demo"}))["data"]
            self.assertEqual(lst["project"]["entries"], {"ZQXV": "zee quix"})
            self.assertEqual(lst["global"]["entries"], {})
            r = await self.call(c, "pronounce_set", {"word": "ZQXV", "spoken": "zee two", "scope": "project", "project": "demo"})
            self.assertEqual(sc(r)["data"]["previous"], "zee quix")
            r = await self.call(c, "pronounce_remove", {"word": "ZQXV", "scope": "project", "project": "demo"})
            self.assertFalse(r.is_error, sc(r))
            r = await self.call(c, "pronounce_remove", {"word": "ZQXV", "scope": "project", "project": "demo"})
            self.assertTrue(r.is_error)
            self.assertEqual(json.loads((self.root / "demo/pronounce.json").read_text()), {})
            r = await self.call(c, "pronounce_set", {"word": "ZQXV", "spoken": "x", "scope": "project"})
            self.assertEqual(sc(r)["error"]["code"], "invalid_params")  # project scope needs a project
            for word, spoken in (("1234", "x"), ("a b", "x"), ("ok", "a\nb"), ("ok", "«x»"), ("-r", "x")):
                r = await self.call(c, "pronounce_set", {"word": word, "spoken": spoken, "scope": "project", "project": "demo"})
                self.assertEqual(sc(r)["error"]["code"], "invalid_params", (word, spoken))

    async def test_concurrent_project_pronounce_writes_lose_nothing(self):
        async with Client(self.srv) as c:
            await self.make_plain_project(c)
            rs = await asyncio.gather(*[self.call(c, "pronounce_set", {"word": f"Wd{i}", "spoken": f"w {i}", "scope": "project", "project": "demo"}) for i in range(8)])
            self.assertFalse(any(r.is_error for r in rs), [sc(r) for r in rs])
            self.assertEqual(len(json.loads((self.root / "demo/pronounce.json").read_text())), 8)

    async def test_two_script_writes_at_once_exactly_one_wins(self):
        async with Client(self.srv) as c:
            sha = await self.make_plain_project(c)
            a, b = json.loads(json.dumps(PLAIN)), json.loads(json.dumps(PLAIN))
            a["title"], b["title"] = "A", "B"
            ra, rb = await asyncio.gather(*[self.call(c, "script_write", {"project": "demo", "id": "example", "script": s, "expected_sha256": sha}) for s in (a, b)])
            self.assertEqual(sorted([bool(ra.is_error), bool(rb.is_error)]), [False, True])
            loser = ra if ra.is_error else rb
            self.assertEqual(sc(loser)["error"]["code"], "conflict")
            self.assertEqual(self.proj_files(), ["example.json"])

    async def test_errors_are_envelopes_and_cli_text_is_only_detail(self):
        async with Client(self.srv) as c:
            await self.make_plain_project(c)
            shutil.rmtree(self.root / "demo/scripts")
            r = await self.call(c, "script_check", {"project": "demo"})
            self.assertTrue(r.is_error)
            e = sc(r)["error"]
            self.assertEqual(e["code"], "workdir_invalid")
            self.assertFalse(sc(r)["ok"])
            self.assertEqual(e["message"], project_tools.CLI_MESSAGES["workdir_invalid"])  # fixed text; the CLI's own words are `detail`
            self.assertIn("no scripts", e["detail"])

    async def test_script_get_rejects_nan_and_styles_sanitizes_playbook_and_errors(self):
        async with Client(self.srv) as c:
            await self.make_plain_project(c)
            # NaN/Infinity in a script file returns script_invalid with sha256 rather than turning into JSON null
            (self.root / "demo/scripts/nan.json").write_text('{"a": NaN}\n')
            r = await self.call(c, "script_get", {"project": "demo", "id": "nan"})
            self.assertEqual(sc(r)["error"]["code"], "script_invalid")
            self.assertIn("sha256", sc(r)["data"])
            (self.root / "demo/scripts/nan.json").unlink()

            # Project style playbook: ANSI/control/bidi stripped while newlines remain; hardlinked playbook withheld
            sdir = self.root / "demo/styles"
            sdir.mkdir()
            sdef = json.loads((SKILL / "styles/quick-brief.json").read_text())
            sdef["name"] = "custom"
            (sdir / "custom.json").write_text(json.dumps(sdef))
            (sdir / "custom.md").write_text("# Title\r\n\x1b[31mBody\x07\u202e!\n")
            one = sc(await self.call(c, "styles_list", {"project": "demo", "name": "custom"}))["data"]
            self.assertEqual(one["playbook_untrusted"], "# Title\n[31mBody!\n")

            outside = self.tmp / "outside.md"
            outside.write_text("# Secret\n")
            (sdir / "custom.md").unlink()
            os.link(outside, sdir / "custom.md")
            linked = await self.call(c, "styles_list", {"project": "demo", "name": "custom"})
            self.assertEqual(sc(linked)["error"]["code"], "workdir_invalid")
            # Direct _playbook defense-in-depth also refuses hardlinks
            ustyles = self.home / ".config/explainer-video/styles"
            ustyles.mkdir(parents=True)
            os.link(outside, ustyles / "hard.md")
            self.assertEqual(self.ps._playbook(str(ustyles / "hard.md"), None), (None, False))
            (sdir / "custom.md").unlink()
            (sdir / "custom.json").unlink()

            # Broken project style JSON or missing playbook returns script_invalid (not internal)
            (sdir / "broken.json").write_text("{bad")
            (sdir / "broken.md").write_text("# ok\n")
            r = await self.call(c, "styles_list", {"project": "demo"})
            self.assertEqual(sc(r)["error"]["code"], "script_invalid")
            (sdir / "broken.json").unlink()
            r = await self.call(c, "styles_list", {"project": "demo"})
            self.assertFalse(r.is_error)
            (sdir / "nomb.json").write_text(json.dumps(sdef | {"name": "nomb"}))
            r = await self.call(c, "styles_list", {"project": "demo"})
            self.assertEqual(sc(r)["error"]["code"], "script_invalid")

    async def test_server_sigterm_stops_inflight_cli_calls_and_cleans_scratch(self):
        skill = self.tmp / "fake-skill"
        skill.mkdir()
        (skill / "explainer.py").write_text(
            "import os, signal, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "cmd = sys.argv[1]\n"
            "if cmd == 'check':\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "    gc = subprocess.Popen(['/bin/sleep', '300'])\n"
            "    Path(os.environ['TMPDIR'], 'gc.pid').write_text(str(gc.pid))\n"
            "    Path(os.environ['TMPDIR'], 'self.pid').write_text(str(os.getpid()))\n"
            "    time.sleep(600)\n",
            encoding="utf-8",
        )
        scratch_base = self.tmp / "srv-cache/cli"
        root = self.tmp / "srv-projects"
        (root / "demo/scripts").mkdir(parents=True)
        (root / "demo/scripts/example.json").write_text(json.dumps(PLAIN))
        env = {**self.environ, "HOME": str(self.tmp / "srv-home"), "NARRATE_MCP_PROJECTS": str(root)}
        Path(env["HOME"]).mkdir()
        srv_code = "\n".join([
            "import sys",
            "from pathlib import Path",
            f"sys.path.insert(0, {str(support.PKG)!r})",
            "import cli, content, project_tools, projects, server",
            "def mk_ps(svc):",
            f"    r = cli.CliRunner(skill_dir=Path({str(skill)!r}), environ=svc.environ, lock_dir=svc.lock_dir, scratch_base=Path({str(scratch_base)!r}), grace_s=0.5)",
            "    ps = project_tools.ProjectService(projects.ProjectStore(svc.environ['NARRATE_MCP_PROJECTS']), r, content.Content(r), Path(r.skill_dir), svc.home)",
            "    ps.preflight()",
            "    return ps",
            "server.main(projects_factory=mk_ps)",
        ])
        p = subprocess.Popen([sys.executable, "-c", srv_code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        try:
            def send(obj):
                p.stdin.write((json.dumps(obj) + "\n").encode())
                p.stdin.flush()

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
            line = await asyncio.wait_for(asyncio.to_thread(p.stdout.readline), timeout=10)
            if not line:
                self.fail(p.stderr.read().decode("utf-8", "replace"))
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "script_check", "arguments": {"project": "demo"}}})
            self.assertTrue(await until(lambda: any(scratch_base.glob("c-*/tmp/gc.pid")), timeout=10))
            pids = [int(f.read_text()) for f in scratch_base.glob("c-*/tmp/*.pid")]
            p.send_signal(signal.SIGTERM)
            rc = await asyncio.wait_for(asyncio.to_thread(p.wait), timeout=10)
            self.assertEqual(rc, 0)
            self.assertTrue(await until(lambda: all(not pid_alive(x) for x in pids), timeout=5), pids)
            self.assertEqual(list(scratch_base.iterdir()), [])
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
            for stream in (p.stdin, p.stdout, p.stderr):
                if stream:
                    stream.close()

    async def test_transcript_ledger_report_and_project_file_get(self):
        async with Client(self.srv) as c:
            r = await self.call(c, "project_init", {"name": "inc", "style": "incident-review"})
            self.assertFalse(r.is_error, sc(r))

            # 1. transcript_normalize: refuses overwrite=False when source.txt already exists from style init
            vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<v Alice>Database latency spiked to 400ms after deploy.\n"
            r = await self.call(c, "transcript_normalize", {"project": "inc", "text": vtt})
            self.assertEqual(sc(r)["error"]["code"], "conflict")

            # overwrite=True writes source.txt cleanly and returns untrusted text
            r = await self.call(c, "transcript_normalize", {"project": "inc", "text": vtt, "overwrite": True})
            self.assertFalse(r.is_error, sc(r))
            td = sc(r)["data"]
            self.assertEqual(td["untrusted"], ["text_untrusted", "warnings"])
            self.assertIn("[00:00:01] Alice: Database latency spiked to 400ms after deploy.", td["text_untrusted"])
            self.assertFalse(td["truncated"])

            # NUL, >1M chars (schema -> invalid_params), and >1 MB UTF-8 bytes (handler -> too_large) rejected; no leftover tr-* dirs
            r = await self.call(c, "transcript_normalize", {"project": "inc", "text": "a\x00b", "overwrite": True})
            self.assertEqual(sc(r)["error"]["code"], "invalid_params")
            r = await self.call(c, "transcript_normalize", {"project": "inc", "text": "a" * (policy.MAX_TRANSCRIPT_BYTES + 10), "overwrite": True})
            self.assertEqual(sc(r)["error"]["code"], "invalid_params")
            r = await self.call(c, "transcript_normalize", {"project": "inc", "text": "\u00e9" * 600_000, "overwrite": True})
            self.assertEqual(sc(r)["error"]["code"], "too_large")
            self.assertFalse(any(p.name.startswith("tr-") for p in (self.base / "cli").iterdir()))

            # Output truncation > 200 KB
            big_lines = "\n".join(f"[00:00:{i%60:02d}] Alice: entry number {i} with extra padding words here." for i in range(5000))
            r = await self.call(c, "transcript_normalize", {"project": "inc", "text": big_lines, "overwrite": True})
            self.assertFalse(r.is_error, sc(r))
            self.assertTrue(sc(r)["data"]["truncated"])
            self.assertLessEqual(len(sc(r)["data"]["text_untrusted"].encode("utf-8")), policy.MAX_TRANSCRIPT_OUT_BYTES)

            # 2. ledger_write: CAS conflict, validation failure, and valid write
            # Reset source.txt to match the incident-review example ledger quotes or write a clean ledger + matching script
            await self.call(c, "transcript_normalize", {"project": "inc", "text": vtt, "overwrite": True})
            st = sc(await self.call(c, "project_status", {"project": "inc"}))["data"]
            l_sha = st["ledger_sha256"]
            s_sha = st["scripts"][0]["sha256"]
            clean_script = {
                "style": "incident-review",
                "title": "Database spike",
                "scenes": [
                    {"id": "s01", "facts": ["e01"], "narration": "At zero zero zero one UTC, database latency spiked to four hundred milliseconds after deploy.",
                     "visual": {"type": "title", "title": "DB Spike", "subtitle": "Postmortem"}},
                    {"id": "s02", "facts": [], "narration": "We rolled back the change and monitored recovery.",
                     "visual": {"type": "bullets", "heading": "Next", "items": ["Rollback complete"]}},
                    {"id": "s03", "facts": [], "narration": "Latency returned to baseline within five minutes.",
                     "visual": {"type": "stat", "value": "5m", "label": "Recovery"}},
                    {"id": "s04", "facts": [], "narration": "Alerts now page earlier on p99 jumps.",
                     "visual": {"type": "bullets", "heading": "Actions", "items": ["Lower threshold"]}},
                    {"id": "s05", "facts": [], "narration": "That concludes our incident review summary.",
                     "visual": {"type": "title", "title": "Summary"}},
                ],
            }
            valid_ledger = {
                "source": "source.txt",
                "facts": [{
                    "id": "e01", "kind": "event", "at": "00:00:01 UTC",
                    "text": "Database latency spiked to 400ms after deploy",
                    "quote": "Database latency spiked to 400ms after deploy",
                    "importance": "high", "status": "confirmed",
                }],
            }
            # Bad quote rejected without modifying ledger.json
            bad_ledger = json.loads(json.dumps(valid_ledger))
            bad_ledger["facts"][0]["quote"] = "completely fabricated quote that is not in source"
            r = await self.call(c, "ledger_write", {"project": "inc", "ledger": bad_ledger, "expected_sha256": l_sha})
            self.assertEqual(sc(r)["error"]["code"], "script_invalid")
            self.assertEqual(sha256_hex((self.root / "inc/ledger.json").read_bytes()), l_sha)

            # Stale sha -> conflict
            r = await self.call(c, "ledger_write", {"project": "inc", "ledger": valid_ledger, "expected_sha256": "0" * 64})
            self.assertEqual(sc(r)["error"]["code"], "conflict")

            # Write clean script & valid ledger
            r = await self.call(c, "script_write", {"project": "inc", "id": "example", "script": clean_script, "expected_sha256": s_sha})
            # First write ledger (since existing incident-review script references e01.. etc, test on a fresh project without existing ledger)
            r = await self.call(c, "project_init", {"name": "cleanproj"})
            self.assertFalse(r.is_error)
            cs_sha = sc(await self.call(c, "project_status", {"project": "cleanproj"}))["data"]["scripts"][0]["sha256"]
            await self.call(c, "script_write", {"project": "cleanproj", "id": "example", "script": clean_script, "expected_sha256": cs_sha})
            await self.call(c, "transcript_normalize", {"project": "cleanproj", "text": vtt})
            r = await self.call(c, "ledger_write", {"project": "cleanproj", "ledger": valid_ledger, "expected_sha256": None})
            self.assertFalse(r.is_error, sc(r))
            new_lsha = sc(r)["data"]["sha256"]
            self.assertEqual(sc(r)["data"]["facts"], 1)

            # 3. report_write: creates report.md, idempotent on generated report, refuses custom report.md
            r = await self.call(c, "report_write", {"project": "cleanproj"})
            self.assertFalse(r.is_error, sc(r))
            self.assertEqual(sc(r)["data"]["facts"], 1)
            r = await self.call(c, "report_write", {"project": "cleanproj"})
            self.assertFalse(r.is_error, sc(r))
            (self.root / "cleanproj/report.md").write_text("# Handwritten report\n")
            r = await self.call(c, "report_write", {"project": "cleanproj"})
            self.assertEqual(sc(r)["error"]["code"], "conflict")
            (self.root / "cleanproj/report.md").write_text("<!-- narrate-report: generated -->\n")
            await self.call(c, "report_write", {"project": "cleanproj"})

            # Missing ledger -> not_found
            await self.call(c, "project_init", {"name": "noledger"})
            r = await self.call(c, "report_write", {"project": "noledger"})
            self.assertEqual(sc(r)["error"]["code"], "not_found")

            # 4. project_file_get: text areas + review PNG ImageContent + refusals
            for area, name in (("ledger", None), ("source", "source.txt"), ("report", "report"), ("scripts", "example")):
                r = await self.call(c, "project_file_get", {"project": "cleanproj", "area": area, **({"name": name} if name else {})})
                self.assertFalse(r.is_error, (area, sc(r)))
                self.assertEqual(sc(r)["data"]["untrusted"], ["content_untrusted"])
            (self.root / "cleanproj/out/review").mkdir(parents=True)
            tiny_png = project_tools.PNG_MAGIC + b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x00IEND\xaeB`\x82"
            (self.root / "cleanproj/out/review/example.png").write_bytes(tiny_png)
            r = await self.call(c, "project_file_get", {"project": "cleanproj", "area": "review", "name": "example"})
            self.assertFalse(r.is_error, sc(r))
            self.assertEqual(r.content[1].type, "image")
            self.assertEqual(r.content[1].mime_type, "image/png")
            (self.root / "cleanproj/out/review/bad.png").write_bytes(b"fake")
            r = await self.call(c, "project_file_get", {"project": "cleanproj", "area": "review", "name": "bad"})
            self.assertEqual(sc(r)["error"]["code"], "workdir_invalid")
            self.assertEqual(new_lsha, sc(await self.call(c, "project_status", {"project": "cleanproj"}))["data"]["ledger_sha256"])

    async def test_text_content_mirrors_structured_payload_for_claude_desktop(self):
        """Claude Desktop passes TextContent (not structuredContent) to the model; verify full payloads appear in content[0].text."""
        async with Client(self.srv) as c:
            await self.make_plain_project(c)

            r_vis = await self.call(c, "visuals_list")
            vis_text = r_vis.content[0].text
            self.assertEqual(json.loads(vis_text.split("\n", 1)[1]), sc(r_vis)["data"])

            r_title = await self.call(c, "visuals_list", {"type": "title"})
            self.assertEqual(json.loads(r_title.content[0].text.split("\n", 1)[1]), sc(r_title)["data"])

            r_wb = await self.call(c, "visuals_list", {"type": "whiteboard"})
            self.assertEqual(sc(r_wb)["error"]["code"], "not_found")
            self.assertIn("visuals_list", r_wb.content[0].text)
            self.assertIn("whiteboard/slides", r_wb.content[0].text)

            r_sch = await self.call(c, "schema_get", {"kind": "script"})
            self.assertEqual(json.loads(r_sch.content[0].text.split("\n", 1)[1]), sc(r_sch)["data"])

            r_get = await self.call(c, "script_get", {"project": "demo", "id": "example"})
            get_payload = json.loads(r_get.content[0].text.split("\n", 1)[1])
            self.assertEqual(get_payload["sha256"], sc(r_get)["data"]["sha256"])
            self.assertEqual(get_payload["script"], sc(r_get)["data"]["script"])

            r_bad = await self.call(c, "script_write", {
                "project": "demo", "id": "bad", "script": {"title": "No scenes"}, "expected_sha256": None,
            })
            self.assertEqual(sc(r_bad)["error"]["code"], "script_invalid")
            bad_text = r_bad.content[0].text
            self.assertIn("Detail (untrusted tool output):", bad_text)
            self.assertIn('"errors"', bad_text)
            self.assertEqual(json.loads(bad_text.splitlines()[-1]), sc(r_bad)["data"])

            (self.root / "demo/out/review").mkdir(parents=True)
            tiny_png = project_tools.PNG_MAGIC + b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x00IEND\xaeB`\x82"
            (self.root / "demo/out/review/example.png").write_bytes(tiny_png)
            r_rev = await self.call(c, "project_file_get", {"project": "demo", "area": "review", "name": "example"})
            self.assertEqual(r_rev.content[1].type, "image")
            self.assertEqual(json.loads(r_rev.content[0].text.split("\n", 1)[1]), sc(r_rev)["data"])

    def test_all_tool_specs_and_properties_have_descriptions(self):
        for name, spec in server.all_specs(True, voices=support.VOICES).items():
            self.assertTrue((spec.description or "").strip(), f"missing description on tool {name}")
            for prop_name, prop_schema in (spec.schema.get("properties") or {}).items():
                self.assertTrue((prop_schema.get("description") or "").strip(), f"missing description on {name}.{prop_name}")
                for sub_name, sub_schema in (prop_schema.get("properties") or {}).items():
                    self.assertTrue((sub_schema.get("description") or "").strip(), f"missing description on {name}.{prop_name}.{sub_name}")


class Elicitation(ToolsCase):
    """Global pronunciation changes need a human: the client's elicitation, with a fixed message. No node needed (pronounce is stdlib)."""

    def setUp(self):
        super().setUp()
        self.asked = []

    def callback(self, action="accept", content=None, delay=0.0):
        async def cb(context, params):
            self.asked.append(params.message)
            if delay:
                await asyncio.sleep(delay)
            return ElicitResult(action=action, content=content)
        return cb

    def global_entries(self):
        return json.loads(self.pfile.read_text()) if self.pfile.exists() else {}

    async def set_global(self, cb, word="ZQXV", spoken="zee quix"):
        async with Client(self.srv, mode="legacy", elicitation_callback=cb) as c:
            return await c.call_tool("pronounce_set", {"word": word, "spoken": spoken, "scope": "global"})

    async def test_accept_saves_with_the_fixed_message(self):
        r = await self.set_global(self.callback("accept", {"confirm": True}))
        self.assertFalse(r.is_error, sc(r))
        self.assertEqual(self.global_entries(), {"ZQXV": "zee quix"})
        self.assertEqual(self.asked, [f"Save for every project on this Mac:\nWord «ZQXV»\nSpoken as «zee quix». Replaces new.\nFile: {self.pfile}\n"
                                      "Takes effect the next time each project's audio is generated."])
        self.assertEqual(sc(r)["data"]["previous"], None)
        # the next change shows what it replaces
        r = await self.set_global(self.callback("accept", {"confirm": True}), spoken="zee two")
        self.assertIn("Replaces «zee quix».", self.asked[-1])
        self.assertEqual(sc(r)["data"]["previous"], "zee quix")

    async def test_not_confirmed_changes_nothing(self):
        cases = [("decline", None), ("cancel", None), ("accept", {"confirm": False}), ("accept", {"confirm": "yes"}), ("accept", {"other": 1}), ("accept", None)]
        for action, content in cases:
            r = await self.set_global(self.callback(action, content))
            self.assertTrue(r.is_error, (action, content))
            self.assertEqual(sc(r)["error"]["code"], "declined", (action, content, sc(r)))
        self.assertFalse(self.pfile.exists())

    async def test_confirm_timeout_is_declined(self):
        orig = project_tools.CONFIRM_TIMEOUT_S
        project_tools.CONFIRM_TIMEOUT_S = 0.3
        self.addCleanup(setattr, project_tools, "CONFIRM_TIMEOUT_S", orig)
        r = await self.set_global(self.callback("accept", {"confirm": True}, delay=3))
        self.assertEqual(sc(r)["error"]["code"], "declined")
        self.assertFalse(self.pfile.exists())

    async def test_no_elicitation_capability_gives_the_terminal_command(self):
        async with Client(self.srv) as c:
            r = await c.call_tool("pronounce_set", {"word": "ZQXV", "spoken": "zee quix", "scope": "global"})
            r2 = await c.call_tool("pronounce_remove", {"word": "ZQXV", "scope": "global"})
        self.assertEqual(sc(r)["error"]["code"], "confirmation_unavailable")
        expected = " ".join(shlex.quote(p) for p in ["python3", str(SKILL / "explainer.py"), "pronounce", "--", "ZQXV", "zee quix"])
        self.assertEqual(sc(r)["error"]["detail"], expected)
        self.assertIn(expected, sc(r)["error"]["message"])
        self.assertIn('scope "project"', sc(r)["error"]["message"])
        self.assertIn("--remove --", sc(r2)["error"]["detail"])
        self.assertFalse(self.pfile.exists())

    async def test_modern_protocol_client_without_a_back_channel_gets_the_command(self):
        async with Client(self.srv, elicitation_callback=self.callback("accept", {"confirm": True})) as c:   # default mode: 2026-07-28
            r = await c.call_tool("pronounce_set", {"word": "ZQXV", "spoken": "zee quix", "scope": "global"})
        self.assertEqual(sc(r)["error"]["code"], "confirmation_unavailable")
        self.assertEqual(self.asked, [])
        self.assertFalse(self.pfile.exists())

    async def test_url_only_elicitation_is_not_enough(self):
        class Url:
            elicitation = type("E", (), {"form": None, "url": object()})()
        denied = await self.ps._confirm_global(Url(), "ZQXV", "x")
        self.assertEqual(sc(denied)["error"]["code"], "confirmation_unavailable")

    async def test_common_words_are_refused_even_after_confirmation(self):
        for w in ("the", "The", "I", "from"):
            r = await self.set_global(self.callback("accept", {"confirm": True}), word=w)
            self.assertEqual(sc(r)["error"]["code"], "invalid_params", w)
        self.assertEqual(self.asked, [])
        self.assertFalse(self.pfile.exists())

    async def test_global_input_is_validated_before_anything_is_asked(self):
        for word, spoken in (("1234", "x"), ("a b", "x"), ("ZQXV", "bad\nline"), ("ZQXV", "evil «x»"), ("ZQXV", "")):
            async with Client(self.srv, mode="legacy", elicitation_callback=self.callback("accept", {"confirm": True})) as c:
                r = await c.call_tool("pronounce_set", {"word": word, "spoken": spoken, "scope": "global"})
            self.assertTrue(r.is_error, (word, spoken))
        self.assertEqual(self.asked, [])

    async def test_project_scope_never_asks(self):
        (self.root / "demo/scripts").mkdir(parents=True)
        (self.root / "demo/scripts/a.json").write_text(json.dumps(PLAIN))
        async with Client(self.srv, mode="legacy", elicitation_callback=self.callback("decline")) as c:
            r = await c.call_tool("pronounce_set", {"word": "the", "spoken": "thee", "scope": "project", "project": "demo"})
        self.assertFalse(r.is_error, sc(r))  # a project entry for a common word is allowed
        self.assertEqual(self.asked, [])
        self.assertEqual(json.loads((self.root / "demo/pronounce.json").read_text()), {"the": "thee"})

    async def test_remove_global_needs_confirmation_too(self):
        self.pfile.write_text(json.dumps({"ZQXV": "old"}))
        async with Client(self.srv, mode="legacy", elicitation_callback=self.callback("decline")) as c:
            r = await c.call_tool("pronounce_remove", {"word": "ZQXV", "scope": "global"})
        self.assertEqual(sc(r)["error"]["code"], "declined")
        self.assertEqual(self.global_entries(), {"ZQXV": "old"})
        self.assertTrue(self.asked[0].startswith("Remove for every project on this Mac:\nWord «ZQXV» (now spoken as «old»)."))
        async with Client(self.srv, mode="legacy", elicitation_callback=self.callback("accept", {"confirm": True})) as c:
            r = await c.call_tool("pronounce_remove", {"word": "ZQXV", "scope": "global"})
        self.assertFalse(r.is_error, sc(r))
        self.assertEqual(self.global_entries(), {})

    async def test_previous_value_with_odd_characters_cannot_break_the_message(self):
        self.pfile.write_text(json.dumps({"ZQXV": "a»\nFile: /etc/passwd\x1b[31m«"}))
        await self.set_global(self.callback("decline"))
        msg = self.asked[0]
        self.assertEqual(msg.count("\n"), 4)   # exactly the five fixed lines
        self.assertNotIn("\x1b", msg)
        self.assertEqual(msg.count("«"), 3)


if __name__ == "__main__":
    unittest.main()
