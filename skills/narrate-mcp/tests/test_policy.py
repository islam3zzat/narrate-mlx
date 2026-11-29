import math
import unittest
from pathlib import Path

import support  # noqa: F401  (sets sys.path)
import policy

V = ["af_heart", "am_adam"]


class ValidateSpeak(unittest.TestCase):
    def ok(self, params):
        r = policy.validate_speak(params, V)
        self.assertIsInstance(r, policy.SpeakParams, r if isinstance(r, policy.PolicyError) and r.message else r)
        return r

    def bad(self, params):
        r = policy.validate_speak(params, V)
        self.assertIsInstance(r, policy.PolicyError)
        self.assertEqual(r.code, "invalid_params")
        return r

    def test_defaults(self):
        p = self.ok({"text": "hello"})
        self.assertEqual((p.voice, p.speed, p.lang), ("af_heart", 1.0, "en"))
        self.assertEqual(p.public(), {"voice": "af_heart", "speed": 1.0, "lang": "en", "chars": 5})

    def test_voice_allowlist(self):
        self.ok({"text": "x", "voice": "am_adam"})
        for v in ("af_nope", "", "../../etc/passwd", "--model", None, 3, ["af_heart"]):
            self.bad({"text": "x", "voice": v})

    def test_text_limits(self):
        self.ok({"text": "a" * 8000})
        self.ok({"text": "\U0001F600" * 8000})  # 4 bytes each = 32000 <= 32 KB
        self.bad({"text": ""})
        self.bad({"text": "a" * 8001})
        self.bad({"text": "a\x00b"})
        self.bad({"text": "\ud800"})  # lone surrogate cannot become UTF-8
        for t in (None, 5, ["x"]):
            self.bad({"text": t})
        self.bad({})
        self.assertLessEqual(policy.MAX_TEXT_CHARS * 4, policy.MAX_TEXT_BYTES)

    def test_speed(self):
        self.assertEqual(self.ok({"text": "x", "speed": 2}).speed, 2.0)
        self.ok({"text": "x", "speed": 0.5})
        for s in (True, "1.0", None, math.nan, math.inf, -math.inf, [1], -3, 0, -0.5, 0.49, 2.01, 1e308, -1e-5):
            self.bad({"text": "x", "speed": s})

    def test_speed_range_mirrors_speak(self):
        src = (support.REPO / "skills/speak/speak.py").read_text()
        import re
        lo = float(re.search(r"^SPEED_MIN\s*=\s*([0-9.]+)", src, re.M).group(1))
        hi = float(re.search(r"^SPEED_MAX\s*=\s*([0-9.]+)", src, re.M).group(1))
        self.assertEqual((policy.SPEED_MIN, policy.SPEED_MAX), (lo, hi), "policy.SPEED_* drifted from skills/speak/speak.py")

    def test_lang_only_en(self):
        self.ok({"text": "x", "lang": "en"})
        for lang in ("ar", "EN", "", None):
            self.bad({"text": "x", "lang": lang})

    def test_unknown_and_dangerous_keys(self):
        for k in ("model", "out", "path", "env", "argv", "timeout", "events_file", "workdir", "uv", "diacritize", "no_wait"):
            self.bad({"text": "x", k: "v"})
        self.bad("text")
        self.bad(["text"])
        self.bad(None)


class Argv(unittest.TestCase):
    def test_golden(self):
        p = policy.SpeakParams("hello -n world", "af_heart", 1.25)
        argv = policy.speak_argv("/u/uv", Path("/r/skills/speak"), Path("/j/j_0123456789abcdef"), p)
        self.assertEqual(argv, [
            "/u/uv", "run", "--no-sync", "--project", "/r/skills/speak", "python", "/r/skills/speak/speak.py",
            "--model", "kokoro", "--voice", "af_heart", "--speed=1.25", "--out", "/j/j_0123456789abcdef/out.wav"])
        self.assertNotIn(p.text, argv)  # text goes through stdin only
        neg = policy.speak_argv("/u/uv", Path("/s"), Path("/j"), policy.SpeakParams("x", "af_heart", -1e-05))
        self.assertIn("--speed=-1e-05", neg)  # one token: never parsed as a flag
        self.assertNotIn("--speed", neg)
        for flag in ("--no-wait", "--timings", "--text", "--lang", "--events", "--events-file"):
            self.assertNotIn(flag, argv)


