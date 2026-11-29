"""T-013 QA-3: a verify mismatch is a typed `verify_failed` job error (not `internal`), with a note for draft renders."""
import unittest

from mcp import Client

import support  # puts the skill directory on sys.path before the skill modules
import policy
import runner
from test_render_jobs import RenderCase, sc


class VerifyFailed(RenderCase):
    async def run_verify(self, mode):
        self.ev_modes.mode = mode
        async with Client(self.srv) as c:
            r = await c.call_tool("job_start", {"kind": "verify", "params": {"project": "demo", "id": "demo"}})
            fin = await self.wait_done(c, sc(r)["job"]["id"])
        return sc(fin)["job"]

    async def test_mismatch_is_verify_failed_with_cli_message(self):
        job = await self.run_verify("verify-failed")
        self.assertEqual(job["state"], "failed")
        err = job["error"]
        self.assertEqual(err["code"], "verify_failed")
        self.assertNotIn("unexpected", err["message"])
        self.assertNotIn("draft", err["message"])
        self.assertIn("differs from its stills in s01", err["detail"])

    async def test_draft_video_is_said_in_the_message(self):
        err = (await self.run_verify("verify-failed-draft"))["error"]
        self.assertEqual(err["code"], "verify_failed")
        self.assertIn("draft mode", err["message"])

    def test_code_tables(self):
        self.assertIn("verify_failed", support.load_events().ERROR_CODES)
        self.assertEqual(policy.map_job_cli_code("verify_failed"), "verify_failed")
        self.assertIn("verify_failed", runner.ERROR_MESSAGES)


if __name__ == "__main__":
    unittest.main()
