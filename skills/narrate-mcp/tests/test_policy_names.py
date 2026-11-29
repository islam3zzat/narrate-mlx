"""policy.py additions for the project tools: name/id/word validators (table + fuzz), argv, env, and drift against the CLI. No I/O."""
import random
import re
import unittest
from pathlib import Path

import support
import policy
import project_tools
import server

EV = support.REPO / "skills/explainer-video"


class Names(unittest.TestCase):
    GOOD_PROJECT = ["a", "demo", "my-project-2", "0", "a" * 48, "9-9"]
    BAD = ["", "-a", "a b", "A", "Demo", "a_b", "a.b", ".", "..", "../x", "a/b", "/abs", "a\\b", "a\x00b", "a\nb", "a\n", "\na", " a", "a ", "~", "$HOME",
           "а", "ａ", "ⅰ", "a​", "á", "ǆ", "%2e%2e", "a;b", "a$", "a`b", "\U0001F600", None, 5, ["a"], b"a"]

    def test_project_names(self):
        for g in self.GOOD_PROJECT:
            self.assertTrue(policy.is_project_name(g), g)
        for b in self.BAD + ["a" * 49, "a_b"]:
            self.assertFalse(policy.is_project_name(b), repr(b))

    def test_script_ids(self):
        for g in ("example", "a_b-c", "0", "a" * 64, "v2_final"):
            self.assertTrue(policy.is_script_id(g), g)
        for b in [x for x in self.BAD if x != "a_b"] + ["_a", "a" * 65, "a.json"]:   # "a_b" is valid for a script id
            self.assertFalse(policy.is_script_id(b), repr(b))

    def test_style_and_visual_names(self):
        self.assertTrue(policy.is_style_name("quick-brief"))
        self.assertTrue(policy.is_visual_type("linked-plot"))
        self.assertFalse(policy.is_visual_type("a_b"))
        for b in ("", "-x", "A", "a/b", "..", "a\n", "x" * 70):
            self.assertFalse(policy.is_style_name(b), b)
            self.assertFalse(policy.is_visual_type(b), b)

    def test_fuzz_a_valid_name_is_always_one_safe_path_component(self):
        rng = random.Random(8)
        alphabet = list("abcxyz019-_./\\ \x00\n~$%:;'\"`") + ["а", "ａ", "‮", "\u0000", "..", "-", "/"]
        seen = 0
        for _ in range(60000):
            s = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 6)))
            for check, rx in ((policy.is_project_name, None), (policy.is_script_id, None)):
                if check(s):
                    seen += 1
                    self.assertEqual(Path(s).name, s)
                    self.assertNotIn("/", s)
                    self.assertNotIn("..", s)
                    self.assertFalse(s.startswith(("-", ".", "_")), s)
                    self.assertTrue(s.isascii() and s.isprintable())
                    self.assertEqual(Path("/root", s).parent, Path("/root"))
        self.assertGreater(seen, 100)

    def test_schema_patterns_are_the_policy_patterns(self):
        specs = server.all_specs(True)
        self.assertEqual(specs["project_status"].schema["properties"]["project"]["pattern"], policy.PROJECT_NAME_RE)
        self.assertEqual(specs["script_get"].schema["properties"]["id"]["pattern"], policy.SCRIPT_ID_RE)
        self.assertEqual(specs["pronounce_set"].schema["properties"]["word"]["pattern"], policy.WORD_RE)
        self.assertEqual(specs["pronounce_set"].schema["properties"]["spoken"]["pattern"], policy.SPOKEN_RE)
        self.assertEqual(specs["script_check"].schema["properties"]["ids"]["maxItems"], policy.MAX_SCRIPT_IDS)


class Words(unittest.TestCase):
    def test_word(self):
        for ok in ("PKCE", "gRPC", "C++", "node.js", "O'Reilly", "k8s", "A", "x-ray", "3d", "a" * 40):
            self.assertIsNone(policy.validate_word(ok), ok)
        for bad in ("", "1234", "42", "-a", ".a", "a b", "a/b", "a\n", "a" * 41, "é", "ａ", "a;b", "a\x00", None, 3, "+1"):
            self.assertIsNotNone(policy.validate_word(bad), repr(bad))

    def test_spoken(self):
        for ok in ("pixie", "sea surf", "G.A.", "it's", "a-b, c", "x" * 80):
            self.assertIsNone(policy.validate_spoken(ok), ok)
        for bad in ("", "x" * 81, "a\nb", "a<b", "«x»", "é", "a\x00", "a‮b", "{x}", "$(x)", None, "   "):
            self.assertIsNotNone(policy.validate_spoken(bad), repr(bad))

    def test_common_words(self):
        for w in ("the", "and", "of", "to", "a", "in", "is", "it", "you", "that", "he", "was", "for", "on", "are", "with", "as", "I", "his", "they",
                  "be", "at", "one", "have", "this", "from", "The", "AND", "i"):
            self.assertTrue(policy.is_common_word(w), w)
        for w in ("PKCE", "Okta", "kubernetes", "SQL"):
            self.assertFalse(policy.is_common_word(w), w)


