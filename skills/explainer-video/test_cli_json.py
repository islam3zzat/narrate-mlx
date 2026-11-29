"""T-008a additive CLI surface: env.warn, check --json, check --candidate, pronounce --json (+ its lock), visual-docs. Zero GPU, no Chrome."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import env
import events
import validation
from test_cli_identity import FIX, HAVE_NODE, run

HERE = Path(__file__).resolve().parent
PLAIN = json.loads((FIX / "plain/scripts/demo.json").read_text())


class WarnTests(unittest.TestCase):
    def test_prints_exact_text_event_and_collects(self):
        env._WARNINGS.clear()
        lines = []
        events.set_sink(lines.append)
        self.addCleanup(events.reset)
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            env.warn("something odd")
        self.assertEqual(err.getvalue(), "warning: something odd\n")
        self.assertEqual(env.collected_warnings(), ["something odd"])
        ev = json.loads(lines[0])
        self.assertEqual((ev["ev"], ev["code"], ev["msg"]), ("warning", "warning", "something odd"))

    def test_collector_is_capped(self):
        env._WARNINGS.clear()
        with mock.patch.object(sys, "stderr", io.StringIO()):
            for i in range(env.MAX_COLLECTED_WARNINGS + 20):
                env.warn(str(i))
        self.assertEqual(len(env.collected_warnings()), env.MAX_COLLECTED_WARNINGS)

    def test_no_print_warning_sites_left(self):
        for p in HERE.glob("*.py"):
            if p.name.startswith("test_") or p.name in ("events.py", "env.py"):
                continue   # events.py reports a broken --events-file, where events (and warn) are off by definition
            for n, line in enumerate(p.read_text().splitlines(), 1):
                self.assertNotIn('print(f"warning: ', line, f"{p.name}:{n}")
                self.assertNotIn("print('warning: ", line, f"{p.name}:{n}")


class SplitWhere(unittest.TestCase):
    def test_table(self):
        vids = ["demo", "demo-2", "a"]
        sw = validation.split_where
        self.assertEqual(sw("demo/s01: visual.sub: bad", vids), ("demo", "s01", "visual.sub: bad"))
        self.assertEqual(sw("demo-2/s01: x", vids), ("demo-2", "s01", "x"))
        self.assertEqual(sw("demo: speakers needs exactly 2 entries", vids), ("demo", None, "speakers needs exactly 2 entries"))
        self.assertEqual(sw("demo/#2: scenes[1]", vids), ("demo", "#2", "scenes[1]"))
        self.assertEqual(sw("ledger: facts[0]: bad", vids), (None, None, "ledger: facts[0]: bad"))
        self.assertEqual(sw("ledger.json: invalid JSON", vids), (None, None, "ledger.json: invalid JSON"))
        self.assertEqual(sw("other/s01: x", vids), (None, None, "other/s01: x"))
        self.assertEqual(sw("demox/s01: x", vids), (None, None, "demox/s01: x"))
        self.assertEqual(sw("demo/s01 no colon", vids), (None, None, "demo/s01 no colon"))
        self.assertEqual(sw("demo/" + "x" * 70 + ": y", vids), (None, None, "demo/" + "x" * 70 + ": y"))
        self.assertEqual(sw("mermaid parse error", []), (None, None, "mermaid parse error"))


class LoadScriptsCandidate(unittest.TestCase):
    def test_candidate_replaces_adds_and_orders_like_the_directory(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "scripts").mkdir()
            for name in ("a", "a-b", "z"):
                (Path(d) / "scripts" / f"{name}.json").write_text(json.dumps({"n": name}))
            got = env.load_scripts(Path(d), [], ("a-b", {"n": "cand"}))
            self.assertEqual([(i, s["n"]) for i, s in got], [("a-b", "cand"), ("a", "a"), ("z", "z")])  # "a-b.json" < "a.json"
            got = env.load_scripts(Path(d), ["new"], ("new", {"n": "x"}))
            self.assertEqual([i for i, _ in got], ["new"])
            self.assertEqual([i for i, _ in env.load_scripts(Path(d), [], None)], ["a-b", "a", "z"])

    def test_candidate_needs_no_scripts_dir(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(env.load_scripts(Path(d), [], ("x", {"k": 1})), [("x", {"k": 1})])
            with self.assertRaises(SystemExit):
                env.load_scripts(Path(d), [], None)


@unittest.skipUnless(HAVE_NODE, "needs node_modules (tsx)")
class CheckJson(unittest.TestCase):
    def test_ok_fixture(self):
        r = run("check", FIX / "plain", "--json")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(r.stdout.splitlines()), 1)
        out = json.loads(r.stdout)
        self.assertEqual(out["ok"], True)
        self.assertEqual(out["videos"], {"demo": {"scenes": 2, "words": 90, "seconds": 35, "lang": "en", "style": None}})
        self.assertEqual(out["errors"], [])
        self.assertEqual([(w["video"], w["scene"]) for w in out["warnings"]], [("demo", "s01"), ("demo", "s02"), ("demo", "s02"), (None, None)])
        self.assertIn("warning: demo/s02: 80 words is long", r.stderr)  # the human warnings still go to stderr

    def test_errors_exit_1_with_structure(self):
        r = run("check", FIX / "bad", "--json")
        self.assertEqual(r.returncode, 1)
        out = json.loads(r.stdout)
        self.assertFalse(out["ok"])
        self.assertEqual(out["videos"], {})
        self.assertEqual([(e["video"], e["scene"]) for e in out["errors"]], [("demo", "s01"), ("demo", "s02")])
        self.assertEqual(out["errors"][0]["message"], "visual.sub: Invalid input: expected string, received undefined")
        self.assertEqual(r.stderr, "")

    def test_non_validation_failure_is_still_a_die(self):
        with tempfile.TemporaryDirectory() as d:
            evf = Path(d) / "ev.ndjson"
            r = run("check", d, "--json", "--events-file", evf)
            lines = [json.loads(x) for x in evf.read_text().splitlines()]
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertTrue(r.stderr.startswith("explainer: no scripts in "))
        self.assertEqual([x for x in lines if x["ev"] == "error"][0]["code"], "workdir_invalid")

    def test_script_errors_carry_the_typed_code_in_events(self):
        with tempfile.TemporaryDirectory() as d:
            evf = Path(d) / "ev.ndjson"
            r = run("check", FIX / "bad", "--json", "--events-file", evf)
            lines = [json.loads(x) for x in evf.read_text().splitlines()]
        self.assertEqual(r.returncode, 1)
        self.assertEqual([x["code"] for x in lines if x["ev"] == "error"], ["script_invalid"])
        self.assertEqual(lines[-1], {"v": 1, "ev": "done", "ok": False})

    def test_candidate_without_scripts_dir_and_nothing_written(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d) / "wd"
            wd.mkdir()
            r = run("check", wd, "--candidate", "fresh", "--json", stdin=json.dumps(PLAIN))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(list(json.loads(r.stdout)["videos"]), ["fresh"])
            self.assertEqual(list(wd.iterdir()), [])  # not even scripts/

    def test_candidate_replaces_the_file_in_memory(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d) / "wd"
            shutil.copytree(FIX / "plain", wd)
            before = (wd / "scripts/demo.json").read_bytes()
            bad = json.loads(json.dumps(PLAIN))
            bad["scenes"][0]["visual"] = {"type": "nonsense"}
            r = run("check", wd, "demo", "--candidate", "demo", "--json", stdin=json.dumps(bad))
            self.assertEqual(r.returncode, 1)
            self.assertEqual(json.loads(r.stdout)["errors"][0]["scene"], "s01")
            self.assertEqual((wd / "scripts/demo.json").read_bytes(), before)
            self.assertEqual(sorted(p.name for p in wd.iterdir()), ["scripts"])

    def test_candidate_input_is_validated(self):
        with tempfile.TemporaryDirectory() as d:
            for cid in ("../x", "-x", "X", "", "a" * 65, "a/b"):
                r = run("check", d, f"--candidate={cid}", "--json", stdin="{}")
                self.assertEqual((r.returncode, r.stdout), (1, ""), cid)
            for body in ("not json", "[]", "\xff", "1"):
                r = run("check", d, "--candidate", "ok", "--json", stdin=body)
                self.assertEqual((r.returncode, r.stdout), (1, ""), body)
            r = run("check", d, "--candidate", "ok", "--json", stdin=" " * 1_000_001)
            self.assertEqual(r.returncode, 1)
            self.assertIn("over 1000 KB", r.stderr)

    def test_candidate_ledger_validates_against_scripts_and_source_in_memory(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d) / "wd"
            r = run("init", wd, "--style", "incident-review")
            self.assertEqual(r.returncode, 0, r.stderr)
            real_ledger = (wd / "ledger.json").read_bytes()
            ledger_obj = json.loads(real_ledger)

            # Valid candidate ledger passes without modifying disk
            edited = json.loads(real_ledger)
            edited["facts"][0]["text"] = edited["facts"][0]["text"] + " (verified)"
            r = run("check", wd, "--json", "--candidate-ledger", stdin=json.dumps(edited))
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            out = json.loads(r.stdout)
            self.assertTrue(out["ok"])
            self.assertEqual((wd / "ledger.json").read_bytes(), real_ledger)

            # Invalid schema / bad quote fails with script_invalid
            bad = json.loads(real_ledger)
            bad["facts"][0]["quote"] = "this quote definitely does not appear in source text anywhere"
            r = run("check", wd, "--json", "--candidate-ledger", stdin=json.dumps(bad))
            self.assertEqual(r.returncode, 1)
            self.assertFalse(json.loads(r.stdout)["ok"])
            self.assertEqual((wd / "ledger.json").read_bytes(), real_ledger)

            # Works even on an empty scripts/ directory
            empty_wd = Path(d) / "empty_wd"
            empty_wd.mkdir()
            (empty_wd / "scripts").mkdir()
            (empty_wd / "source.txt").write_text("00:00:01 Alice: System recovered within ten minutes after rollback.\n")
            r = run("check", empty_wd, "--json", "--candidate-ledger", stdin=json.dumps({"source": "source.txt", "facts": []}))
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            self.assertFalse((empty_wd / "ledger.json").exists())

            # Mutual exclusion and bad inputs
            r = run("check", wd, "--candidate", "example", "--candidate-ledger", stdin="{}")
            self.assertEqual(r.returncode, 1)
            for body in ("not json", "[]", '{"a": NaN}'):
                r = run("check", wd, "--json", "--candidate-ledger", stdin=body)
                self.assertEqual((r.returncode, r.stdout), (1, ""), body)

    def test_transcript_and_report_typed_event_codes(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d) / "wd"
            wd.mkdir()
            ev1 = Path(d) / "ev1.ndjson"
            r = run("report", wd, "--events-file", ev1)
            self.assertEqual(r.returncode, 1)
            lines = [json.loads(x) for x in ev1.read_text().splitlines()]
            self.assertEqual([x["code"] for x in lines if x["ev"] == "error"], ["not_found"])

            ev2 = Path(d) / "ev2.ndjson"
            src = Path(d) / "empty.txt"
            src.write_text("   \n")
            r = run("transcript", src, "--events-file", ev2)
            self.assertEqual(r.returncode, 1)
            lines = [json.loads(x) for x in ev2.read_text().splitlines()]
            self.assertEqual([x["code"] for x in lines if x["ev"] == "error"], ["script_invalid"])


class PronounceJson(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(os.path.realpath(self.tmp.name))
        self.wd, self.pf = base / "wd", base / "g.json"
        shutil.copytree(FIX / "plain", self.wd)

    def p(self, *args):
        r = run("pronounce", *args, env_extra={"EXPLAINER_PRONOUNCE_FILE": str(self.pf)})
        return r, (json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None)

    def test_set_remove_previous_and_affects_for_both_scopes(self):
        r, o = self.p("--json", "--workdir", self.wd, "--", "ZQXV", "zee")
        self.assertEqual(o, {"target": str(self.pf), "previous": None, "affects": ["demo/s01"]})
        r, o = self.p("--json", "--workdir", self.wd, "--", "ZQXV", "zee two")
        self.assertEqual(o["previous"], "zee")
        r, o = self.p("--json", "--project", "--workdir", self.wd, "--", "ZQXV", "pj")
        self.assertEqual((o["target"], o["previous"], o["affects"]), (str(self.wd / "pronounce.json"), None, ["demo/s01"]))
        r, o = self.p("--list", "--json", "--project", "--workdir", self.wd)
        self.assertEqual(o["global"], {"path": str(self.pf), "entries": {"ZQXV": "zee two"}})
        self.assertEqual(o["project"]["entries"], {"ZQXV": "pj"})
        r, o = self.p("--remove", "--json", "--project", "--workdir", self.wd, "--", "ZQXV")
        self.assertEqual((o["previous"], (self.wd / "pronounce.json").read_text().strip()), ("pj", "{}"))

    def test_json_without_scripts_has_empty_affects_for_project(self):
        empty = self.wd.parent / "empty"
        empty.mkdir()
        r, o = self.p("--json", "--project", "--workdir", empty, "--", "ZQXV", "pj")
        self.assertEqual(o["affects"], [])

    def test_failed_remove_is_a_plain_error(self):
        r, o = self.p("--remove", "--json", "--", "NOPE")
        self.assertEqual((r.returncode, r.stdout), (1, ""))

    def test_concurrent_writers_lose_nothing(self):
        env_ = dict(os.environ, EXPLAINER_PRONOUNCE_FILE=str(self.pf))
        procs = [subprocess.Popen([sys.executable, str(HERE / "explainer.py"), "pronounce", f"Word{i}", f"w {i}"], env=env_,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for i in range(12)]
        self.assertEqual([p.wait(timeout=120) for p in procs], [0] * 12)
        self.assertEqual(len(json.loads(self.pf.read_text())), 12)
        self.assertEqual([p.name for p in self.pf.parent.iterdir() if p.name.endswith(".tmp")], [])


@unittest.skipUnless(HAVE_NODE, "needs node_modules (tsx)")
class VisualDocs(unittest.TestCase):
    def tsx(self, *args):
        return subprocess.run([str(HERE / "node_modules/.bin/tsx"), str(HERE / "src/cli.ts"), "visual-docs", *args], capture_output=True, text=True, cwd=HERE, timeout=120)

    def test_one_type_all_types_unknown(self):
        o = json.loads(self.tsx("title").stdout)
        self.assertEqual([t["type"] for t in o["types"]], ["title"])
        self.assertEqual(set(o["types"][0]), {"type", "fields", "use", "rules", "capabilities"})
        allt = json.loads(self.tsx().stdout)["types"]
        self.assertGreater(len(allt), 20)
        r = self.tsx("nope")
        self.assertEqual((r.returncode, r.stdout), (1, ""))

    def test_explainer_visual_docs_cli(self):
        run = lambda *args: subprocess.run(
            [sys.executable, str(HERE / "explainer.py"), "visual", "docs", *args],
            capture_output=True, text=True, cwd=HERE, timeout=120,
        )
        r_one = run("graph")
        self.assertEqual(r_one.returncode, 0, r_one.stderr)
        self.assertIn("## graph", r_one.stdout)
        self.assertIn("Fields:", r_one.stdout)
        self.assertIn("Rules:", r_one.stdout)

        r_json = run("graph", "--json")
        self.assertEqual(r_json.returncode, 0, r_json.stderr)
        doc = json.loads(r_json.stdout)
        self.assertEqual([t["type"] for t in doc["types"]], ["graph"])

        r_all = run()
        self.assertEqual(r_all.returncode, 0, r_all.stderr)
        self.assertIn("## title", r_all.stdout)
        self.assertIn("## graph-algo", r_all.stdout)

        r_bad = run("nope")
        self.assertEqual(r_bad.returncode, 1)
        self.assertEqual(r_bad.stdout, "")


if __name__ == "__main__":
    unittest.main()
