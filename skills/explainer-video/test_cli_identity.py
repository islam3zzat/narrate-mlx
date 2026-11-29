"""Byte-identity pins for the default (non --json) output of `check` and `pronounce`, taken before T-008a's additive flags.

These run the real CLI as a subprocess on a no-mermaid fixture (so no Chrome starts), without TTS. Skipped when node_modules
is missing (the validate step needs tsx). Temp paths are replaced by <WD> / <PF> before comparing.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIX = HERE / "tests/cli_fixtures"
HAVE_NODE = (HERE / "node_modules/.bin/tsx").exists() and shutil.which("node") is not None

CHECK_PLAIN_OUT = "ok demo: 2 scenes, 90 words, about 35s\n"
CHECK_PLAIN_ERR = (
    'warning: demo/s01: acronym ZQXV is used before it is expanded: spell it out the first time ("... (ZQXV)" or "ZQXV (what it stands for)") or in an earlier scene\n'
    "warning: demo/s02: 80 words is long (over ~30s); consider splitting\n"
    'warning: demo/s02: a 80-word sentence is hard to follow by ear (over 30); split it: "word word word word word word word word word word word word word wo..."\n'
    "warning: 'ZQXV' (first in demo/s01) has no pronunciation entry; it may be spelled letter by letter. If it is said as a word, fix it for good with: explainer.py pronounce ZQXV \"spoken form\"\n"
)


def run(*args, env_extra=None, stdin=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NARRATE_EVENTS", "EXPLAINER_PRONOUNCE"))}
    env.update(env_extra or {})
    r = subprocess.run([sys.executable, str(HERE / "explainer.py"), *map(str, args)], capture_output=True, text=True, env=env, input=stdin, cwd=HERE, timeout=170)
    return r


@unittest.skipUnless(HAVE_NODE, "needs node_modules (tsx)")
class CheckIdentity(unittest.TestCase):
    def test_plain_fixture(self):
        r = run("check", FIX / "plain")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, CHECK_PLAIN_OUT, CHECK_PLAIN_ERR))

    def test_bad_fixture_exit_1_and_message(self):
        r = run("check", FIX / "bad")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")
        lines = r.stderr.splitlines()
        self.assertEqual(lines[0], "explainer: script errors:")
        self.assertEqual(lines[1], "  demo/s01: visual.sub: Invalid input: expected string, received undefined")
        self.assertTrue(lines[2].startswith("  demo/s02: visual.type: Invalid discriminator value."))
        self.assertEqual(len(lines), 3)

    def test_missing_scripts_dir(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("check", d)
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stderr.startswith("explainer: no scripts in "))


class FeatureWarningIdentity(unittest.TestCase):
    def test_unknown_and_retired_feature_warnings(self):
        r = run("features", "--json", env_extra={"NARRATE_FEATURES": "bogus,styles"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr,
                         "warning: feature(s) styles no longer exist (always on); remove them from --features / NARRATE_FEATURES\n"
                         "warning: unknown feature(s) in NARRATE_FEATURES: bogus\n")

    def test_removed_flag_3d_is_rejected_on_the_command_line_and_warned_in_the_environment(self):
        r = run("features", "--features", "3d")
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stderr.startswith("explainer: unknown feature(s): 3d. Known: "))
        r = run("features", "--json", env_extra={"NARRATE_FEATURES": "3d"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr, "warning: unknown feature(s) in NARRATE_FEATURES: 3d\n")


class PronounceIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wd = Path(os.path.realpath(self.tmp.name)) / "wd"
        shutil.copytree(FIX / "plain", self.wd)
        self.pf = Path(os.path.realpath(self.tmp.name)) / "global.json"

    def p(self, *args):
        r = run("pronounce", *args, env_extra={"EXPLAINER_PRONOUNCE_FILE": str(self.pf)})
        norm = lambda s: s.replace(str(self.wd), "<WD>").replace(str(self.pf), "<PF>")  # noqa: E731
        return r.returncode, norm(r.stdout), norm(r.stderr)

    def test_global_set_list_remove(self):
        self.assertEqual(self.p("ZQXV", "zee-quix"), (0, "saved: ZQXV -> zee-quix  (<PF>)\n", ""))
        self.assertEqual(json.loads(self.pf.read_text()), {"ZQXV": "zee-quix"})
        self.assertEqual(self.p("--list"), (0, "# learned (global): <PF>\n  ZQXV -> zee-quix\n", ""))
        self.assertEqual(self.p("--remove", "ZQXV"), (0, "removed ZQXV from <PF>\n", ""))
        code, out, err = self.p("--remove", "ZQXV")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, "explainer: 'ZQXV' is not in <PF>\n")

    def test_global_set_with_workdir_reports_affects(self):
        code, out, err = self.p("--workdir", self.wd, "ZQXV", "zee-quix")
        self.assertEqual((code, err), (0, ""))
        hint = out.split("re-run: ")[1]
        self.assertEqual(out.split("\n")[:2], ["saved: ZQXV -> zee-quix  (<PF>)", "affects 1 scene(s): demo/s01"])
        self.assertIn(" audio ", hint)

    def test_project_scope_prints_no_affects_today(self):
        self.assertEqual(self.p("--project", "--workdir", self.wd, "ZQXV", "zee-quix"), (0, "saved: ZQXV -> zee-quix  (<WD>/pronounce.json)\n", ""))
        self.assertEqual(json.loads((self.wd / "pronounce.json").read_text()), {"ZQXV": "zee-quix"})
        self.assertFalse(self.pf.exists())

    def test_usage_errors(self):
        self.assertEqual(self.p("--project", "ZQXV", "x")[0], 1)
        self.assertEqual(self.p("ZQXV"), (1, "", "explainer: give the spoken form, e.g.  explainer.py pronounce PKCE pixie\n"))


if __name__ == "__main__":
    unittest.main()
