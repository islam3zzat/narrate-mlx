#!/usr/bin/env python3
"""Terminate orphaned chrome-headless-shell processes belonging to this repo and remove their temp Puppeteer profiles.

Why this exists: Chrome starts detached, in its own process group, so the MCP server's `kill_group` cannot reach it when the
node render worker is SIGKILLed (and its own cleanup never runs); Chrome is then re-parented to PID 1 and lives on.

What counts as "ours" (this script SIGTERMs/SIGKILLs, so the rule is deliberately narrow and fails closed):
  1. The process is owned by the current user, has PPID 1, and its *executable* is the first token of its command line:
     an absolute path whose basename is exactly `chrome-headless-shell` (`tail -f /x/chrome-headless-shell` and a bare
     `chrome-headless-shell` found through PATH are never matched). The exe path must be normalised (no `..`), and both the path
     and its symlink-resolved target must sit inside an allowed root (a symlink cannot smuggle in or out a binary).
  2. Allowed roots are the places `env.py` (`_cached_headless_shell`) puts or finds the browser:
       a. repo-private: `<repo>/skills/explainer-video/node_modules/.remotion/chrome-headless-shell`. An exe here can only have
          been started by this checkout, so that is sufficient.
       b. shared: `~/.cache/puppeteer/chrome-headless-shell` and the file `$EXPLAINER_BROWSER` points at (when it is named
          `chrome-headless-shell`). Other tools (their own Remotion/Puppeteer runs) use the same binaries, so the exe alone proves
          nothing; additionally the process' current directory must be inside this repo. `explainer.py` always starts node (and so
          Chrome, which inherits the cwd) with cwd = `skills/explainer-video`. The Puppeteer profile name is NOT used as evidence:
          every Puppeteer user creates `puppeteer_dev_chrome_profile-*` directories.
     No cwd, no match for shared roots.
  3. Helper processes (gpu, renderer, ...) are taken along only when they descend from a matched root and run the same exe.

Safety on the way out: nothing is terminated unless `CONFIRM=1` (or `--confirm`); the default only lists. `DRY_RUN=1` always wins
over `CONFIRM=1`. Termination is SIGTERM, then SIGKILL, and each signal is preceded by a re-read of the process' start time and
command line: if they changed since listing (the pid was reused) the pid is skipped. A race of a few microseconds between that
re-read and `kill(2)` remains; POSIX offers no pidfd on macOS."""
from __future__ import annotations

import argparse
import dataclasses
import errno
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path

EXE_NAME = "chrome-headless-shell"
EXE_BOUNDARY_RE = re.compile(r"/chrome-headless-shell(?=\s|$)")
PS_LINE_RE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(.*)$")
PROFILE_NAME_RE = re.compile(r"^puppeteer_dev_chrome_profile-[A-Za-z0-9_-]+$")
TRUTHY = ("1", "true", "yes", "on")


@dataclasses.dataclass(frozen=True)
class Proc:
    """Parsed process row for a chrome-headless-shell process."""

    pid: int
    ppid: int
    uid: int
    rss_kb: int
    etime: str
    exe: str
    command: str
    user_data_dir: str | None


