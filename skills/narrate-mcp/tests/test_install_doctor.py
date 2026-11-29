"""Security and QA tests for T-011: scripts/mcp_config.py, install.sh, uninstall.sh, and probe.py."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import support

REPO = support.REPO
MCP_DIR = REPO / "skills/narrate-mcp"
MCP_CONFIG = REPO / "scripts/mcp_config.py"


class McpConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nm-cfg-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(os.path.realpath(self._tmp.name))

    def run_cfg(self, *args, check=False):
        return subprocess.run(
            [sys.executable, str(MCP_CONFIG), *args],
            capture_output=True, text=True, check=check,
        )

    def test_snippet_and_desktop_install_merge_backup_force_and_uninstall(self):
        uv_bin = "/opt/homebrew/bin/uv"
        cfg = self.tmp / "Claude/claude_desktop_config.json"

        # Snippet outputs valid JSON pointing into REPO
        snip = self.run_cfg("desktop-snippet", "--repo", str(REPO), "--uv", uv_bin, check=True)
        doc = json.loads(snip.stdout)
        entry = doc["mcpServers"]["narrate"]
        self.assertEqual(entry["command"], uv_bin)
        self.assertEqual(entry["args"][0:4], ["run", "--no-sync", "--project", str(MCP_DIR.resolve())])

        # Fresh install creates 0600 file
        r1 = self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", uv_bin, "--config", str(cfg))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(stat.S_IMODE(os.lstat(cfg).st_mode), 0o600)
        self.assertEqual(self.run_cfg("desktop-status", "--repo", str(REPO), "--config", str(cfg), check=True).stdout.strip(), "this-repo")

        # Idempotent re-run leaves no backups
        r2 = self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", uv_bin, "--config", str(cfg))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual([p.name for p in cfg.parent.iterdir()], ["claude_desktop_config.json"])

        # Seed existing unrelated keys and servers, plus narrate pointing elsewhere
        orig = {
            "globalShortcut": "Cmd+Shift+M",
            "mcpServers": {
                "other": {"command": "node", "args": ["srv.js"]},
                "narrate": {"command": uv_bin, "args": ["run", "--project", "/other/repo/skills/narrate-mcp", "python", "/other/repo/skills/narrate-mcp/server.py"]},
            },
        }
        orig_text = json.dumps(orig, indent=2)
        cfg.write_text(orig_text, encoding="utf-8")
        self.assertEqual(self.run_cfg("desktop-status", "--repo", str(REPO), "--config", str(cfg), check=True).stdout.strip(), "other-repo")

        # Without --force, conflict exits 2 and preserves original file with no backup
        rc = self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", uv_bin, "--config", str(cfg))
        self.assertEqual(rc.returncode, 2)
        self.assertEqual(cfg.read_text(encoding="utf-8"), orig_text)
        self.assertEqual([p.name for p in cfg.parent.iterdir()], ["claude_desktop_config.json"])

        # Uninstall does NOT touch a foreign narrate entry
        ru_other = self.run_cfg("desktop-uninstall", "--repo", str(REPO), "--config", str(cfg), check=True)
        self.assertIn("skipped", ru_other.stdout)
        self.assertEqual(cfg.read_text(encoding="utf-8"), orig_text)

        # With --force, backup holds exact pre-edit bytes and other servers stay intact
        rf = self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", uv_bin, "--config", str(cfg), "--force", check=True)
        self.assertIn("backup:", rf.stdout)
        baks = sorted(cfg.parent.glob("claude_desktop_config.json.bak.*"))
        self.assertEqual(len(baks), 1)
        self.assertEqual(stat.S_IMODE(os.lstat(baks[0]).st_mode), 0o600)
        self.assertEqual(baks[0].read_text(encoding="utf-8"), orig_text)
        updated = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(updated["globalShortcut"], "Cmd+Shift+M")
        self.assertEqual(updated["mcpServers"]["other"], {"command": "node", "args": ["srv.js"]})
        self.assertEqual(updated["mcpServers"]["narrate"], entry)

        # Uninstall when pointing to this repo removes only narrate and writes a backup
        ru_mine = self.run_cfg("desktop-uninstall", "--repo", str(REPO), "--config", str(cfg), check=True)
        self.assertTrue(ru_mine.stdout.startswith("removed"), ru_mine.stdout)
        after = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertNotIn("narrate", after["mcpServers"])
        self.assertEqual(after["mcpServers"]["other"], {"command": "node", "args": ["srv.js"]})
        self.assertEqual(len(list(cfg.parent.glob("claude_desktop_config.json.bak.*"))), 2)

    def test_security_refuses_symlinks_hardlinks_oversized_and_invalid_json(self):
        outside = self.tmp / "outside.json"
        outside.write_text("{}", encoding="utf-8")

        # Symlinked file
        sym = self.tmp / "sym.json"
        os.symlink(outside, sym)
        self.assertNotEqual(self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", "uv", "--config", str(sym)).returncode, 0)
        self.assertNotEqual(self.run_cfg("desktop-uninstall", "--repo", str(REPO), "--config", str(sym)).returncode, 0)
        self.assertNotEqual(self.run_cfg("claude-status", "--repo", str(REPO), "--claude-config", str(sym)).returncode, 0)

        # Symlinked parent directory
        real_dir = self.tmp / "real_dir"
        real_dir.mkdir()
        link_dir = self.tmp / "link_dir"
        os.symlink(real_dir, link_dir)
        self.assertNotEqual(self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", "uv", "--config", str(link_dir / "cfg.json")).returncode, 0)

        # Hardlink
        hard = self.tmp / "hard.json"
        os.link(outside, hard)
        self.assertNotEqual(self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", "uv", "--config", str(hard)).returncode, 0)

        # Oversized config (> 2 MB)
        big = self.tmp / "big.json"
        big.write_bytes(b"{" + b" " * (2 * 1024 * 1024 + 10) + b"}")
        self.assertNotEqual(self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", "uv", "--config", str(big)).returncode, 0)

    def test_preserves_utf8_rejects_bad_json_and_detects_concurrent_write(self):
        uv_bin = "/opt/homebrew/bin/uv"
        cfg = self.tmp / "Claude/claude_desktop_config.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"note": "مرحبا — café", "mcpServers": {}}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        self.assertEqual(self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", uv_bin, "--config", str(cfg)).returncode, 0)
        raw_after_install = cfg.read_text(encoding="utf-8")
        self.assertIn("مرحبا — café", raw_after_install)
        self.assertNotIn("\\u0645", raw_after_install)

        self.assertEqual(self.run_cfg("desktop-uninstall", "--repo", str(REPO), "--config", str(cfg)).returncode, 0)
        raw_after_uninstall = cfg.read_text(encoding="utf-8")
        self.assertIn("مرحبا — café", raw_after_uninstall)
        self.assertNotIn("\\u0645", raw_after_uninstall)

        for label, bad_text in (
            ("dup", '{"mcpServers": {}, "mcpServers": {}}\n'),
            ("overflow", '{"val": 1e400, "mcpServers": {}}\n'),
            ("infinity", '{"val": Infinity, "mcpServers": {}}\n'),
            ("nan", '{"val": NaN, "mcpServers": {}}\n'),
        ):
            bad = self.tmp / f"{label}.json"
            bad.write_text(bad_text, encoding="utf-8")
            r = self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", uv_bin, "--config", str(bad))
            self.assertNotEqual(r.returncode, 0, f"{label} should fail")
            self.assertEqual(bad.read_text(encoding="utf-8"), bad_text)

        # Concurrent modification between read and atomic replace is rejected without clobbering
        sys.path.insert(0, str(REPO / "scripts"))
        import mcp_config  # noqa: E402
        loaded = mcp_config._read_json_config(cfg)
        self.assertIsNotNone(loaded)
        _, _, mode, sig = loaded
        concurrent_bytes = b'{"concurrent": true, "mcpServers": {}}\n'
        cfg.write_bytes(concurrent_bytes)
        before_baks = sorted(p.name for p in cfg.parent.glob("*.bak.*"))
        with self.assertRaises(mcp_config.ConfigError):
            mcp_config._write_with_backup(cfg, {"stale": True}, concurrent_bytes, mode, sig)
        self.assertEqual(cfg.read_bytes(), concurrent_bytes)
        self.assertEqual([p.name for p in cfg.parent.iterdir() if p.name.endswith(".tmp")], [])
        self.assertEqual(sorted(p.name for p in cfg.parent.glob("*.bak.*")), before_baks)

        # Deeply nested JSON raises ConfigError cleanly (not uncaught RecursionError)
        deep = self.tmp / "deep.json"
        deep.write_text('{"a":' * 1500 + '1' + '}' * 1500, encoding="utf-8")
        self.assertNotEqual(self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", "uv", "--config", str(deep)).returncode, 0)

        # Non-object top level
        arr = self.tmp / "arr.json"
        arr.write_text("[]", encoding="utf-8")
        self.assertNotEqual(self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", "uv", "--config", str(arr)).returncode, 0)

    def test_non_ascii_preservation_and_malformed_json_rejection(self):
        cfg = self.tmp / "desktop.json"
        original = {"customNote": "café 日本語 — keep verbatim", "mcpServers": {}}
        cfg.write_text(json.dumps(original, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        r = self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", "/opt/homebrew/bin/uv", "--config", str(cfg), check=True)
        self.assertIn("updated", r.stdout)
        raw_after = cfg.read_text(encoding="utf-8")
        self.assertIn("café 日本語 — keep verbatim", raw_after)
        self.assertNotIn("\\u65e5", raw_after)

        # Reject duplicate keys, NaN, Infinity, and overflow 1e400 without overwriting
        for bad_body in (
            '{"a": 1, "a": 2}',
            '{"mcpServers": {}, "x": 1e400}',
            '{"mcpServers": {}, "x": Infinity}',
            '{"mcpServers": {}, "x": NaN}',
            '{"mcpServers": {}, "s": "\\ud800"}',
            '{"mcpServers": {"narrate": {"command": "uv", "args": ["--project", "a\\u0000b"]}}}',
        ):
            bad_cfg = self.tmp / "bad.json"
            bad_cfg.write_text(bad_body, encoding="utf-8")
            res = self.run_cfg("desktop-install", "--repo", str(REPO), "--uv", "/opt/homebrew/bin/uv", "--config", str(bad_cfg))
            self.assertNotEqual(res.returncode, 0, bad_body)
            self.assertEqual(bad_cfg.read_text(encoding="utf-8"), bad_body)

    def test_write_atomic_detects_concurrent_modification(self):
        import sys as _sys
        _sys.path.insert(0, str(REPO / "scripts"))
        try:
            import mcp_config
        finally:
            _sys.path.pop(0)

        cfg = self.tmp / "concurrent.json"
        cfg.write_text('{"a": 1}\n', encoding="utf-8")
        _, _, mode, sig = mcp_config._read_json_config(cfg)
        # Another writer updates the file in the read-modify-write window
        cfg.write_text('{"a": 1, "concurrent": true}\n', encoding="utf-8")
        with self.assertRaises(mcp_config.ConfigError):
            mcp_config._write_atomic(cfg, b'{"a": 2}\n', mode, expected_stat=sig)
        self.assertEqual(cfg.read_text(encoding="utf-8"), '{"a": 1, "concurrent": true}\n')

        # Creating when file appears concurrently also refuses
        new_cfg = self.tmp / "new_concurrent.json"
        new_cfg.write_text('{"winner": true}\n', encoding="utf-8")
        with self.assertRaises(mcp_config.ConfigError):
            mcp_config._write_atomic(new_cfg, b'{"loser": true}\n', 0o600, expected_stat=None)
        self.assertEqual(new_cfg.read_text(encoding="utf-8"), '{"winner": true}\n')

    def test_claude_status_and_owns_repo(self):
        ccfg = self.tmp / ".claude.json"
        self.assertEqual(self.run_cfg("claude-status", "--repo", str(REPO), "--claude-config", str(ccfg), check=True).stdout.strip(), "missing")
        self.assertEqual(self.run_cfg("claude-owns-repo", "--repo", str(REPO), "--claude-config", str(ccfg)).returncode, 1)

        ccfg.write_text(json.dumps({"mcpServers": {"narrate": {"command": "uv", "args": ["run", "--project", str(MCP_DIR.resolve()), "python", str((MCP_DIR / "server.py").resolve())]}}}))
        self.assertEqual(self.run_cfg("claude-status", "--repo", str(REPO), "--claude-config", str(ccfg), check=True).stdout.strip(), "this-repo")
        self.assertEqual(self.run_cfg("claude-owns-repo", "--repo", str(REPO), "--claude-config", str(ccfg)).returncode, 0)


class InstallUninstallShellTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nm-sh-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.skills_dir = self.tmp / "skills_out"
        self.claude_cfg = self.home / ".claude.json"
        self.desktop_cfg = self.home / "Library/Application Support/Claude/claude_desktop_config.json"
        self.claude_log = self.tmp / "claude.log"

        # Fake `uv` binary (executable stub so find_uv picks it cleanly)
        uv = self.bin_dir / "uv"
        uv.write_text("#!/bin/sh\necho uv-stub\n", encoding="utf-8")
        uv.chmod(0o755)

        # Fake `claude` CLI recording calls and mutating $CLAUDE_CONFIG like `claude mcp add/remove --scope user`
        claude = self.bin_dir / "claude"
        claude.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"log = Path({str(self.claude_log)!r})\n"
            "with log.open('a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "cfg = Path(os.environ['CLAUDE_CONFIG'])\n"
            "doc = json.loads(cfg.read_text()) if cfg.exists() else {}\n"
            "servers = doc.setdefault('mcpServers', {})\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['mcp', 'add']:\n"
            "    sep = args.index('--')\n"
            "    name = args[sep - 1]\n"
            "    servers[name] = {'command': args[sep + 1], 'args': args[sep + 2:]}\n"
            "    cfg.write_text(json.dumps(doc, indent=2))\n"
            "elif args[:2] == ['mcp', 'remove']:\n"
            "    servers.pop(args[-1], None)\n"
            "    cfg.write_text(json.dumps(doc, indent=2))\n",
            encoding="utf-8",
        )
        claude.chmod(0o755)

    def run_sh(self, script_name: str, extra_env: dict | None = None):
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            "SKILL_DIRS": str(self.skills_dir),
            "CLAUDE_CONFIG": str(self.claude_cfg),
            "CLAUDE_DESKTOP_CONFIG": str(self.desktop_cfg),
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(["bash", str(REPO / "scripts" / script_name)], env=env, capture_output=True, text=True)

    def test_install_and_uninstall_scoped_to_this_repo(self):
        # 1) Default install (mcp default on, MCP=all) registers both Claude Code and Claude Desktop
        r1 = self.run_sh("install.sh")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertTrue((self.skills_dir / "explainer-video").is_symlink())
        self.assertTrue(self.desktop_cfg.is_file())
        calls = [json.loads(line) for line in self.claude_log.read_text().splitlines()]
        self.assertEqual(calls[0][:5], ["mcp", "add", "--scope", "user", "narrate"])
        self.assertIn("narrate", json.loads(self.desktop_cfg.read_text())["mcpServers"])

        # 2) Idempotent re-run succeeds without duplicating
        r2 = self.run_sh("install.sh")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)

        # 3) uninstall removes our links, Claude Code MCP entry, and Desktop entry
        ru = self.run_sh("uninstall.sh")
        self.assertEqual(ru.returncode, 0, ru.stdout + ru.stderr)
        self.assertFalse((self.skills_dir / "explainer-video").exists())
        self.assertNotIn("narrate", json.loads(self.claude_cfg.read_text())["mcpServers"])
        self.assertNotIn("narrate", json.loads(self.desktop_cfg.read_text())["mcpServers"])

        # 4) Foreign entries are NEVER removed by uninstall
        foreign = {"command": "uv", "args": ["run", "--project", "/other/repo/skills/narrate-mcp", "python", "/other/repo/skills/narrate-mcp/server.py"]}
        self.claude_cfg.write_text(json.dumps({"mcpServers": {"narrate": foreign}}))
        self.desktop_cfg.write_text(json.dumps({"mcpServers": {"narrate": foreign}}))
        ru2 = self.run_sh("uninstall.sh")
        self.assertEqual(ru2.returncode, 0)
        self.assertIn("narrate", json.loads(self.claude_cfg.read_text())["mcpServers"])
        self.assertIn("narrate", json.loads(self.desktop_cfg.read_text())["mcpServers"])

    def test_install_mcp_modes_and_opt_outs(self):
        # NARRATE_FEATURES=-mcp skips both Claude Code and Desktop while linking skills
        r_off = self.run_sh("install.sh", {"NARRATE_FEATURES": "-mcp"})
        self.assertEqual(r_off.returncode, 0, r_off.stdout + r_off.stderr)
        self.assertTrue((self.skills_dir / "explainer-video").is_symlink())
        self.assertFalse(self.claude_log.exists())
        self.assertFalse(self.desktop_cfg.exists())

        # MCP=none and MCP=0 also skip both
        for val in ("none", "0"):
            r_skip = self.run_sh("install.sh", {"MCP": val})
            self.assertEqual(r_skip.returncode, 0, r_skip.stdout + r_skip.stderr)
            self.assertFalse(self.claude_log.exists())
            self.assertFalse(self.desktop_cfg.exists())

        # MCP=code registers Claude Code and prints Desktop snippet without writing desktop_cfg
        r_code = self.run_sh("install.sh", {"MCP": "code"})
        self.assertEqual(r_code.returncode, 0, r_code.stdout + r_code.stderr)
        self.assertIn('"mcpServers"', r_code.stdout)
        self.assertFalse(self.desktop_cfg.exists())
        self.assertEqual(len(self.claude_log.read_text().splitlines()), 1)

        # Clean up claude_log / claude_cfg before testing MCP=desktop
        self.claude_log.unlink()
        self.claude_cfg.unlink()

        # MCP=desktop with NARRATE_FEATURES=-mcp edits desktop_cfg only
        r_desk = self.run_sh("install.sh", {"NARRATE_FEATURES": "-mcp", "MCP": "desktop"})
        self.assertEqual(r_desk.returncode, 0, r_desk.stdout + r_desk.stderr)
        self.assertFalse(self.claude_log.exists())
        self.assertTrue(self.desktop_cfg.is_file())

        # Unknown MCP value fails clearly
        r_bad = self.run_sh("install.sh", {"MCP": "bogus"})
        self.assertNotEqual(r_bad.returncode, 0)
        self.assertIn("unknown MCP=bogus", r_bad.stdout + r_bad.stderr)


class ProbeTest(unittest.TestCase):
    def test_live_stdio_probe(self):
        r = subprocess.run(
            [sys.executable, str(MCP_DIR / "probe.py")],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout.strip(), r"^\d+ tools, \d+ prompts$")


class DoctorJobsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nm-docjobs-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.jobs_root = self.tmp / "jobs"
        self.jobs_root.mkdir(mode=0o700)
        self.pgids: list[int] = []
        self.addCleanup(self._reap)

    def _reap(self):
        import signal
        for g in self.pgids:
            try:
                os.killpg(g, signal.SIGKILL)
            except OSError:
                pass

    def _start_sup(self, jd: Path) -> dict:
        import time
        import jobsup
        import runner
        log = os.open(jd / "stderr.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        cli = [sys.executable, "-c", "import time; time.sleep(60)"]
        subprocess.Popen(
            [sys.executable, "-I", str(MCP_DIR / "jobsup.py"), str(jd), repr(time.time() + 300), "--grace", "0.5", "--", *cli],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log, start_new_session=True, cwd=jd,
        ).wait(10)
        os.close(log)
        sup = None
        end = time.monotonic() + 10
        while sup is None and time.monotonic() < end:
            sup = jobsup.read_sup(jd)
            time.sleep(0.05)
        self.assertIsNotNone(sup)
        self.pgids.append(sup["pgid"])
        return {"pid": sup["pid"], "pgid": sup["pgid"], "started": runner.ps_started(sup["pid"]), "sup": True}

    def test_inspect_jobs_adoptable_live_finalizable_and_leftover(self):
        import time
        from unittest import mock
        import jobs
        import jobsup
        import probe
        import runner

        store = jobs.JobStore(self.jobs_root)
        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        dead_owner = {"pid": dead.pid, "started": "Thu Jan  1 00:00:00 1970"}
        live_owner = {"pid": os.getpid(), "started": runner.ps_started(os.getpid())}
        params = {"voice": "af_heart", "speed": 1.0, "lang": "en", "chars": 3}

        # 1) Adoptable: dead owner, live supervisor
        r_adopt = store.create("speak", params, "hi", dead_owner, time.time() - 10)
        c_adopt = self._start_sup(store.job_dir(r_adopt["id"]))
        store.save({**r_adopt, "state": "running", "began": time.time() - 10, "child": c_adopt})

        # 2) Live owner + live supervisor: neither adoptable nor leftover
        r_live = store.create("speak", params, "hi", live_owner, time.time() - 5)
        c_live = self._start_sup(store.job_dir(r_live["id"]))
        store.save({**r_live, "state": "running", "began": time.time() - 5, "child": c_live})

        # 3) Finalizable: dead owner, dead supervisor, valid exit.json
        r_fin = store.create("speak", params, "hi", dead_owner, time.time() - 20)
        store.save({**r_fin, "state": "running", "began": time.time() - 20,
                    "child": {"pid": dead.pid, "pgid": dead.pid, "started": "Thu Jan  1 00:00:00 1970", "sup": True}})
        jobsup.write_json_atomic(str(store.job_dir(r_fin["id"])), jobsup.EXIT_FILE,
                                 {"v": 1, "code": 0, "signal": None, "timed_out": False, "cancelled": False, "finished": time.time()})

        # 4) Leftover supervisor with no live job record (plus ANSI control chars in cmdline)
        orphan_pid = 888888
        fake_row = (orphan_pid, orphan_pid, os.getuid(), "Ss", c_adopt["started"],
                    f"/usr/bin/python3 -I {MCP_DIR / 'jobsup.py'} /tmp/j_orphan\x1b[31m 9999999999 -- cmd")
        real_ps_table = runner._ps_table

        def patched_ps():
            return [row for row in real_ps_table() if row[0] in (c_adopt["pid"], c_live["pid"])] + [fake_row]

        with mock.patch.object(runner, "_ps_table", patched_ps):
            rep = probe.inspect_jobs(self.jobs_root)

        self.assertIsNone(rep["jobs_root_error"])
        self.assertEqual([a["id"] for a in rep["adoptable"]], [r_adopt["id"]])
        self.assertEqual([f["id"] for f in rep["finalizable"]], [r_fin["id"]])
        self.assertEqual([lv["pid"] for lv in rep["leftover_supervisors"]], [orphan_pid])
        self.assertNotIn("\x1b", rep["leftover_supervisors"][0]["job_dir"])

    def test_inspect_jobs_symlink_root_and_cli_modes(self):
        import probe

        # Missing root is clean
        rep_missing = probe.inspect_jobs(self.tmp / "missing")
        self.assertIsNone(rep_missing["jobs_root_error"])
        self.assertEqual((rep_missing["adoptable"], rep_missing["finalizable"]), ([], []))

        # Symlink root is refused safely
        sym = self.tmp / "sym_jobs"
        os.symlink(self.jobs_root, sym)
        rep_sym = probe.inspect_jobs(sym)
        self.assertIsNotNone(rep_sym["jobs_root_error"])

        # CLI --jobs --json and plain text work with stdlib python (no mcp import needed)
        for flag in ("--json", None):
            cmd = [sys.executable, str(MCP_DIR / "probe.py"), "--jobs", "--jobs-root", str(self.jobs_root)]
            if flag:
                cmd.append(flag)
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            if flag:
                data = json.loads(r.stdout)
                self.assertIn("adoptable", data)
                self.assertIn("leftover_supervisors", data)


if __name__ == "__main__":
    unittest.main()
