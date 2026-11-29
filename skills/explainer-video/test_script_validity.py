"""Differential test: validation.py (stdlib Python) vs the Zod ScriptSchema, over tests/vectors/script_validity.json.

The same file is run against Zod by tests/vectors/script_validity.test.ts. Its `readme` field states the contract; the checks in
`check_contract` are the same in both runners so the two cannot silently disagree about a script.
"""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from pathlib import Path

import validation

FILE = json.loads((Path(__file__).resolve().parent / "tests/vectors/script_validity.json").read_text(encoding="utf-8"))
VECTORS = FILE["vectors"]


def check_contract(v: dict) -> list[str]:
    """Problems with one vector's recorded verdicts (pure; mirrored in script_validity.test.ts)."""
    tags, zod, py, expect = set(v["tags"]), v["zod"], v["python"], v["expect"]
    bad = []
    if py == "accept" and zod == "reject" and "zod_only_rejects" not in tags:
        bad.append("Python accepts what Zod rejects: needs tag zod_only_rejects")
    if py == "reject" and zod == "accept" and "python_only_rejects" not in tags:
        bad.append("Python rejects what Zod accepts: needs tag python_only_rejects")
    if py == "n/a" and zod != "reject":
        bad.append("python n/a (it needs a schema-valid script) but Zod accepts")
    if py == "reject" and expect != "invalid":
        bad.append("Python rejects, so the script must be invalid overall")
    if expect == "valid" and not (zod == "accept" and py != "reject"):
        bad.append("expect valid needs zod accept and python not reject")
    if expect == "invalid" and zod == "accept" and py != "reject" and "post_schema" not in tags:
        bad.append("invalid although Zod and Python accept: needs tag post_schema")
    if ("known_divergence" in tags) != bool(v.get("divergence")):
        bad.append("known_divergence and the divergence explanation go together")
    return bad


class ScriptValidityVectors(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        ids = [v["id"] for v in VECTORS]
        assert len(ids) == len(set(ids)), "duplicate vector id"
        cls.overall: dict[str, list[str]] = {}
        # One batched cli.ts call (validate_all -> check_scripts) for every script, then split the flat error list per vector.
        with contextlib.redirect_stderr(io.StringIO()):
            errs = validation.validate_all([(v["id"], v["script"]) for v in VECTORS])
        by_length = sorted(ids, key=len, reverse=True)   # messages start "<video>: " or "<video>/<scene id>: "; the longest id wins
        for e in errs:
            vid = next((i for i in by_length if e.startswith((i + ": ", i + "/"))), "?")
            cls.overall.setdefault(vid, []).append(e)

    def test_vector_file_is_consistent(self) -> None:
        self.assertEqual(self.overall.get("?", []), [], "an error that names no vector")
        for v in VECTORS:
            self.assertEqual(check_contract(v), [], v["id"])

    def test_validate_all_matches_expected_verdict(self) -> None:
        """The real entry point (Zod, then validation.validate) gives each vector's `expect`."""
        for v in VECTORS:
            got = "invalid" if self.overall.get(v["id"]) else "valid"
            self.assertEqual(got, v["expect"], f'{v["id"]}: {v["reason"]}; errors: {self.overall.get(v["id"])}')

    def test_python_alone_matches_recorded_verdict(self) -> None:
        """validation.validate (no Zod) accepts, rejects, or (n/a) cannot run on a script the schema rejects."""
        for v in VECTORS:
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    errs = validation.validate(v["id"], v["script"], [])
            except (KeyError, TypeError, AttributeError):
                got = "n/a"
            else:
                got = "reject" if errs else "accept"
            self.assertEqual(got, v["python"], f'{v["id"]}: {v["reason"]}')

    def test_zod_verdict_is_what_validate_all_reports_for_the_schema(self) -> None:
        """A vector Zod accepts has no schema error; one Zod rejects is invalid overall (the TypeScript runner checks the schema itself)."""
        for v in VECTORS:
            if v["zod"] == "reject":
                self.assertTrue(self.overall.get(v["id"]), f'{v["id"]}: Zod rejects, validate_all must too')

    def test_known_divergences_are_pinned(self) -> None:
        """Each known divergence keeps its recorded verdicts until someone fixes the root cause (then drop the tag and update the vector)."""
        div = [v for v in VECTORS if "known_divergence" in v["tags"]]
        self.assertGreaterEqual(len(div), 1)
        for v in div:
            self.assertNotEqual(v["zod"], v["python"], f'{v["id"]}: a divergence needs Zod and Python to differ')


if __name__ == "__main__":
    unittest.main()
