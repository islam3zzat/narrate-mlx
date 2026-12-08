"""Unit tests for skills/explainer-video/manifest.py."""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import env
import manifest


def _sample_data(
    *,
    vid: str = "demo",
    language: str | None = "en",
    fps: int = 30,
    scenes: list[dict] | None = None,
) -> dict:
    if scenes is None:
        scenes = [
            {"id": "s01", "frames": 100, "leadFrames": 11, "durationSec": 2.4},
            {
                "id": "s02",
                "frames": 90,
                "leadFrames": 11,
                "durationSec": 2.1,
                "words": [{"w": "hello", "start": 0.5, "end": 0.9}],
            },
        ]
    _, total = env.scene_starts(scenes)
    d: dict = {
        "id": vid,
        "fps": fps,
        "totalFrames": total,
        "scenes": scenes,
    }
    if language is not None:
        d["language"] = language
    return d


class BuildManifestTests(unittest.TestCase):
    def test_no_chapters_accumulates_starts_and_preserves_key_order(self) -> None:
        scenes = [
            {"id": "s01", "frames": 60, "leadFrames": 11, "durationSec": 1.1},
            {"id": "s02", "frames": 90, "leadFrames": 11, "durationSec": 2.1},
            {"id": "s03", "frames": 45, "leadFrames": 11, "durationSec": 0.6},
        ]
        data = _sample_data(language=None, scenes=scenes)
        mp4 = {"file": "demo.mp4", "sha256": "0" * 64, "bytes": 1234, "durationSec": 6.5}
        source = {"commit": "a" * 40, "dirty": False}

        m = manifest.build_manifest(
            data,
            mp4=mp4,
            draft=False,
            scale=1.0,
            preset="veryfast",
            pronounce_table={"API": "API"},
            source=source,
        )

        self.assertEqual(
            list(m.keys()),
            [
                "v",
                "videoId",
                "language",
                "fps",
                "totalFrames",
                "mp4",
                "render",
                "timeline",
                "models",
                "pronunciations",
                "source",
                "speak",
                "userVisuals",
                "scenes",
            ],
        )
        self.assertEqual(m["v"], 1)
        self.assertEqual(m["videoId"], "demo")
        self.assertEqual(m["language"], "en")
        self.assertEqual(m["fps"], 30)
        self.assertEqual(m["totalFrames"], 195)
        self.assertEqual(m["mp4"], mp4)
        self.assertEqual(m["render"], {"draft": False, "scale": 1.0, "x264Preset": "veryfast", "dedup": {"enabled": False, "uniqueFrames": None}})
        self.assertEqual(
            m["timeline"],
            {
                "fps": env.FPS,
                "leadSec": env.LEAD,
                "tailSec": env.TAIL,
                "chapterFrames": env.CHAPTER_FRAMES,
                "transitionFrames": env.TRANSITION_FRAMES,
            },
        )
        self.assertEqual(m["models"], {"tts": env.KOKORO_MODEL, "align": env.ALIGN_MODEL})
        self.assertEqual(m["source"], source)

        self.assertEqual([(s["id"], s["startFrame"], s["endFrame"]) for s in m["scenes"]], [
            ("s01", 0, 60),
            ("s02", 60, 150),
            ("s03", 150, 195),
        ])
        for sc in m["scenes"]:
            self.assertEqual(sc["words"], [])
            self.assertEqual(
                list(sc.keys()),
                ["id", "startFrame", "endFrame", "frames", "leadFrames", "durationSec", "words"],
            )

    def test_chapter_scenes_match_env_scene_starts(self) -> None:
        scenes = [
            {"id": "s01", "chapter": "X", "frames": 80, "leadFrames": 11, "durationSec": 1.7},
            {"id": "s02", "frames": 70, "leadFrames": 11, "durationSec": 1.4},
            {"id": "s03", "chapter": "X", "frames": 90, "leadFrames": 11, "durationSec": 2.1},
        ]
        data = _sample_data(scenes=scenes)
        expected_starts, _ = env.scene_starts(scenes)

        m = manifest.build_manifest(
            data,
            mp4={"file": "demo.mp4", "sha256": "1" * 64, "bytes": 42, "durationSec": 10.0},
            draft=True,
            scale=2 / 3,
            preset="ultrafast",
            pronounce_table={},
            source={"commit": None, "dirty": None},
        )

        self.assertEqual(len(m["scenes"]), len(expected_starts))
        for got, (sc, start) in zip(m["scenes"], expected_starts):
            self.assertEqual(got["id"], sc["id"])
            self.assertEqual(got["startFrame"], start)
            self.assertEqual(got["endFrame"], start + sc["frames"])

    def test_word_absolute_times_and_float_frames(self) -> None:
        data = _sample_data(
            fps=30,
            scenes=[
                {"id": "s01", "frames": 100, "leadFrames": 11, "durationSec": 2.4},
                {
                    "id": "s02",
                    "frames": 90,
                    "leadFrames": 11,
                    "durationSec": 2.1,
                    "words": [{"w": "hello", "start": 0.5, "end": 0.9}],
                },
            ],
        )

        m = manifest.build_manifest(
            data,
            mp4={"file": "demo.mp4", "sha256": "2" * 64, "bytes": 10, "durationSec": 6.3},
            draft=False,
            scale=1.0,
            preset="veryfast",
            pronounce_table={},
            source={"commit": None, "dirty": None},
        )

        s02 = m["scenes"][1]
        self.assertEqual(s02["startFrame"], 100)
        self.assertEqual(len(s02["words"]), 1)
        word = s02["words"][0]
        self.assertEqual(
            word,
            {
                "text": "hello",
                "startSec": 4.2,
                "endSec": 4.6,
                "startFrame": 126.0,
                "endFrame": 138.0,
            },
        )
        self.assertIs(type(word["startFrame"]), float)
        self.assertIs(type(word["endFrame"]), float)

    def test_arabic_language_selects_silma_model(self) -> None:
        data = _sample_data(language="ar")
        m = manifest.build_manifest(
            data,
            mp4={"file": "demo.mp4", "sha256": "3" * 64, "bytes": 10, "durationSec": 6.3},
            draft=False,
            scale=1.0,
            preset="veryfast",
            pronounce_table={},
            source={"commit": None, "dirty": None},
        )
        self.assertEqual(m["language"], "ar")
        self.assertEqual(m["models"], {"tts": env.SILMA_MODEL, "align": env.ALIGN_MODEL})

    def test_pronunciation_sha256_is_order_independent(self) -> None:
        data = _sample_data()
        mp4 = {"file": "demo.mp4", "sha256": "4" * 64, "bytes": 10, "durationSec": 6.3}
        source = {"commit": None, "dirty": None}
        t1 = {"PKCE": "pixie", "JWT": "jot", "API": "API"}
        t2 = {"API": "API", "JWT": "jot", "PKCE": "pixie"}

        m1 = manifest.build_manifest(data, mp4=mp4, draft=False, scale=1.0, preset="veryfast", pronounce_table=t1, source=source)
        m2 = manifest.build_manifest(data, mp4=mp4, draft=False, scale=1.0, preset="veryfast", pronounce_table=t2, source=source)

        self.assertEqual(m1["pronunciations"], m2["pronunciations"])
        self.assertEqual(m1["pronunciations"]["entries"], 3)
        expected = hashlib.sha256(b'{"API":"API","JWT":"jot","PKCE":"pixie"}').hexdigest()
        self.assertEqual(m1["pronunciations"]["sha256"], expected)


