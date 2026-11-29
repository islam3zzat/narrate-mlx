"""Unit tests for `scripts/clean_orphans.py` (orphan matching, lock gating, profile validation, and termination)."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import clean_orphans  # noqa: E402


class CleanOrphansTests(unittest.TestCase):
    def test_parse_ps_filters_uid_and_command_and_extracts_profile(self) -> None:
        my_uid = 501
        ps_text = "\n".join(
            [
                "45833     1   501  27504 03-22:01:00 /Users/u/.cache/puppeteer/chrome-headless-shell/mac/chrome-headless-shell about:blank --user-data-dir=/tmp/puppeteer_dev_chrome_profile-CZRdb2",
                "45844 45833   501  12800 03-22:01:00 /Users/u/space dir/chrome-headless-shell --type=gpu-process --user-data-dir /tmp/puppeteer_dev_chrome_profile-Spaces1",
                "45899     1   502  20000 00:10:00 /Users/u/.cache/puppeteer/chrome-headless-shell --user-data-dir=/tmp/puppeteer_dev_chrome_profile-OtherUid",
                "25096 25068   501 120000 18:02:42 /Applications/Steam Helper --user-data-dir=/tmp/puppeteer_dev_chrome_profile-Steam",
                " 5345  5344   501   1952 00:00:01 grep chrome-headless-shell",
                " 5346  5344   501   1952 00:00:01 python3 scripts/clean_orphans.py --dry-run",
            ]
        )
        procs = clean_orphans.parse_ps(ps_text, my_uid=my_uid)
        self.assertEqual(sorted(procs), [45833, 45844])
        self.assertEqual(procs[45833].user_data_dir, "/tmp/puppeteer_dev_chrome_profile-CZRdb2")
        self.assertEqual(procs[45844].exe, "/Users/u/space dir/chrome-headless-shell")
        self.assertEqual(procs[45844].user_data_dir, "/tmp/puppeteer_dev_chrome_profile-Spaces1")

    def _proc(self, pid: int, ppid: int, command: str) -> "clean_orphans.Proc":
        exe = clean_orphans.split_exe(command)
        return clean_orphans.Proc(pid, ppid, 501, 1000, "01:00", exe[0] if exe else command.split()[0], command, None)

    def test_find_orphan_groups_scopes_to_repo_and_handles_cycles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "repo"
            repo_sub = repo / "skills/explainer-video"
            other_dir = base / "other-project"
            home = base / "home"
            repo_sub.mkdir(parents=True)
            other_dir.mkdir(parents=True)
            shared_dir = home / ".cache/puppeteer/chrome-headless-shell/mac-1"
            shared_dir.mkdir(parents=True)
            shared = str(shared_dir / "chrome-headless-shell")
            private_dir = repo_sub / "node_modules/.remotion/chrome-headless-shell/mac-1"
            private_dir.mkdir(parents=True)
            private = str(private_dir / "chrome-headless-shell")
            for f in (shared, private):
                Path(f).write_text("x")

            P = self._proc
            procs = {
                # Shared-cache orphan with cwd in the repo + nested helpers (same exe)
                100: P(100, 1, f"{shared} about:blank"),
                101: P(101, 100, f"{shared} --type=gpu-process"),
                102: P(102, 101, f"{shared} --type=renderer"),
                # Active non-orphan (ppid != 1) -> ignored
                200: P(200, 55, f"{shared} about:blank"),
                # Shared-cache orphan whose cwd is another project -> ignored
                300: P(300, 1, f"{shared} about:blank"),
                301: P(301, 300, f"{shared} --type=gpu-process"),
                # Repo-private exe needs no cwd
                400: P(400, 1, f"{private} about:blank"),
                # Cyclic synthetic ppid entries -> must not loop
                500: P(500, 501, f"{shared} x"),
                501: P(501, 500, f"{shared} x"),
            }
            cwds = {100: str(repo_sub), 200: str(repo_sub), 300: str(other_dir)}
            groups = clean_orphans.find_orphan_groups(procs, repo_root=repo, cwd_lookup=lambda pids: {k: v for k, v in cwds.items() if k in set(pids)}, home=home, environ={})
            self.assertEqual([[p.pid for p in g] for g in groups], [[100, 101, 102], [400]])

    def test_regression_rows_never_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo, home = base / "repo", base / "home"
            sub = repo / "skills/explainer-video"
            sub.mkdir(parents=True)
            shared_dir = home / ".cache/puppeteer/chrome-headless-shell/m"
            shared_dir.mkdir(parents=True)
            shared = shared_dir / "chrome-headless-shell"
            shared.write_text("x")
            other_tool = base / "othertool/chrome-headless-shell/m"
            other_tool.mkdir(parents=True)
            (other_tool / "chrome-headless-shell").write_text("x")
            rows = "\n".join(
                [
                    "501 1 501 100 01:00 tail -f /var/log/x/chrome-headless-shell -n",
                    "502 1 501 100 01:00 chrome-headless-shell --headless",
                    f"503 1 501 100 01:00 {other_tool}/chrome-headless-shell --headless",
                    f"504 1 501 100 01:00 /bin/sh {shared} --headless",
                    f"505 1 501 100 01:00 {home}/.cache/puppeteer/chrome-headless-shell/../../x/chrome-headless-shell --headless",
                ]
            )
            procs = clean_orphans.parse_ps(rows, my_uid=501)
            self.assertEqual(sorted(procs), [503, 504, 505])  # 501 and 502 are not even candidates
            everything_cwd = lambda pids: {pid: str(sub) for pid in pids}  # noqa: E731
            groups = clean_orphans.find_orphan_groups(procs, repo_root=repo, cwd_lookup=everything_cwd, home=home, environ={})
            self.assertEqual(groups, [])

    def test_true_positives_spaces_symlinks_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo, home = base / "repo", base / "home"
            sub = repo / "skills/explainer-video"
            sub.mkdir(parents=True)
            spaced = home / ".cache/puppeteer/chrome-headless-shell/my dir"
            spaced.mkdir(parents=True)
            (spaced / "chrome-headless-shell").write_text("x")
            real = home / ".cache/puppeteer/chrome-headless-shell/real"
            real.mkdir(parents=True)
            (real / "chrome-headless-shell").write_text("x")
            link_in = real.parent / "link-in"
            link_in.mkdir()
            (link_in / "chrome-headless-shell").symlink_to(real / "chrome-headless-shell")
            outside = base / "elsewhere"
            outside.mkdir()
            (outside / "chrome-headless-shell").write_text("x")
            link_out = real.parent / "link-out"
            link_out.mkdir()
            (link_out / "chrome-headless-shell").symlink_to(outside / "chrome-headless-shell")
            override = outside / "chrome-headless-shell"
            cwd_ok = lambda pids: {pid: str(sub) for pid in pids}  # noqa: E731

            def match(command: str, environ: dict[str, str] | None = None, cwd=cwd_ok) -> bool:
                procs = clean_orphans.parse_ps(f"700 1 501 100 01:00 {command}", my_uid=501)
                return bool(clean_orphans.find_orphan_groups(procs, repo_root=repo, cwd_lookup=cwd, home=home, environ=environ or {}))

            self.assertTrue(match(f"{spaced}/chrome-headless-shell --headless --user-data-dir=/tmp/x"))
            self.assertTrue(match(f"{link_in}/chrome-headless-shell --headless"))
            self.assertFalse(match(f"{link_out}/chrome-headless-shell --headless"), "symlink leaving the root")
            self.assertFalse(match(f"{real}/chrome-headless-shell --headless", cwd=lambda pids: {pid: str(base) for pid in pids}), "cwd outside repo")
            self.assertFalse(match(f"{real}/chrome-headless-shell --headless", cwd=lambda pids: {}), "unknown cwd")
            self.assertFalse(match(f"{override} --headless"))
            self.assertTrue(match(f"{override} --headless", environ={"EXPLAINER_BROWSER": str(override)}))
            self.assertFalse(match(f"{override} --headless", environ={"EXPLAINER_BROWSER": "relative/chrome-headless-shell"}))

    def test_terminate_pids_skips_reused_pid(self) -> None:
        calls: list[tuple[int, int]] = []
        skipped: list[int] = []

        def kill(pid: int, sig: int) -> None:
            calls.append((pid, sig))
            if sig == 0:
                raise ProcessLookupError

        term, fail = clean_orphans.terminate_pids([1, 2], kill_fn=kill, sleep_fn=lambda _: None, still_same=lambda pid: pid != 2, skipped=skipped)
        self.assertEqual(skipped, [2])
        self.assertEqual(fail, [])
        self.assertNotIn(2, [c[0] for c in calls])
        self.assertIn((1, signal.SIGTERM), calls)

        # identity changes between SIGTERM and SIGKILL: no SIGKILL for the reused pid
        calls.clear()
        state = {"n": 0}

        def kill2(pid: int, sig: int) -> None:
            calls.append((pid, sig))

        def same(pid: int) -> bool:
            state["n"] += 1
            return state["n"] == 1

        clock = [0.0]

        def sleep(dt: float) -> None:
            clock[0] += dt

        clean_orphans.terminate_pids([5], term_timeout=0.1, kill_timeout=0.1, kill_fn=kill2, sleep_fn=sleep, monotonic_fn=lambda: clock[0], still_same=same)
        self.assertIn((5, signal.SIGTERM), calls)
        self.assertNotIn((5, signal.SIGKILL), calls)

    def test_main_never_sigkills_a_pid_whose_start_time_changed_after_sigterm(self) -> None:
        """Through main(): a fake `ps` whose later snapshot shows another start time for the same pid. The wiring of
        read_identity -> still_same -> terminate_pids must withhold the SIGKILL (and the SIGTERM when it changed earlier)."""
        real_terminate = clean_orphans.terminate_pids
        for changes_at, expected in ((3, [signal.SIGTERM]), (2, [])):   # read_identity call 1 = listing, 2 = before SIGTERM, 3 = before SIGKILL
            with self.subTest(identity_changes_at_call=changes_at), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                exe = tmp_path / "skills/explainer-video/node_modules/.remotion/chrome-headless-shell/m/chrome-headless-shell"
                exe.parent.mkdir(parents=True)
                exe.write_text("x")
                ps_res = subprocess.CompletedProcess([], 0, stdout=f"800 1 {os.getuid()} 1000 01:00 {exe} about:blank\n", stderr="")
                identity_calls = []

                def read_identity(pid: int) -> str:
                    identity_calls.append(pid)
                    start = "Mon Nov 29 10:00:00 2026" if len(identity_calls) < changes_at else "Mon Nov 29 10:09:09 2026"
                    return f"{start} {exe} about:blank"

                signals: list[tuple[int, int]] = []
                clock = [0.0]

                def fake_kill(pid: int, sig: int) -> None:    # SIGTERM is ignored (the process stays), so the run escalates
                    if sig != 0:
                        signals.append((pid, sig))

                def sleep(dt: float) -> None:
                    clock[0] += dt

                def terminate(pids, **kw):
                    return real_terminate(pids, kill_fn=fake_kill, sleep_fn=sleep, monotonic_fn=lambda: clock[0],
                                          term_timeout=0.1, kill_timeout=0.1, **kw)

                out, err = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, {"NARRATE_LOCK_DIR": str(tmp_path / "nolock")}, clear=False),
                    mock.patch("clean_orphans.subprocess.run", return_value=ps_res),
                    mock.patch("clean_orphans.read_identity", side_effect=read_identity),
                    mock.patch("clean_orphans.terminate_pids", side_effect=terminate),
                    contextlib.redirect_stdout(out),
                    contextlib.redirect_stderr(err),
                ):
                    rc = clean_orphans.main(["--repo-root", str(tmp_path), "--confirm"])
                self.assertEqual(rc, 0, err.getvalue())
                self.assertEqual([sig for _, sig in signals], expected)
                self.assertNotIn(signal.SIGKILL, [sig for _, sig in signals])
                self.assertIn("PID(s) 800 changed identity since listing", err.getvalue())

    def test_main_is_list_only_without_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            exe = tmp_path / "skills/explainer-video/node_modules/.remotion/chrome-headless-shell/m/chrome-headless-shell"
            exe.parent.mkdir(parents=True)
            exe.write_text("x")
            ps = f"800 1 {os.getuid()} 1000 01:00 {exe} about:blank\n"
            ps_res = subprocess.CompletedProcess([], 0, stdout=ps, stderr="")

            def run(argv: list[str], env: dict[str, str]):
                out = io.StringIO()
                with (
                    mock.patch.dict(os.environ, {"NARRATE_LOCK_DIR": str(tmp_path / "nolock"), **env}, clear=False),
                    mock.patch("clean_orphans.subprocess.run", return_value=ps_res),
                    mock.patch("clean_orphans.read_identity", return_value=f"t {exe} about:blank"),
                    mock.patch("clean_orphans.terminate_pids", return_value=([800], [])) as term,
                    contextlib.redirect_stdout(out),
                ):
                    rc = clean_orphans.main(["--repo-root", str(tmp_path), *argv])
                return rc, out.getvalue(), term

            for argv, env in (([], {}), ([], {"CONFIRM": "0"}), (["--dry-run"], {"CONFIRM": "1"}), ([], {"CONFIRM": "1", "DRY_RUN": "1"})):
                os.environ.pop("CONFIRM", None)
                os.environ.pop("DRY_RUN", None)
                rc, out, term = run(argv, env)
                self.assertEqual(rc, 0)
                term.assert_not_called()
                self.assertIn("root pid=800", out)
            rc, out, term = run([], {"CONFIRM": "1"})
            term.assert_called_once()
            self.assertIn("Cleaned 1 process", out)

    def test_validate_and_remove_profile_dir_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp).resolve()
            outside = tmp_root / "outside"
            outside.mkdir()

            good = tmp_root / "puppeteer_dev_chrome_profile-Abc_123"
            (good / "Default").mkdir(parents=True)
            (good / "Default/data").write_text("x", encoding="utf-8")

            # Symlink inside tmp_root pointing to `outside`
            sym = tmp_root / "puppeteer_dev_chrome_profile-Symlink1"
            sym.symlink_to(outside)

            # Nested dir inside tmp_root
            nested = tmp_root / "sub/puppeteer_dev_chrome_profile-Nested1"
            nested.mkdir(parents=True)

            # Non-matching name directly in tmp_root
            other = tmp_root / "not_a_puppeteer_profile"
            other.mkdir()

            # Rejections
            for bad_path in (
                str(sym),
                str(nested),
                str(other),
                str(outside),
                str(tmp_root / "sub/../puppeteer_dev_chrome_profile-Abc_123"),
                "relative/puppeteer_dev_chrome_profile-Rel1",
            ):
                removed, reason = clean_orphans.remove_profile_dir(bad_path, tmp_root=tmp_root)
                self.assertFalse(removed, bad_path)
                self.assertIsNotNone(reason, bad_path)
            self.assertTrue(sym.is_symlink())
            self.assertTrue(outside.is_dir())
            self.assertTrue(nested.is_dir())
            self.assertTrue(other.is_dir())

            # Different UID is rejected
            fake_stat = os.stat_result((stat.S_IFDIR | 0o700, 0, 0, 1, os.getuid() + 1, 0, 0, 0, 0, 0))
            with mock.patch("clean_orphans.os.lstat", return_value=fake_stat):
                safe, reason = clean_orphans.validate_profile_dir(str(good), tmp_root=tmp_root)
                self.assertIsNone(safe)
                self.assertIn("refused unsafe profile path", reason or "")

            # Valid removal succeeds
            removed, detail = clean_orphans.remove_profile_dir(str(good), tmp_root=tmp_root)
            self.assertTrue(removed)
            self.assertEqual(detail, str(good))
            self.assertFalse(good.exists())

            # Already missing valid-looking profile dir is a clean no-op
            removed2, reason2 = clean_orphans.remove_profile_dir(str(good), tmp_root=tmp_root)
            self.assertFalse(removed2)
            self.assertIsNone(reason2)

    def test_heavy_lock_holder_and_main_lock_gating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp)
            lock_file = lock_dir / "heavy.lock"

            with mock.patch.dict(os.environ, {"NARRATE_LOCK_DIR": str(lock_dir)}):
                # Missing lock file returns (False, None) and does not create it.
                self.assertEqual(clean_orphans.heavy_lock_holder(), (False, None))
                self.assertFalse(lock_file.exists())

                fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os.pwrite(fd, json.dumps({"pid": 99999, "label": "render:demo"}).encode(), 0)

                    held, holder = clean_orphans.heavy_lock_holder()
                    self.assertTrue(held)
                    self.assertEqual(holder, {"pid": 99999, "label": "render:demo"})

                    # Normal run refuses without calling ps or killing anything.
                    err = io.StringIO()
                    with mock.patch("clean_orphans.subprocess.run") as run_mock, contextlib.redirect_stderr(err):
                        rc = clean_orphans.main(["--confirm"])
                    self.assertEqual(rc, 1)
                    run_mock.assert_not_called()
                    self.assertIn("heavy lock is held by pid 99999 (render:demo)", err.getvalue())

                    # --dry-run warns and proceeds without killing.
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        mock.patch("clean_orphans.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")),
                        contextlib.redirect_stdout(out),
                        contextlib.redirect_stderr(err),
                    ):
                        rc = clean_orphans.main(["--dry-run"])
                    self.assertEqual(rc, 0)
                    self.assertIn("warning: heavy lock is held", err.getvalue())

                    # --force proceeds.
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        mock.patch("clean_orphans.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")),
                        contextlib.redirect_stdout(out),
                        contextlib.redirect_stderr(err),
                    ):
                        rc = clean_orphans.main(["--force", "--confirm"])
                    self.assertEqual(rc, 0)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)

    def test_terminate_pids_sigterm_sigkill_and_real_subprocess(self) -> None:
        # 1. Clean exit after SIGTERM (never sends SIGKILL)
        calls: list[tuple[int, int]] = []
        alive = {10}

        def fake_kill_clean(pid: int, sig: int) -> None:
            calls.append((pid, sig))
            if sig == signal.SIGTERM:
                alive.discard(pid)
            elif sig == 0 and pid not in alive:
                raise ProcessLookupError

        term, fail = clean_orphans.terminate_pids([10], kill_fn=fake_kill_clean, sleep_fn=lambda _: None)
        self.assertEqual((term, fail), ([10], []))
        self.assertNotIn((10, signal.SIGKILL), calls)

        # 2. Ignores SIGTERM -> escalates to SIGKILL
        calls2: list[tuple[int, int]] = []
        alive2 = {20}
        clock = [0.0]

        def fake_mono() -> float:
            return clock[0]

        def fake_sleep(dt: float) -> None:
            clock[0] += dt

        def fake_kill_escalate(pid: int, sig: int) -> None:
            calls2.append((pid, sig))
            if sig == signal.SIGKILL:
                alive2.discard(pid)
            elif sig == 0 and pid not in alive2:
                raise ProcessLookupError

        term2, fail2 = clean_orphans.terminate_pids(
            [20], term_timeout=0.1, kill_timeout=0.1, kill_fn=fake_kill_escalate, sleep_fn=fake_sleep, monotonic_fn=fake_mono
        )
        self.assertEqual((term2, fail2), ([20], []))
        self.assertIn((20, signal.SIGTERM), calls2)
        self.assertIn((20, signal.SIGKILL), calls2)

        # 3. PermissionError / stubborn process reported in failed, and main skips profile deletion
        def fake_kill_denied(pid: int, sig: int) -> None:
            raise PermissionError("denied")

        term3, fail3 = clean_orphans.terminate_pids([30], kill_fn=fake_kill_denied, sleep_fn=lambda _: None)
        self.assertEqual((term3, fail3), ([], [30]))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prof = tmp_path / "puppeteer_dev_chrome_profile-KeepOnFail"
            prof.mkdir()
            fake_proc = clean_orphans.Proc(
                pid=30, ppid=1, uid=os.getuid(), rss_kb=1024, etime="01:00", exe="/x/chrome-headless-shell", command="/x/chrome-headless-shell", user_data_dir=str(prof)
            )
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, {"NARRATE_LOCK_DIR": str(tmp_path / "nolock")}),
                mock.patch("clean_orphans.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")),
                mock.patch("clean_orphans.parse_ps", return_value={30: fake_proc}),
                mock.patch("clean_orphans.find_orphan_groups", return_value=[[fake_proc]]),
                mock.patch("clean_orphans.terminate_pids", return_value=([], [30])),
                mock.patch("clean_orphans.remove_profile_dir") as rm_mock,
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                rc = clean_orphans.main(["--repo-root", str(ROOT), "--confirm"])
            self.assertEqual(rc, 1)
            rm_mock.assert_not_called()
            self.assertTrue(prof.is_dir())

        # 4. Real subprocess termination (reap via thread just as launchd/init reaps orphans)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        reaper = threading.Thread(target=p.wait, daemon=True)
        reaper.start()
        try:
            term4, fail4 = clean_orphans.terminate_pids([p.pid], term_timeout=2.0)
            self.assertEqual((term4, fail4), ([p.pid], []))
            reaper.join(timeout=2.0)
            self.assertIsNotNone(p.poll())
            self.assertNotEqual(p.returncode, 0)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
