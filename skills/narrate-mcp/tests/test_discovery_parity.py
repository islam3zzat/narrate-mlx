"""uv / node / ffmpeg discovery exists in four places that must agree: explainer-video/env.py (the original), this
package's runner.py and artifacts.py (they return None instead of calling die()), and speak.py's find_uv. This pins
them over a temporary HOME so a change in one cannot silently drift from the others."""
import ast
import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401  (puts the package on sys.path)
import artifacts
import runner

REPO = support.REPO
EV_DIR = REPO / "skills/explainer-video"
SPEAK_PY = REPO / "skills/speak/speak.py"


def load_env():
    sys.path.insert(0, str(EV_DIR))   # env.py does `import events`; the directory stays off sys.path afterwards
    try:
        spec = importlib.util.spec_from_file_location("ev_env_parity", EV_DIR / "env.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(EV_DIR))
    return mod


def load_speak_find_uv():
    """speak.py's `find_uv`, compiled alone: importing speak.py needs numpy, which this package's environment lacks."""
    tree = ast.parse(SPEAK_PY.read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "find_uv")
    ns = {"shutil": shutil, "Path": Path, "sys": sys}
    exec(compile(ast.Module([fn], []), str(SPEAK_PY), "exec"), ns)
    return ns["find_uv"]


def make_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


class DiscoveryParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = load_env()
        cls.speak_find_uv = staticmethod(load_speak_find_uv())

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.empty = Path(tmp.name) / "empty"       # a PATH directory with nothing in it
        self.home.mkdir()
        self.empty.mkdir()

    def under(self, path_env: str):
        """HOME and PATH as the fixture defines them, for the implementations that read os.environ / Path.home()."""
        return mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": path_env})

    # ---- uv ----

    def uv_all(self, path_env: str):
        with self.under(path_env):
            return {
                "env": self.env.find_uv(),
                "runner": runner.find_uv(path_env, self.home),
                "speak": self.speak_find_uv(),
            }

    def test_uv_on_path_wins_everywhere(self):
        uv = make_exe(self.home / "bin/uv")
        got = self.uv_all(str(uv.parent))
        self.assertEqual(got, {"env": str(uv), "runner": str(uv), "speak": str(uv)})

    def test_uv_in_local_bin_when_path_has_none(self):
        uv = make_exe(self.home / ".local/bin/uv")
        got = self.uv_all(str(self.empty))
        self.assertEqual(got, {"env": str(uv), "runner": str(uv), "speak": str(uv)})

    def test_uv_fallback_order_agrees_without_a_home_install(self):
        # No uv on PATH or in the fixture HOME: all three fall through the same absolute candidates, so they agree
        # with each other whatever the machine has installed (an installed uv, or none: env dies, the others say so).
        with self.under(str(self.empty)):
            r = runner.find_uv(str(self.empty), self.home)
            try:
                e = self.env.find_uv()
            except SystemExit:
                e = None
            try:
                s = self.speak_find_uv()
            except SystemExit:
                s = None
        self.assertEqual((e, s), (r, r))

    def test_known_difference_speak_accepts_a_non_executable_uv(self):
        # speak.py checks `exists()`; env.py and runner.py require a regular, executable file. Documented, not unified.
        uv = self.home / ".local/bin/uv"
        uv.parent.mkdir(parents=True)
        uv.write_text("not executable")
        uv.chmod(0o644)
        with self.under(str(self.empty)):
            self.assertEqual(self.speak_find_uv(), str(uv))
            self.assertNotEqual(runner.find_uv(str(self.empty), self.home), str(uv))

    # ---- node (newest nvm install on a PATH without node) ----

    def nvm(self, *versions: str) -> dict[str, Path]:
        return {v: make_exe(self.home / f".nvm/versions/node/{v}/bin/node") for v in versions}

    def test_nvm_pick_is_numeric_and_identical(self):
        nodes = self.nvm("v9.0.0", "v18.2.0", "v20.10.1", "v20.9.0")
        newest = nodes["v20.10.1"].parent
        with self.under(str(self.empty)):
            via_env = self.env.tool_env()["PATH"]
        env2 = {"HOME": str(self.home), "PATH": str(self.empty)}
        runner.with_node(env2)
        self.assertEqual(via_env, env2["PATH"])
        self.assertEqual(via_env, f"{newest}{os.pathsep}{self.empty}")

    def test_node_already_on_path_is_left_alone(self):
        self.nvm("v20.10.1")
        node = make_exe(self.home / "bin/node")
        with self.under(str(node.parent)):
            via_env = self.env.tool_env()["PATH"]
        env2 = {"HOME": str(self.home), "PATH": str(node.parent)}
        runner.with_node(env2)
        self.assertEqual((via_env, env2["PATH"]), (str(node.parent), str(node.parent)))

    def test_no_node_anywhere_runner_is_a_no_op(self):
        env2 = {"HOME": str(self.home), "PATH": str(self.empty)}
        runner.with_node(env2)
        self.assertEqual(env2["PATH"], str(self.empty))
        with self.under(str(self.empty)), self.assertRaises(SystemExit):
            self.env.tool_env()

    # ---- ffmpeg / ffprobe ----

    def test_ffmpeg_on_path(self):
        ff, fp = make_exe(self.home / "bin/ffmpeg"), make_exe(self.home / "bin/ffprobe")
        with self.under(str(ff.parent)):
            self.assertEqual(self.env.find_ffmpeg(), str(ff))
            self.assertEqual(self.env.find_ffprobe(), str(fp))
            self.assertEqual(artifacts._find_ffmpeg({"PATH": str(ff.parent)}), str(ff))

    def test_ffmpeg_fallback_agrees_when_not_on_path(self):
        with self.under(str(self.empty)):
            mine = artifacts._find_ffmpeg({"PATH": str(self.empty)})
            # env.py falls back to the bare name instead of None, so a missing tool still fails at the call as before
            self.assertEqual(self.env.find_ffmpeg(), mine or "ffmpeg")
            self.assertEqual(self.env.find_ffprobe(), shutil.which("ffprobe", path="/opt/homebrew/bin:/usr/local/bin") or "ffprobe")


if __name__ == "__main__":
    unittest.main()
