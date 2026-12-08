"""Contract tests for the render manifest: the committed JSON Schema (validated with the repo's own ajv through node),
and the scene starts against the Node `schedule` CLI that render.py already calls (src/frame-schedule.ts keeps its own
copy of the chapter/transition arithmetic, so this is the drift check between it and env.scene_starts)."""
import copy
import json
import shutil
import subprocess
import unittest
from pathlib import Path

import manifest
from env import run_cli

HERE = Path(__file__).resolve().parent
SCHEMA = HERE / "schema/manifest.schema.json"
HAVE_NODE = (HERE / "node_modules/.bin/tsx").exists() and shutil.which("node") is not None

SHA = "a" * 64


def scene(sid, frames=90, chapter=None, continues=False, words=True):
    sc = {"id": sid, "frames": frames, "leadFrames": 11, "durationSec": round((frames - 26) / 30, 3),
          "visual": {"type": "title", "title": "T"}, "narration": "hello there"}
    if chapter:
        sc["chapter"] = chapter
    if continues:
        sc["continues"] = True
    if words:
        sc["words"] = [{"w": "hello", "start": 0.1, "end": 0.5}, {"w": "there", "start": 0.6, "end": 1.0}]
    return sc


def data_with(scenes, language="en"):
    from env import scene_starts
    return {"id": "demo", "title": "Demo", "language": language, "dir": "ltr", "fps": 30,
            "totalFrames": scene_starts(scenes)[1], "scenes": scenes}


def build(data):
    return manifest.build_manifest(
        data, mp4={"file": "demo.mp4", "sha256": SHA, "bytes": 10, "durationSec": 3.0}, draft=False, scale=1.0,
        preset="veryfast", pronounce_table={"API": "API"}, source={"commit": None, "dirty": None},
        dedup={"enabled": True, "uniqueFrames": 120}, speak=manifest.speak_source(HERE.parent / "speak"),
        user_visuals={"sha256": SHA, "slugs": ["alpha"]})


def validate(doc):
    js = ("const Ajv=require('ajv/dist/2020').default;const ajv=new Ajv({strict:true,allErrors:true});"
          "const v=ajv.compile(JSON.parse(process.argv[1]));const ok=v(JSON.parse(process.argv[2]));"
          "console.log(JSON.stringify({ok,errors:v.errors}));")
    r = subprocess.run(["node", "-e", js, SCHEMA.read_text(), json.dumps(doc)], capture_output=True, text=True, cwd=HERE, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


SCENES = [scene("s01"), scene("s02", chapter="Part one"), scene("s03", continues=True), scene("s04", chapter="Part two"), scene("s05")]


@unittest.skipUnless(HAVE_NODE, "needs node_modules (ajv, tsx)")
class SchemaTests(unittest.TestCase):
    def test_valid_manifests(self):
        for scenes, lang in ((SCENES, "en"), ([scene("s01", words=False)], "ar")):
            res = validate(build(data_with(copy.deepcopy(scenes), lang)))
            self.assertTrue(res["ok"], res["errors"])

    def test_git_source_values_and_draft(self):
        doc = build(data_with([scene("s01")]))
        doc["source"] = {"commit": "0" * 40, "dirty": True}
        doc["render"].update(draft=True, scale=2 / 3, x264Preset="ultrafast")
        doc["render"]["dedup"] = {"enabled": False, "uniqueFrames": None}
        self.assertTrue(validate(doc)["ok"])

    def test_rejects_bad_documents(self):
        good = build(data_with([scene("s01")]))
        for mutate in (
            lambda d: d.update(v=2),
            lambda d: d.update(extra=1),
            lambda d: d["mp4"].update(sha256="xyz"),
            lambda d: d["scenes"][0].pop("endFrame"),
            lambda d: d["source"].update(commit="abc"),
            lambda d: d.update(language="fr"),
            lambda d: d["render"]["dedup"].update(enabled="yes"),
            lambda d: d["speak"].update(commit="abc"),
            lambda d: d["userVisuals"].pop("slugs"),
        ):
            doc = copy.deepcopy(good)
            mutate(doc)
            self.assertFalse(validate(doc)["ok"])


@unittest.skipUnless(HAVE_NODE, "needs node_modules (tsx)")
class StartsMatchScheduleTests(unittest.TestCase):
    def test_every_scene_start_is_a_schedule_run_start(self):
        """frame-schedule.ts marks each scene's first frame dirty from its own running position, and every dirty frame
        starts a run. So if its chapter/transition arithmetic drifts from env.scene_starts by even one frame, a manifest
        start stops being a run start. The end check pins the scene length the same way."""
        for scenes in (SCENES[:1] + SCENES[2:3], SCENES, [SCENES[1]] + SCENES[2:]):
            data = data_with(copy.deepcopy(scenes))
            doc = build(data)
            sched = json.loads(run_cli(["schedule"], json.dumps(data)))
            self.assertEqual(sched["totalFrames"], doc["totalFrames"])
            runs = {r["frame"] for r in sched["runs"]}
            for i, sc in enumerate(doc["scenes"]):
                self.assertIn(sc["startFrame"], runs, sc["id"])
                nxt = scenes[i + 1] if i + 1 < len(scenes) else None
                if not (nxt and nxt.get("continues")):   # every scene that does not continue also dirties its last 8 frames
                    self.assertIn(sc["endFrame"] - 1, runs, sc["id"])


if __name__ == "__main__":
    unittest.main()
