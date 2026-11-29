"""projects.py: the root preflight, symlink and permission refusals, the project scan, capped reads, the lock and compare-and-swap writes."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import support
import projects
from projects import ProjectError, ProjectStore, sha256_hex


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nm")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.root = self.tmp / "projects"
        self.store = ProjectStore(self.root)
        projects.preflight_root(self.root, home=self.home, repo=support.REPO, cache_dir=self.home / ".cache/narrate-mlx")

    def make(self, name="demo", **files):
        d = self.root / name
        (d / "scripts").mkdir(parents=True, exist_ok=True)
        for rel, text in files.items():
            p = d / rel.replace("__", "/")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        return d

    def code(self, fn, *a, **kw):
        with self.assertRaises(ProjectError) as cm:
            fn(*a, **kw)
        return cm.exception.code


class Root(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nm")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.home = self.tmp / "home"
        self.home.mkdir()

    def pre(self, root, **kw):
        projects.preflight_root(root, **{"home": self.home, "repo": support.REPO, "cache_dir": self.home / ".cache/narrate-mlx", **kw})

    def refused(self, root, **kw):
        with self.assertRaises(OSError) as cm:
            self.pre(root, **kw)
        self.assertNotIn("\n", str(cm.exception))   # one line
        return str(cm.exception)

    def test_created_0700_and_idempotent(self):
        root = self.tmp / "a/b/projects"
        self.pre(root)
        self.pre(root)
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)

    def test_default_root_from_own_environment(self):
        self.assertEqual(projects.default_root({"NARRATE_MCP_PROJECTS": "/x/y"}, self.home), Path("/x/y"))
        self.assertEqual(projects.default_root({}, self.home), self.home / "narrate-projects")
        self.assertEqual(projects.default_root({"NARRATE_MCP_PROJECTS": "  "}, self.home), self.home / "narrate-projects")
        with self.assertRaises(ValueError):
            projects.default_root({"NARRATE_MCP_PROJECTS": "rel/path"}, self.home)

    def test_refusals(self):
        self.assertIn("not an absolute", self.refused(Path("rel")))
        self.assertIn("home directory", self.refused(self.home))
        self.assertIn("home directory", self.refused(self.tmp))                      # an ancestor of $HOME
        self.assertIn("checkout", self.refused(support.REPO))
        self.assertIn("checkout", self.refused(support.REPO / "sub/dir"))
        self.assertIn("job cache", self.refused(self.home / ".cache/narrate-mlx"))
        self.assertIn("job cache", self.refused(self.home / ".cache/narrate-mlx/jobs/x"))
        self.assertIn("job cache", self.refused(self.home / ".cache"))               # an ancestor of the cache
        self.assertTrue((self.home / "p").parent == self.home)                        # a child of $HOME is fine
        self.pre(self.home / "p")

    def test_symlinked_root_is_refused(self):
        real = self.tmp / "real"
        real.mkdir(mode=0o700)
        link = self.tmp / "link"
        link.symlink_to(real)
        self.assertIn("symlink", self.refused(link))
        (self.tmp / "file").write_text("x")
        self.assertIn("not a directory", self.refused(self.tmp / "file"))

    def test_group_or_other_writable_root_is_refused(self):
        for mode in (0o770, 0o707, 0o777, 0o720):
            d = self.tmp / f"m{mode:o}"
            d.mkdir()
            os.chmod(d, mode)
            self.assertIn("writable by group or others", self.refused(d), mode)
        ok = self.tmp / "readable"
        ok.mkdir()
        os.chmod(ok, 0o755)
        self.pre(ok)   # group/other may read and enter, just not write

    def test_foreign_owner_is_refused(self):
        d = self.tmp / "own"
        d.mkdir(mode=0o700)
        with mock.patch("projects.os.getuid", return_value=os.getuid() + 1):
            self.assertIn("not owned by you", self.refused(d))


class Opening(Base):
    def test_open_ok_missing_symlinked_and_not_a_dir(self):
        self.make("demo")
        with self.store.open_project("demo") as fd:
            self.assertGreater(fd, 2)
        self.assertEqual(self.code(self.store.scan, "nope"), "not_found")
        real = self.make("real")
        (self.root / "linked").symlink_to(real)
        self.assertEqual(self.code(self.store.scan, "linked"), "workdir_invalid")
        (self.root / "afile").write_text("x")
        self.assertEqual(self.code(self.store.scan, "afile"), "workdir_invalid")

    def test_bad_names_never_reach_the_file_system(self):
        for bad in ("../x", "a/b", "", "-x", "A", "a\x00"):
            self.assertEqual(self.code(self.store.path, bad), "invalid_params")
            self.assertEqual(self.code(self.store.scan, bad), "invalid_params")

    def test_project_dir_permissions_and_owner(self):
        d = self.make("demo")
        os.chmod(d, 0o775)
        self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")
        os.chmod(d, 0o755)
        self.store.scan("demo")
        with mock.patch("projects.os.getuid", return_value=os.getuid() + 1):
            self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")

    def test_root_replaced_after_start_is_refused(self):
        self.make("demo")
        os.chmod(self.root, 0o777)
        self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")
        os.chmod(self.root, 0o700)
        self.store.scan("demo")

    def test_root_swapped_for_a_symlink(self):
        self.make("demo")
        moved = self.tmp / "moved"
        self.root.rename(moved)
        self.root.symlink_to(moved)
        self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")

    def test_create_and_exists(self):
        self.store.create("fresh")
        self.assertEqual((self.root / "fresh").stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.code(self.store.create, "fresh"), "project_exists")
        self.assertEqual(self.code(self.store.create, "../x"), "invalid_params")
        self.store.discard_new("fresh")
        self.assertFalse((self.root / "fresh").exists())

    def test_list_projects(self):
        self.make("b")
        self.make("a")
        (self.root / ".locks").mkdir()
        (self.root / "Upper").mkdir()
        (self.root / "file").write_text("x")
        (self.root / "link").symlink_to(self.root / "a")
        self.assertEqual(self.store.list_projects(), (["a", "b"], False))
        with mock.patch.object(projects, "MAX_PROJECTS", 1):
            self.assertEqual(self.store.list_projects(), (["a"], True))


class Scan(Base):
    def test_clean_project_passes(self):
        self.make("demo", **{"scripts__a.json": "{}", "ledger.json": "{}", "public__mermaid__abc__base.svg": "<svg/>"})
        self.assertGreaterEqual(self.store.scan("demo"), 4)

    def test_symlinks_anywhere_are_refused(self):
        d = self.make("demo", **{"scripts__a.json": "{}", "public__x.txt": "x", "transcripts__t.md": "t", "styles__s.json": "{}"})
        outside = self.tmp / "outside.txt"
        outside.write_text("secret")
        spots = ["ledger.json", "source.txt", "report.md", "pronounce.json", "scripts/b.json", "styles/evil.json", "public/y.txt",
                 "transcripts/u.md", "public/mermaid", "out", "scripts/.hidden.tmp"]
        for spot in spots:
            link = d / spot
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(outside)
            self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid", spot)
            link.unlink()
        self.store.scan("demo")

    def test_symlinked_directories_are_refused(self):
        d = self.make("demo")
        for spot in ("scripts2", "public", "styles"):
            (d / spot).symlink_to(self.tmp)
            self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid", spot)
            (d / spot).unlink()

    def test_special_files_are_refused(self):
        d = self.make("demo")
        os.mkfifo(d / "ledger.json")
        self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")

    def test_entry_cap(self):
        self.make("demo", **{f"scripts__s{i}.json": "{}" for i in range(12)})
        with mock.patch.object(projects, "MAX_SCAN_ENTRIES", 10):
            self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")

    def test_generated_output_is_not_walked_but_its_directory_is_checked(self):
        d = self.make("demo", **{"out__a.mp4": "x", "public__audio__demo__s01.wav": "x", "public__mermaid__abc__base.svg": "<svg/>"})
        (d / "out/stray").symlink_to(self.tmp)               # inside out/: not looked at
        (d / "public/audio/demo/stray").symlink_to(self.tmp) # inside public/audio/<vid>/: not looked at
        (d / "public/mermaid/stray").symlink_to(self.tmp)    # inside public/mermaid/: not looked at
        self.store.scan("demo")
        # >MAX_SCAN_ENTRIES inside public/audio/<vid>/ or public/mermaid/ does not trigger the entry cap
        with mock.patch.object(projects, "MAX_SCAN_ENTRIES", 10):
            for i in range(15):
                (d / f"public/audio/demo/s{i:02d}.wav").write_bytes(b"x")
                (d / f"public/mermaid/h{i:02d}.svg").write_text("<svg/>")
            self.store.scan("demo")
        # public/audio/<vid> itself is checked (1 level deep) so a symlinked per-video dir is refused
        (d / "public/audio/linked").symlink_to(self.tmp)
        self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")
        (d / "public/audio/linked").unlink()
        # public/mermaid itself is checked
        shutil_dir = d / "public/mermaid"
        for p in sorted(shutil_dir.rglob("*"), reverse=True):
            p.unlink() if (p.is_file() or p.is_symlink()) else p.rmdir()
        shutil_dir.rmdir()
        shutil_dir.symlink_to(self.tmp)
        self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")
        shutil_dir.unlink()
        os.rename(d / "out", self.tmp / "out-moved")
        (d / "out").symlink_to(self.tmp / "out-moved")      # the directory itself: refused
        self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")

    def test_hardlinks_are_refused(self):
        d = self.make("demo", **{"scripts__a.json": "{}"})
        outside = self.tmp / "outside.txt"
        outside.write_text("secret")
        os.link(outside, d / "source.txt")
        self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")
        self.assertEqual(self.code(self.store.read, "demo", ("source.txt",), 1000), "workdir_invalid")
        (d / "source.txt").unlink()
        os.link(d / "scripts/a.json", d / "scripts/hl.json")
        self.assertEqual(self.code(self.store.scan, "demo"), "workdir_invalid")
        self.assertEqual(self.code(self.store.list_scripts, "demo"), "workdir_invalid")
        self.assertEqual(self.code(self.store.read, "demo", ("scripts", "hl.json"), 1000), "workdir_invalid")


class Reading(Base):
    def test_read_missing_ok_and_capped(self):
        self.make("demo", **{"scripts__a.json": "x" * 100})
        self.assertEqual(self.store.read("demo", ("scripts", "a.json"), 1000), b"x" * 100)
        self.assertIsNone(self.store.read("demo", ("scripts", "b.json"), 1000))
        self.assertIsNone(self.store.read("demo", ("nodir", "b.json"), 1000))
        self.assertEqual(self.code(self.store.read, "demo", ("scripts", "a.json"), 99), "too_large")

    def test_read_refuses_links_fifos_and_linked_dirs(self):
        d = self.make("demo")
        (self.tmp / "t.txt").write_text("secret")
        (d / "ledger.json").symlink_to(self.tmp / "t.txt")
        self.assertEqual(self.code(self.store.read, "demo", ("ledger.json",), 1000), "workdir_invalid")
        os.mkfifo(d / "source.txt")
        self.assertEqual(self.code(self.store.read, "demo", ("source.txt",), 1000), "workdir_invalid")  # no hang on a FIFO
        (d / "linkdir").symlink_to(self.tmp)
        self.assertEqual(self.code(self.store.read, "demo", ("linkdir", "t.txt"), 1000), "workdir_invalid")

    def test_list_scripts(self):
        self.make("demo", **{"scripts__a.json": "{}", "scripts__B.json": "{}", "scripts__c.txt": "x", "scripts__b-2.json": "{ }"})
        self.assertEqual(self.store.list_scripts("demo"), [("a", 2), ("b-2", 3)])  # B.json is not a valid id; c.txt is not a script
        self.assertEqual(ProjectStore(self.root).list_scripts("demo"), [("a", 2), ("b-2", 3)])
        self.make("empty")
        os.rmdir(self.root / "empty/scripts")
        self.assertEqual(self.store.list_scripts("empty"), [])
        with mock.patch.object(projects, "MAX_SCRIPTS", 1):
            self.assertEqual(self.code(self.store.list_scripts, "demo"), "too_large")


class Writing(Base):
    def write(self, name, sid, text, expected):
        async def go():
            async with self.store.lock(name):
                return self.store.write_script_cas(name, sid, text.encode(), expected)
        return asyncio.run(go())

    def test_create_replace_and_conflicts(self):
        self.make("demo")
        sha1 = self.write("demo", "a", "one", None)
        self.assertEqual(sha1, sha256_hex(b"one"))
        self.assertEqual((self.root / "demo/scripts/a.json").read_text(), "one")
        self.assertEqual(self.code(self.write, "demo", "a", "dup", None), "conflict")               # exists: null is not allowed
        self.assertEqual(self.code(self.write, "demo", "a", "x", "0" * 64), "conflict")             # stale hash
        self.assertEqual(self.code(self.write, "demo", "zz", "x", sha1), "conflict")                 # nothing to replace
        sha2 = self.write("demo", "a", "two", sha1)
        self.assertEqual((self.root / "demo/scripts/a.json").read_text(), "two")
        self.assertEqual(self.code(self.write, "demo", "a", "three", sha1), "conflict")             # sha1 is stale now
        self.assertEqual(self.write("demo", "a", "three", sha2), sha256_hex(b"three"))
        self.assertEqual(sorted(p.name for p in (self.root / "demo/scripts").iterdir()), ["a.json"])   # no temp file left

    def test_bad_arguments(self):
        self.make("demo")
        self.assertEqual(self.code(self.write, "demo", "../a", "x", None), "invalid_params")
        self.assertEqual(self.code(self.write, "demo", "A", "x", None), "invalid_params")
        self.assertEqual(self.code(self.write, "demo", "a", "x", "ABC"), "invalid_params")
        self.assertEqual(self.code(self.write, "nope", "a", "x", None), "not_found")

    def test_scripts_dir_is_created_when_missing(self):
        (self.root / "bare").mkdir()
        self.write("bare", "a", "x", None)
        self.assertTrue((self.root / "bare/scripts/a.json").is_file())

    def test_a_symlinked_target_or_scripts_dir_is_never_written_through(self):
        d = self.make("demo")
        victim = self.tmp / "victim.txt"
        victim.write_text("keep")
        (d / "scripts/a.json").symlink_to(victim)
        self.assertEqual(self.code(self.write, "demo", "a", "evil", None), "workdir_invalid")
        self.assertEqual(victim.read_text(), "keep")
        (d / "scripts/a.json").unlink()
        os.rmdir(d / "scripts")
        (d / "scripts").symlink_to(self.tmp)
        self.assertEqual(self.code(self.write, "demo", "a", "evil", None), "workdir_invalid")
        self.assertFalse((self.tmp / "a.json").exists())

    def test_failed_write_leaves_no_temp_file(self):
        d = self.make("demo")
        with mock.patch("projects.os.fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.write("demo", "a", "x", None)
        self.assertEqual(list((d / "scripts").iterdir()), [])

    def test_lock_excludes_and_times_out_then_releases(self):
        self.make("demo")

        async def go():
            async with self.store.lock("demo"):
                with self.assertRaises(ProjectError) as cm:
                    async with self.store.lock("demo", timeout=0.2):
                        pass
                self.assertEqual(cm.exception.code, "conflict")
            async with self.store.lock("demo", timeout=0.2):   # free again
                pass
        asyncio.run(go())
        self.assertEqual((self.root / ".locks").stat().st_mode & 0o777, 0o700)
        self.assertTrue((self.root / ".locks/demo.lock").is_file())

    def test_two_processes_incrementing_lose_nothing_and_leave_no_temp_files(self):
        self.make("demo")
        self.write("demo", "counter", json.dumps({"n": 0}), None)
        child = textwrap.dedent(f"""
            import asyncio, json, sys
            sys.path.insert(0, {str(support.PKG)!r})
            from pathlib import Path
            from projects import ProjectStore, ProjectError, sha256_hex
            store = ProjectStore(Path({str(self.root)!r}))
            async def bump():
                async with store.lock("demo", timeout=60):
                    cur = store.read("demo", ("scripts", "counter.json"), 10000)
                    n = json.loads(cur)["n"]
                    store.write_script_cas("demo", "counter", json.dumps({{"n": n + 1}}).encode(), sha256_hex(cur))
            async def main():
                for _ in range(25):
                    await bump()
            asyncio.run(main())
        """)
        procs = [subprocess.Popen([sys.executable, "-c", child], stderr=subprocess.PIPE) for _ in range(3)]
        for p in procs:
            _, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err.decode())
        self.assertEqual(json.loads((self.root / "demo/scripts/counter.json").read_text()), {"n": 75})
        self.assertEqual(sorted(p.name for p in (self.root / "demo/scripts").iterdir()), ["counter.json"])

    def test_cas_alone_catches_a_writer_that_skips_the_lock(self):
        self.make("demo")
        sha = self.write("demo", "a", "v1", None)
        (self.root / "demo/scripts/a.json").write_text("changed outside")   # e.g. an editor in a terminal
        self.assertEqual(self.code(self.write, "demo", "a", "v2", sha), "conflict")

    def test_ledger_cas_exists_and_list_area_files(self):
        self.make("demo", **{"scripts__a.json": "{}", "transcripts__a.md": "# t\n", "transcripts__Bad.md": "# x\n"})
        self.assertFalse(self.store.exists("demo", ("ledger.json",)))
        async def write_l(data, expected):
            async with self.store.lock("demo"):
                return self.store.write_ledger_cas("demo", data.encode(), expected)
        sha1 = asyncio.run(write_l('{"facts":[]}', None))
        self.assertTrue(self.store.exists("demo", ("ledger.json",)))
        self.assertEqual(self.code(lambda: asyncio.run(write_l("{}", None))), "conflict")
        sha2 = asyncio.run(write_l('{"facts":[1]}', sha1))
        self.assertNotEqual(sha1, sha2)
        self.assertEqual(self.store.list_area_files("demo", ("transcripts",), ".md", lambda s: s.islower()), ["a"])
        # Hardlink in transcripts refuses list_area_files and exists
        outside = self.tmp / "out.txt"
        outside.write_text("x")
        os.link(outside, self.root / "demo/transcripts/hl.md")
        self.assertEqual(self.code(self.store.list_area_files, "demo", ("transcripts",), ".md", lambda s: True), "workdir_invalid")
        os.link(outside, self.root / "demo/source.txt")
        self.assertEqual(self.code(self.store.exists, "demo", ("source.txt",)), "workdir_invalid")


class Startup(unittest.TestCase):
    """The server process refuses to start on an unusable projects root, with one line on stderr and nothing on stdout."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nm")
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(os.path.realpath(self._tmp.name))

    def launch(self, **extra):
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], **extra}
        return subprocess.run([sys.executable, str(support.HERE / "fake_server_main.py"), "ok"], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=60)

    def test_default_root_is_created_private(self):
        r = self.launch()
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual((self.home / "narrate-projects").stat().st_mode & 0o777, 0o700)

    def test_env_root_is_used(self):
        r = self.launch(NARRATE_MCP_PROJECTS=str(self.home / "elsewhere"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.home / "elsewhere").is_dir())
        self.assertFalse((self.home / "narrate-projects").exists())

    def test_refusals_are_one_line(self):
        real = self.home / "real"
        real.mkdir(mode=0o700)
        (self.home / "link").symlink_to(real)
        wide = self.home / "wide"
        wide.mkdir()
        os.chmod(wide, 0o777)
        for root in (str(self.home / "link"), str(wide), "relative/root", str(self.home), str(self.home.parent)):
            r = self.launch(NARRATE_MCP_PROJECTS=root)
            self.assertEqual(r.returncode, 1, root)
            self.assertEqual(r.stdout, "")
            self.assertTrue(r.stderr.startswith("narrate-mcp: cannot start: "), r.stderr)
            self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)


if __name__ == "__main__":
    unittest.main()