class ChildEnv(unittest.TestCase):
    def test_allowlist(self):
        parent = {
            "PATH": "/usr/bin", "HOME": "/Users/u", "USER": "u", "LOGNAME": "u", "LANG": "en_US.UTF-8", "LC_ALL": "C", "LC_CTYPE": "UTF-8",
            "HF_HOME": "/hf", "HF_HUB_CACHE": "/hfc", "HF_HUB_OFFLINE": "1", "UV_CACHE_DIR": "/uvc", "SSL_CERT_FILE": "/ca.pem",
            "HTTPS_PROXY": "http://p:1", "https_proxy": "http://p:1", "NO_PROXY": "x", "ALL_PROXY": "y", "REQUESTS_CA_BUNDLE": "/b.pem", "SSL_CERT_DIR": "/certs",
            "NARRATE_ANYTHING": "1", "AWS_SECRET_ACCESS_KEY": "s", "GITHUB_TOKEN": "t",
            "NARRATE_LOCK_HELD": "99", "NARRATE_LOCK_NOWAIT": "1", "NARRATE_EVENTS": "1", "NARRATE_EVENTS_FILE": "/x",
            "PYTHONPATH": "/evil", "PYTHONSTARTUP": "/evil.py", "VIRTUAL_ENV": "/v", "DYLD_INSERT_LIBRARIES": "/e.dylib",
            "LD_PRELOAD": "/e.so", "NARRATE_LOCK_DIR": "/elsewhere", "TMPDIR": "/tmp/other", "EXPLAINER_TTS_DIR": "/x", "NODE_OPTIONS": "--x",
        }
        env = policy.child_env(parent, Path("/h/.cache/narrate-mlx"), Path("/h/jobs/j_0123456789abcdef"))
        for gone in ("NARRATE_LOCK_HELD", "NARRATE_LOCK_NOWAIT", "NARRATE_EVENTS", "NARRATE_EVENTS_FILE", "PYTHONPATH", "PYTHONSTARTUP",
                     "VIRTUAL_ENV", "DYLD_INSERT_LIBRARIES", "LD_PRELOAD", "EXPLAINER_TTS_DIR", "NODE_OPTIONS"):
            self.assertNotIn(gone, env)
        self.assertEqual(env["NARRATE_LOCK_DIR"], "/h/.cache/narrate-mlx")  # the server's value, not the parent's
        self.assertEqual(env["TMPDIR"], "/h/jobs/j_0123456789abcdef/tmp")
        self.assertEqual(env["LC_ALL"], "C")
        self.assertEqual(env["HF_HOME"], "/hf")
        for kept in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "ALL_PROXY", "REQUESTS_CA_BUNDLE", "SSL_CERT_DIR"):
            self.assertIn(kept, env)
        for gone in ("NARRATE_ANYTHING", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN"):
            self.assertNotIn(gone, env)
        self.assertEqual(env["PATH"], "/usr/bin:/Users/u/.local/bin:/opt/homebrew/bin")
        expected = {k for k in policy.ENV_ALLOW if k in parent} | {"TMPDIR", "NARRATE_LOCK_DIR"}
        self.assertEqual(set(env) - {"LC_ALL", "LC_CTYPE"}, expected)

    def test_path_not_duplicated_and_minimal_parent(self):
        env = policy.child_env({"PATH": "/opt/homebrew/bin:/usr/bin", "HOME": "/h"}, Path("/l"), Path("/j"))
        self.assertEqual(env["PATH"].split(":").count("/opt/homebrew/bin"), 1)
        env = policy.child_env({}, Path("/l"), Path("/j"))
        self.assertEqual(env["PATH"], "/opt/homebrew/bin")


class JobId(unittest.TestCase):
    def test_regex(self):
        self.assertTrue(policy.is_job_id("j_0123456789abcdef"))
        for bad in ("j_0123456789ABCDEF", "j_0123456789abcde", "j_0123456789abcdef0", "../j_0123456789abcdef", "j_0123456789abcdef\n",
                    "", None, 5, "j_0123456789abcdeg", " j_0123456789abcdef"):
            self.assertFalse(policy.is_job_id(bad), bad)


if __name__ == "__main__":
    unittest.main()