def extract_user_data_dir(command: str) -> str | None:
    """Return the --user-data-dir value from a command line, or None."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        m = re.search(r"--user-data-dir=(\S+)", command)
        if m:
            return m.group(1)
        tokens = command.split()

    for idx, tok in enumerate(tokens):
        if tok.startswith("--user-data-dir="):
            val = tok.split("=", 1)[1]
            return val or None
        if tok == "--user-data-dir" and idx + 1 < len(tokens):
            return tokens[idx + 1] or None
    return None


def split_exe(command: str) -> list[str]:
    """Candidate executable paths from the start of a `ps` command line, shortest first.

    `ps` prints argv unquoted, so a path with spaces is ambiguous; every `/chrome-headless-shell` that ends a word is a
    candidate end. The command must START with an absolute path: `tail -f /x/chrome-headless-shell` and a bare name give none."""
    if not command.startswith("/"):
        return []
    return [command[: m.end()] for m in EXE_BOUNDARY_RE.finditer(command)]


def parse_ps(text: str, *, my_uid: int) -> dict[int, Proc]:
    """Parse `/bin/ps -axo pid=,ppid=,uid=,rss=,etime=,command=` output for current-UID processes whose command starts with an
    absolute path ending in `/chrome-headless-shell`. Whether that path is ours is decided in `find_orphan_groups`."""
    procs: dict[int, Proc] = {}
    for line in text.splitlines():
        m = PS_LINE_RE.match(line)
        if not m:
            continue
        pid_s, ppid_s, uid_s, rss_s, etime, command = m.groups()
        uid = int(uid_s)
        if uid != my_uid:
            continue
        candidates = split_exe(command)
        if not candidates:
            continue
        pid = int(pid_s)
        procs[pid] = Proc(
            pid=pid,
            ppid=int(ppid_s),
            uid=uid,
            rss_kb=int(rss_s),
            etime=etime,
            exe=candidates[0],
            command=command,
            user_data_dir=extract_user_data_dir(command),
        )
    return procs


def read_cwds(pids: Iterable[int]) -> dict[int, str]:
    """Resolve current working directories for the given PIDs without raising if processes vanished."""
    pid_list = sorted(set(pids))
    if not pid_list:
        return {}

    if Path("/proc").is_dir():
        cwds: dict[int, str] = {}
        for pid in pid_list:
            try:
                cwds[pid] = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                continue
        return cwds

    lsof_bin = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else shutil.which("lsof")
    if not lsof_bin:
        return {}

    try:
        res = subprocess.run(
            [lsof_bin, "-a", "-d", "cwd", "-p", ",".join(str(p) for p in pid_list), "-Fn"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return {}

    cwds = {}
    cur_pid: int | None = None
    for line in res.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            cur_pid = int(line[1:])
        elif line.startswith("n") and cur_pid is not None:
            cwds[cur_pid] = line[1:]
    return cwds


def is_within(path: Path, root: Path) -> bool:
    """Return True when `path` resolves inside `root` (or equals it)."""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _belongs_to_root(proc: Proc, root_pid: int, procs: dict[int, Proc]) -> bool:
    """Return True when `proc` is `root_pid` or has `root_pid` as an ancestor within `procs`."""
    if proc.pid == root_pid:
        return True
    cur = proc.ppid
    seen: set[int] = {proc.pid}
    while cur > 1 and cur not in seen:
        if cur == root_pid:
            return True
        seen.add(cur)
        parent = procs.get(cur)
        if parent is None:
            return False
        cur = parent.ppid
    return False


def allowed_roots(repo_root: Path, home: Path | None = None, environ: dict[str, str] | None = None) -> tuple[list[Path], list[Path]]:
    """(repo-private roots, shared roots) the browser executable may live in; see the module docstring."""
    env = os.environ if environ is None else environ
    h = Path.home() if home is None else home
    private = [repo_root / "skills/explainer-video/node_modules/.remotion/chrome-headless-shell"]
    shared = [h / ".cache/puppeteer/chrome-headless-shell"]
    override = env.get("EXPLAINER_BROWSER", "").strip()
    if override and Path(override).name == EXE_NAME and Path(override).is_absolute():
        shared.append(Path(override))
    return private, shared


def _inside(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def classify_exe(exe: str, private: list[Path], shared: list[Path]) -> str | None:
    """'private', 'shared' or None for an executable path. The literal path and its symlink-resolved target must both be
    normalised, named exactly `chrome-headless-shell`, and inside the same root."""
    p = Path(exe)
    if not p.is_absolute() or p.name != EXE_NAME or os.path.normpath(exe) != exe:
        return None
    try:
        real = p.resolve()
    except (OSError, RuntimeError):
        return None
    if real.name != EXE_NAME:
        return None
    for label, roots in (("private", private), ("shared", shared)):
        for root in roots:
            try:
                rroot = root.resolve()
            except (OSError, RuntimeError):
                continue
            if _inside(p, root) and _inside(real, rroot):
                return label
    return None


def match_root_exe(proc: Proc, private: list[Path], shared: list[Path]) -> tuple[str, str] | None:
    """(class, executable) for the first candidate executable of `proc` that passes `classify_exe`, else None."""
    for cand in split_exe(proc.command):
        kind = classify_exe(cand, private, shared)
        if kind is not None:
            return kind, cand
    return None


def find_orphan_groups(
    procs: dict[int, Proc],
    *,
    repo_root: Path,
    cwd_lookup: Callable[[Iterable[int]], dict[int, str]] = read_cwds,
    home: Path | None = None,
    environ: dict[str, str] | None = None,
) -> list[list[Proc]]:
    """Group orphaned (ppid == 1) chrome-headless-shell roots that belong to `repo_root` with their same-exe descendants."""
    private, shared = allowed_roots(repo_root, home, environ)
    roots = sorted((p for p in procs.values() if p.ppid == 1), key=lambda p: p.pid)
    if not roots:
        return []

    matches = {r.pid: match_root_exe(r, private, shared) for r in roots}
    kinds = {pid: (m[0] if m else None) for pid, m in matches.items()}
    need_cwd = [r.pid for r in roots if kinds[r.pid] == "shared"]
    cwds = cwd_lookup(need_cwd) if need_cwd else {}
    matched_roots: list[Proc] = []
    for root in roots:
        kind = kinds[root.pid]
        if kind == "private":
            matched_roots.append(root)
        elif kind == "shared":
            cwd = cwds.get(root.pid)
            if cwd is not None and is_within(Path(cwd), repo_root):
                matched_roots.append(root)

    groups: list[list[Proc]] = []
    for root in matched_roots:
        root_exe = matches[root.pid][1]  # type: ignore[index]
        children = sorted(
            (
                p
                for p in procs.values()
                if p.pid != root.pid and root_exe in split_exe(p.command) and _belongs_to_root(p, root.pid, procs)
            ),
            key=lambda p: p.pid,
        )
        groups.append([root, *children])
    return groups


def heavy_lock_path() -> Path:
    """Return the path to narrate-mlx's heavy.lock without creating it."""
    base = os.environ.get("NARRATE_LOCK_DIR", "").strip()
    return (Path(base).expanduser() if base else Path.home() / ".cache/narrate-mlx") / "heavy.lock"