class HelperTests(unittest.TestCase):
    def test_git_source_empty_temp_dir_returns_nones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(manifest.git_source(Path(tmp)), {"commit": None, "dirty": None})

    def test_git_source_handles_missing_git_and_timeout(self) -> None:
        with mock.patch("manifest.subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertEqual(manifest.git_source(Path("/tmp")), {"commit": None, "dirty": None})
        with mock.patch("manifest.subprocess.run", side_effect=subprocess.TimeoutExpired(["git"], 5)):
            self.assertEqual(manifest.git_source(Path("/tmp")), {"commit": None, "dirty": None})

    def test_write_manifest_is_atomic_and_ends_with_newline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "nested/demo.manifest.json"
            payload = {"v": 1, "videoId": "demo", "note": "caf\u00e9"}
            with mock.patch("manifest.atomic_write_text", wraps=env.atomic_write_text) as spy:
                manifest.write_manifest(out, payload)
                self.assertEqual(spy.call_count, 1)
            raw = out.read_text(encoding="utf-8")
            self.assertTrue(raw.endswith("\n"))
            raw.encode("ascii")
            self.assertEqual(json.loads(raw), payload)
            self.assertEqual([p.name for p in out.parent.iterdir()], ["demo.manifest.json"])

    def test_sha256_file_and_ffprobe_duration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "blob.bin"
            p.write_bytes(b"abc123")
            digest, size = manifest.sha256_file(p)
            self.assertEqual(digest, hashlib.sha256(b"abc123").hexdigest())
            self.assertEqual(size, 6)

            cp = subprocess.CompletedProcess(["ffprobe"], 0, "12.3456\n", "")
            with mock.patch("manifest.find_ffprobe", return_value="ffprobe"), mock.patch("manifest.subprocess.run", return_value=cp):
                self.assertEqual(manifest.ffprobe_duration(p), 12.346)



class SpeakAndVisualsTests(unittest.TestCase):
    def test_speak_source_content_hash_without_git(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "speak"
            (d / ".venv").mkdir(parents=True)
            (d / ".venv/junk.py").write_text("x")
            (d / "speak.py").write_text("print(1)")
            a = manifest.speak_source(d)
            self.assertEqual((a["commit"], a["dirty"]), (None, None))
            self.assertEqual(a["dir"], str(d.resolve()))
            self.assertRegex(a["contentSha256"], r"^[0-9a-f]{64}$")
            (d / ".venv/junk.py").write_text("changed")
            self.assertEqual(manifest.speak_source(d)["contentSha256"], a["contentSha256"])   # .venv ignored
            (d / "speak.py").write_text("print(2)")
            self.assertNotEqual(manifest.speak_source(d)["contentSha256"], a["contentSha256"])

    def test_speak_source_in_git_checkout_has_commit_and_no_content_hash(self):
        git = manifest.git_source(Path(__file__).resolve().parent)
        if git["commit"] is None:
            self.skipTest("not a git checkout")
        s = manifest.speak_source(Path(__file__).resolve().parent.parent / "speak")
        self.assertEqual(s["commit"], git["commit"])
        self.assertIsNone(s["contentSha256"])

    def test_user_visuals_only_used_slugs_are_hashed(self):
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            for slug in ("alpha", "beta"):
                (stage / slug).mkdir()
                (stage / slug / "View2D.tsx").write_text(slug)
            (stage / "capabilities.ts").write_text("bridge")   # a bridge file, not a visual
            data = {"scenes": [{"visual": {"type": "alpha"}}, {"visual": {"type": "title"}}]}
            a = manifest.user_visuals_used(data, stage)
            self.assertEqual(a["slugs"], ["alpha"])
            (stage / "beta/View2D.tsx").write_text("edited")           # unused: no effect
            self.assertEqual(manifest.user_visuals_used(data, stage), a)
            (stage / "alpha/View2D.tsx").write_text("edited")          # used: changes the hash
            self.assertNotEqual(manifest.user_visuals_used(data, stage)["sha256"], a["sha256"])
            self.assertEqual(manifest.user_visuals_used({"scenes": [{"visual": {"type": "title"}}]}, stage), {"sha256": None, "slugs": []})
            nested = {"scenes": [{"visual": {"type": "split", "parts": [{"type": "beta"}]}}]}
            self.assertEqual(manifest.user_visuals_used(nested, stage)["slugs"], ["beta"])

class GitEnvTest(unittest.TestCase):
    def test_git_source_ignores_hook_environment(self):
        """Inside a git hook GIT_DIR points at the hook's repo; it must not override the directory asked about."""
        import os
        from unittest import mock
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"GIT_DIR": str(Path(__file__).resolve().parents[2] / ".git")}):
            self.assertEqual(manifest.git_source(Path(td)), {"commit": None, "dirty": None})


class WordFrameRoundingTest(unittest.TestCase):
    def test_frames_are_not_derived_from_rounded_seconds(self):
        data = {"id": "d", "fps": 30, "totalFrames": 90, "scenes": [{"id": "s", "frames": 90, "leadFrames": 11, "durationSec": 2.0,
                "words": [{"w": "a", "start": 0.1, "end": 0.5}]}]}
        m = manifest.build_manifest(data, mp4={}, draft=False, scale=1.0, preset="p", pronounce_table={}, source={})
        self.assertEqual(m["scenes"][0]["words"][0]["startFrame"], 14.0)
        self.assertEqual(m["scenes"][0]["words"][0]["endFrame"], 26.0)


if __name__ == "__main__":
    unittest.main()