"""MCP resources (narrate://schema, styles, visuals, projects/{project}/{area}/{name}) and tool parity."""
import asyncio
import base64
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp_types import BlobResourceContents, TextResourceContents

import support
import cli
import policy
import project_tools
import server
from content import Content
from project_tools import PNG_MAGIC, ProjectService
from projects import ProjectStore

SKILL = support.REPO / "skills/explainer-video"
HAVE_CLI = (SKILL / "node_modules/.bin/tsx").exists() and shutil.which("node") is not None
PLAIN = json.loads((SKILL / "tests/cli_fixtures/plain/scripts/demo.json").read_text())
TINY_PNG = PNG_MAGIC + b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x00IEND\xaeB`\x82"


@unittest.skipUnless(HAVE_CLI, "needs node_modules (tsx)")
class ResourcesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nm")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.base = self.home / ".cache/narrate-mlx"
        self.environ = {"PATH": os.environ["PATH"], "HOME": str(self.home)}
        self.svc = server.Service(root=self.base / "jobs", lock_dir=self.base, home=self.home, environ=self.environ, speak_dir=None, uv=None, voices=["af_heart"])
        self.runner = cli.CliRunner(skill_dir=SKILL, environ=self.environ, lock_dir=self.base, scratch_base=self.base / "cli", grace_s=1)
        self.ps = ProjectService(ProjectStore(self.tmp / "projects"), self.runner, Content(self.runner), SKILL, self.home)
        self.ps.preflight()
        self.srv = server.create_server(self.svc, self.ps)
        self.root = self.ps.store.root

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    async def test_templates_listing_and_content_resources(self):
        proj = self.root / "demo"
        for sub in ("scripts", "transcripts", "out/review", "public/audio/example"):
            (proj / sub).mkdir(parents=True, exist_ok=True)
        (proj / "scripts/example.json").write_text(json.dumps(PLAIN))
        (proj / "transcripts/example.md").write_text("# Transcript\n")
        (proj / "ledger.json").write_text(json.dumps({"source": "source.txt", "facts": []}))
        (proj / "source.txt").write_text("[00:00:01] Alice: Hello.\n")
        (proj / "report.md").write_text("<!-- narrate-report: generated -->\n# Fact report\n")
        (proj / "out/review/example.png").write_bytes(TINY_PNG)
        # Non-allowlisted files must never be listed
        (proj / "out/example.mp4").write_bytes(b"mp4")
        (proj / "public/audio/example/s01.wav").write_bytes(b"RIFF....WAVE")
        # Symlinked project must be skipped from listing
        (self.root / "linked").symlink_to(proj)

        async with Client(self.srv) as c:
            tmpls = {t.uri_template for t in (await c.list_resource_templates()).resource_templates}
            self.assertEqual(tmpls, {
                "narrate://schema/{kind}",
                "narrate://styles/{name}",
                "narrate://visuals/{type}",
                "narrate://projects/{project}/{area}/{name}",
            })
            listed = {str(r.uri): r for r in (await c.list_resources()).resources}
            expected_uris = {
                "narrate://schema/script",
                "narrate://schema/style",
                "narrate://projects/demo/scripts/example.json",
                "narrate://projects/demo/transcripts/example.md",
                "narrate://projects/demo/ledger/ledger.json",
                "narrate://projects/demo/source/source.txt",
                "narrate://projects/demo/report/report.md",
                "narrate://projects/demo/review/example.png",
            }
            self.assertEqual(set(listed), expected_uris)

            # Read schema, style, visual (and verify parity with tools)
            s_res = (await c.read_resource("narrate://schema/script")).contents[0]
            self.assertIsInstance(s_res, TextResourceContents)
            s_tool = (await c.call_tool("schema_get", {"kind": "script"})).structured_content["data"]["schema"]
            self.assertEqual(json.loads(s_res.text), s_tool)

            st_res = (await c.read_resource("narrate://styles/quick-brief")).contents[0]
            st_doc = json.loads(st_res.text)
            self.assertEqual(st_doc["style"]["name"], "quick-brief")
            self.assertEqual(st_doc["untrusted"], ["playbook_untrusted"])

            vis_res = (await c.read_resource("narrate://visuals/title")).contents[0]
            self.assertEqual(json.loads(vis_res.text)["type"], "title")

            # Read every allowlisted project area
            for uri, mime in (
                ("narrate://projects/demo/scripts/example.json", "application/json"),
                ("narrate://projects/demo/transcripts/example.md", "text/markdown"),
                ("narrate://projects/demo/ledger/ledger.json", "application/json"),
                ("narrate://projects/demo/source/source.txt", "text/plain"),
                ("narrate://projects/demo/report/report.md", "text/markdown"),
            ):
                item = (await c.read_resource(uri)).contents[0]
                self.assertIsInstance(item, TextResourceContents)
                self.assertEqual(item.mime_type, mime)
                self.assertTrue((item.meta or {}).get("untrusted"), uri)

            png = (await c.read_resource("narrate://projects/demo/review/example.png")).contents[0]
            self.assertIsInstance(png, BlobResourceContents)
            self.assertEqual(png.mime_type, "image/png")
            self.assertEqual(base64.b64decode(png.blob), TINY_PNG)

    async def test_refusals_for_disallowed_areas_links_caps_and_bad_png(self):
        proj = self.root / "demo"
        (proj / "scripts").mkdir(parents=True)
        (proj / "out/review").mkdir(parents=True)
        (proj / "scripts/example.json").write_text(json.dumps(PLAIN))
        (proj / "out/example.mp4").write_bytes(b"mp4")
        (proj / "out/review/bad.png").write_bytes(b"not a png")
        outside = self.tmp / "secret.txt"
        outside.write_text("secret")

        async with Client(self.srv) as c:
            for bad_uri in (
                "narrate://schema/unknown",
                "narrate://styles/../evil",
                "narrate://visuals/Nope",
                "narrate://projects/demo/out/example.mp4",
                "narrate://projects/demo/public/audio/s01.wav",
                "narrate://projects/demo/scripts/../ledger.json",
                "narrate://projects/demo/scripts/%2e%2e",
                "narrate://projects/demo/scripts/missing",
                "narrate://projects/demo/review/bad.png",
            ):
                with self.assertRaises(MCPError, msg=bad_uri):
                    await c.read_resource(bad_uri)

            # Hardlink and symlink refusal
            os.link(outside, proj / "source.txt")
            with self.assertRaises(MCPError):
                await c.read_resource("narrate://projects/demo/source/source.txt")
            (proj / "source.txt").unlink()

            (proj / "source.txt").symlink_to(outside)
            with self.assertRaises(MCPError):
                await c.read_resource("narrate://projects/demo/source/source.txt")
            # Unaffected clean files remain listed and readable even while source.txt is a symlink
            listed = {str(r.uri) for r in (await c.list_resources()).resources}
            self.assertIn("narrate://projects/demo/scripts/example.json", listed)
            self.assertNotIn("narrate://projects/demo/source/source.txt", listed)
            clean_item = (await c.read_resource("narrate://projects/demo/scripts/example.json")).contents[0]
            self.assertEqual(json.loads(clean_item.text), PLAIN)
            (proj / "source.txt").unlink()

            # Oversized text > 1 MB refused
            (proj / "source.txt").write_bytes(b"x" * (policy.MAX_RESOURCE_TEXT_BYTES + 1))
            with self.assertRaises(MCPError):
                await c.read_resource("narrate://projects/demo/source/source.txt")
            (proj / "source.txt").unlink()

            # Oversized PNG > 5 MB refused
            (proj / "out/review/big.png").write_bytes(PNG_MAGIC + b"x" * policy.MAX_RESOURCE_PNG_BYTES)
            with self.assertRaises(MCPError):
                await c.read_resource("narrate://projects/demo/review/big.png")


if __name__ == "__main__":
    unittest.main()