class EnvAndCodes(unittest.TestCase):
    def test_new_env_vars_pass_from_the_server_environment_only(self):
        parent = {"PATH": "/usr/bin", "HOME": "/h", "NARRATE_FEATURES": "svg,arabic", "EXPLAINER_PRONOUNCE_FILE": "/p.json", "EXPLAINER_BROWSER": "/b",
                  "EXPLAINER_USER_VISUALS_DIR": "/v", "EXPLAINER_TTS_DIR": "/x", "EXPLAINER_CLI_TIMEOUT": "9", "NARRATE_EVENTS_FILE": "/e", "NODE_OPTIONS": "--x"}
        env = policy.child_env(parent, Path("/l"), Path("/j"))
        for k in ("NARRATE_FEATURES", "EXPLAINER_PRONOUNCE_FILE", "EXPLAINER_BROWSER", "EXPLAINER_USER_VISUALS_DIR"):
            self.assertEqual(env[k], parent[k])
        for k in ("EXPLAINER_TTS_DIR", "EXPLAINER_CLI_TIMEOUT", "NARRATE_EVENTS_FILE", "NODE_OPTIONS"):
            self.assertNotIn(k, env)
        self.assertNotIn("NARRATE_FEATURES", policy.child_env({"PATH": "/usr/bin"}, Path("/l"), Path("/j")))

    def test_codes_exist_and_do_not_clash(self):
        ev = support.load_events()
        for c in ("project_exists", "conflict", "too_large", "confirmation_unavailable", "declined", "project_busy"):
            self.assertIn(c, policy.SERVER_CODES)
            self.assertNotIn(c, ev.ERROR_CODES)
        for c in policy.CLI_PASSTHROUGH:
            self.assertIn(c, ev.ERROR_CODES)
        self.assertEqual(policy.map_cli_code("lock_busy"), "internal")
        self.assertEqual(policy.map_cli_code(None), "internal")
        self.assertEqual(policy.map_cli_code("script_invalid"), "script_invalid")
        for c in project_tools.CLI_MESSAGES:
            self.assertIn(c, policy.CLI_PASSTHROUGH)
        self.assertEqual(set(project_tools.CLI_MESSAGES), set(policy.CLI_PASSTHROUGH))


class DriftAgainstTheCli(unittest.TestCase):
    def test_script_id_regex_mirrors_env_py(self):
        src = (EV / "env.py").read_text()
        m = re.search(r'^SCRIPT_ID_RE = re\.compile\(r"([^"]+)"\)', src, re.M)
        self.assertIsNotNone(m)
        self.assertEqual("^" + m.group(1) + "$", policy.SCRIPT_ID_RE)

    def test_size_caps_mirror_validation_py(self):
        src = (EV / "validation.py").read_text()
        m = re.search(r"^MAX_LEDGER_BYTES, MAX_SOURCE_BYTES = ([\d_]+), ([\d_]+)", src, re.M)
        self.assertIsNotNone(m)
        self.assertEqual((int(m.group(1).replace("_", "")), int(m.group(2).replace("_", ""))), (project_tools.MAX_LEDGER_BYTES, project_tools.MAX_SOURCE_BYTES))

    def test_resource_target_allowlist(self):
        self.assertEqual(policy.parse_resource_target("scripts", "demo"), (("scripts", "demo.json"), "demo.json", "application/json"))
        self.assertEqual(policy.parse_resource_target("scripts", "demo.json"), (("scripts", "demo.json"), "demo.json", "application/json"))
        self.assertEqual(policy.parse_resource_target("transcripts", "demo.md"), (("transcripts", "demo.md"), "demo.md", "text/markdown"))
        self.assertEqual(policy.parse_resource_target("review", "demo"), (("out", "review", "demo.png"), "demo.png", "image/png"))
        self.assertEqual(policy.parse_resource_target("ledger", None), (("ledger.json",), "ledger.json", "application/json"))
        self.assertEqual(policy.parse_resource_target("source", "source.txt"), (("source.txt",), "source.txt", "text/plain"))
        self.assertEqual(policy.parse_resource_target("report", "report"), (("report.md",), "report.md", "text/markdown"))
        for bad in (("public", "x"), ("out", "demo.mp4"), ("scripts", "../x"), ("scripts", "a/b"), ("ledger", "other.json"), ("review", "Bad")):
            self.assertIsNone(policy.parse_resource_target(*bad), bad)

    def test_candidate_cap_leaves_room_for_the_server_cap(self):
        src = (EV / "explainer.py").read_text()
        m = re.search(r"^MAX_CANDIDATE_BYTES = ([\d_]+)", src, re.M)
        self.assertGreater(int(m.group(1).replace("_", "")), policy.MAX_SCRIPT_BYTES)


if __name__ == "__main__":
    unittest.main()