def heavy_lock_holder(lock_file: Path | None = None) -> tuple[bool, dict | None]:
    """Read-only check for whether heavy.lock is currently held by another process."""
    path = lock_file if lock_file is not None else heavy_lock_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False, None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return False, None
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                return False, None
            info: dict | None = None
            try:
                raw = os.pread(fd, 4096, 0)
                parsed = json.loads(raw.decode("utf-8")) if raw.strip(b"\0 \n") else None
                if isinstance(parsed, dict) and isinstance(parsed.get("pid"), int) and not isinstance(parsed.get("pid"), bool):
                    info = parsed
            except (OSError, ValueError):
                info = None
            return True, info
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False, None
    finally:
        os.close(fd)


def validate_profile_dir(
    raw_path: str,
    *,
    tmp_root: Path | None = None,
    my_uid: int | None = None,
) -> tuple[Path | None, str | None]:
    """Validate that `raw_path` is a real, user-owned Puppeteer temp profile directly inside tmp_root."""
    p = Path(raw_path)
    if not p.is_absolute() or ".." in p.parts or not PROFILE_NAME_RE.match(p.name):
        return None, f"refused unsafe profile path: {raw_path}"

    expected_tmp = (tmp_root if tmp_root is not None else Path(tempfile.gettempdir())).resolve()
    try:
        parent_resolved = p.parent.resolve()
    except OSError:
        return None, f"refused unsafe profile path: {raw_path}"
    if parent_resolved != expected_tmp:
        return None, f"refused unsafe profile path: {raw_path}"

    candidate = parent_resolved / p.name
    try:
        st = os.lstat(candidate)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, f"refused unsafe profile path: {raw_path}"

    uid = os.getuid() if my_uid is None else my_uid
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
        return None, f"refused unsafe profile path: {raw_path}"

    return candidate, None


def remove_profile_dir(
    raw_path: str,
    *,
    tmp_root: Path | None = None,
    my_uid: int | None = None,
) -> tuple[bool, str | None]:
    """Safely remove a validated Puppeteer temp profile directory."""
    safe_path, reason = validate_profile_dir(raw_path, tmp_root=tmp_root, my_uid=my_uid)
    if safe_path is None:
        return False, reason
    try:
        shutil.rmtree(safe_path)
    except FileNotFoundError:
        return False, None
    except OSError as e:
        return False, f"failed to remove {safe_path}: {e}"
    return True, str(safe_path)


def read_identity(pid: int) -> str | None:
    """Start time and command line of `pid` (None when it does not exist): a reused pid has a different one."""
    try:
        res = subprocess.run(["/bin/ps", "-o", "lstart=,command=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    out = res.stdout.strip()
    return out or None


def _poll_exit(
    alive: set[int],
    terminated: set[int],
    failed: set[int],
    timeout: float,
    *,
    kill_fn: Callable[[int, int], None],
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
) -> None:
    deadline = monotonic_fn() + max(0.0, timeout)
    while alive:
        for pid in sorted(alive):
            try:
                kill_fn(pid, 0)
            except ProcessLookupError:
                alive.remove(pid)
                terminated.add(pid)
            except PermissionError:
                alive.remove(pid)
                failed.add(pid)
        if not alive or monotonic_fn() >= deadline:
            break
        sleep_fn(0.05)


def terminate_pids(
    pids: list[int],
    *,
    term_timeout: float = 2.0,
    kill_timeout: float = 1.0,
    kill_fn: Callable[[int, int], None] = os.kill,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    still_same: Callable[[int], bool] | None = None,
    skipped: list[int] | None = None,
) -> tuple[list[int], list[int]]:
    """Send SIGTERM, wait up to `term_timeout`, escalate survivors to SIGKILL, and return (terminated, failed).

    `still_same(pid)` is asked right before every SIGTERM and SIGKILL; False means the pid now belongs to another process (it was
    reused), so it is not signalled, counts as terminated (the original is gone) and is appended to `skipped`."""
    unique_pids = sorted(set(pids))
    alive: set[int] = set()
    terminated: set[int] = set()
    failed: set[int] = set()

    def safe(pid: int) -> bool:
        if still_same is None or still_same(pid):
            return True
        if skipped is not None:
            skipped.append(pid)
        return False

    for pid in unique_pids:
        if not safe(pid):
            terminated.add(pid)
            continue
        try:
            kill_fn(pid, signal.SIGTERM)
            alive.add(pid)
        except ProcessLookupError:
            terminated.add(pid)
        except PermissionError:
            failed.add(pid)

    _poll_exit(alive, terminated, failed, term_timeout, kill_fn=kill_fn, sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)

    if alive:
        for pid in sorted(alive):
            if not safe(pid):
                alive.remove(pid)
                terminated.add(pid)
                continue
            try:
                kill_fn(pid, signal.SIGKILL)
            except ProcessLookupError:
                alive.remove(pid)
                terminated.add(pid)
            except PermissionError:
                alive.remove(pid)
                failed.add(pid)
        _poll_exit(alive, terminated, failed, kill_timeout, kill_fn=kill_fn, sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)

    failed.update(alive)
    return sorted(terminated), sorted(failed)


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in TRUTHY


def _group_profile_dirs(group: list[Proc]) -> list[str]:
    seen: set[str] = set()
    dirs: list[str] = []
    for p in group:
        if p.user_data_dir and p.user_data_dir not in seen:
            seen.add(p.user_data_dir)
            dirs.append(p.user_data_dir)
    return dirs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean up orphaned chrome-headless-shell processes spawned from this repo."
    )
    parser.add_argument("--confirm", action="store_true", help="Actually terminate the listed processes (default: list only; env CONFIRM=1)")
    parser.add_argument("--dry-run", action="store_true", help="List orphaned processes without terminating them (wins over --confirm)")
    parser.add_argument("--force", action="store_true", help="Clean even if heavy.lock is currently held")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root: decides the allowed executable roots and the cwd check",
    )
    args = parser.parse_args(argv)

    dry_run = args.dry_run or _env_truthy("DRY_RUN")
    confirm = (args.confirm or _env_truthy("CONFIRM")) and not dry_run
    list_only = not confirm
    force = args.force or _env_truthy("FORCE")

    held, holder = heavy_lock_holder()
    if held:
        who = f"pid {holder['pid']} ({holder.get('label', '?')})" if holder else "another process"
        if confirm and not force:
            print(
                f"clean-orphans: heavy lock is held by {who}; refusing to clean while heavy work is active (pass FORCE=1 to override)",
                file=sys.stderr,
            )
            return 1
        print(f"clean-orphans: warning: heavy lock is held by {who}", file=sys.stderr)

    ps_res = subprocess.run(
        ["/bin/ps", "-axo", "pid=,ppid=,uid=,rss=,etime=,command="],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    procs = parse_ps(ps_res.stdout, my_uid=os.getuid())
    groups = find_orphan_groups(procs, repo_root=args.repo_root)

    if not groups:
        print("No orphaned chrome-headless-shell processes found.")
        return 0

    total_procs = sum(len(g) for g in groups)
    total_rss_mb = sum(p.rss_kb for g in groups for p in g) / 1024.0
    for group in groups:
        root = group[0]
        children = [str(p.pid) for p in group[1:]]
        group_mb = sum(p.rss_kb for p in group) / 1024.0
        child_desc = ", ".join(children) if children else "none"
        profiles = _group_profile_dirs(group)
        prof_desc = f" | profile={', '.join(profiles)}" if profiles else ""
        print(
            f"root pid={root.pid} children=[{child_desc}] elapsed={root.etime} rss={group_mb:.1f} MB{prof_desc}"
        )

    if list_only:
        valid_profiles: set[str] = set()
        for group in groups:
            for raw in _group_profile_dirs(group):
                safe, reason = validate_profile_dir(raw)
                if safe is not None:
                    valid_profiles.add(str(safe))
                elif reason:
                    print(f"clean-orphans: {reason}", file=sys.stderr)
        what = f"{total_procs} process(es) (~{total_rss_mb:.1f} MB RSS) and remove {len(valid_profiles)} temp profile dir(s)"
        if dry_run:
            print(f"Dry run: would terminate {what}.")
        else:
            print(f"Listed only, nothing was terminated: this would terminate {what}. Re-run with CONFIRM=1 to do it.")
        return 0

    total_terminated = 0
    total_failed = 0
    cleaned_kb = 0
    removed_profiles: set[str] = set()
    attempted_profiles: set[str] = set()

    # Fail closed: the identity must still show the command line that was listed (the pid is not already someone else's).
    listed = {p.pid: p.command for g in groups for p in g}
    identities = {pid: ident for pid in listed if (ident := read_identity(pid)) is not None and ident.endswith(listed[pid])}

    def still_same(pid: int) -> bool:
        before = identities.get(pid)
        return before is not None and read_identity(pid) == before

    for group in groups:
        skipped: list[int] = []
        term, fail = terminate_pids([p.pid for p in group], still_same=still_same, skipped=skipped)
        if skipped:
            print(f"clean-orphans: PID(s) {', '.join(str(x) for x in skipped)} changed identity since listing (pid reused or gone); not signalled", file=sys.stderr)
        term_set = set(term) - set(skipped)
        total_terminated += len(term_set)
        total_failed += len(fail)
        cleaned_kb += sum(p.rss_kb for p in group if p.pid in term_set)
        if fail:
            print(
                f"clean-orphans: failed to terminate PID(s) {', '.join(str(x) for x in fail)}; skipping profile removal",
                file=sys.stderr,
            )
            continue
        for raw in _group_profile_dirs(group):
            if raw in attempted_profiles:
                continue
            attempted_profiles.add(raw)
            removed, detail = remove_profile_dir(raw)
            if removed and detail:
                removed_profiles.add(detail)
            elif detail:
                print(f"clean-orphans: {detail}", file=sys.stderr)

    cleaned_mb = cleaned_kb / 1024.0
    print(
        f"Cleaned {total_terminated} process(es) (~{cleaned_mb:.1f} MB RSS) "
        f"and removed {len(removed_profiles)} temp profile dir(s)."
    )
    return 0 if total_failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
