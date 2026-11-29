"""The projects root and per-project file access: the trust boundary of the project tools. Thin I/O over policy.py's names.

A project is a directory `<root>/<name>` (name: policy.PROJECT_NAME_RE). Tool input only ever supplies a name or a script id,
both checked against a strict regex before any path is built; the CLI is then given the server-built path, never input text.
Every access (a) opens the root and the project with O_DIRECTORY|O_NOFOLLOW and fstat-checks owner and mode, (b) lstat-scans the
project for symlinks and special files (`scan`), and (c) reads and writes files through directory fds with O_NOFOLLOW. Writers
hold a per-project flock (`<root>/.locks/<name>.lock`) and compare-and-swap on the file's sha256.

Not defended: another process running as the same user that races the directory (replaces `<root>/<name>` between our check and
the CLI's use). The root is closed to group/other writes, so only the owner could; that is outside this server's threat model.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import hashlib
import os
import re
import secrets
import shutil
import stat
import time
from pathlib import Path
from typing import AsyncIterator, Mapping

import policy

MAX_PROJECTS = 200
MAX_SCAN_ENTRIES = 2000
MAX_SCRIPTS = 50
MAX_READ_BYTES = 1_000_000          # script files; the ledger and source use the CLI's own caps (see project_tools)
LOCK_WAIT_S = 20.0
SKIP_CONTENTS = {("out",), ("public", "mermaid")}   # generated output/cache: only the directory itself is checked (public/audio is checked 1 level deep)
_SHA = re.compile(r"[0-9a-f]{64}")


class ProjectError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


# ---- the root ----

def default_root(environ: Mapping[str, str], home: Path) -> Path:
    """`$NARRATE_MCP_PROJECTS` from the server's own environment, else ~/narrate-projects. Raises ValueError when not absolute."""
    raw = (environ.get("NARRATE_MCP_PROJECTS") or "").strip()
    if raw and not os.path.isabs(raw):
        raise ValueError(f"NARRATE_MCP_PROJECTS must be an absolute path (got {raw!r})")
    return Path(raw) if raw else home / "narrate-projects"


def _is_or_inside(path: Path, base: Path) -> bool:
    return path == base or base in path.parents


def preflight_root(root: Path, *, home: Path, repo: Path, cache_dir: Path) -> None:
    """Refuse an unusable projects root (raises OSError with a one-line reason); create it with 0700 when missing."""
    if not root.is_absolute():
        raise OSError(f"projects root {root} is not an absolute path")
    real, home_r, repo_r, cache_r = (Path(os.path.realpath(p)) for p in (root, home, repo, cache_dir))
    if home_r == real or real in home_r.parents:
        raise OSError(f"projects root {root} is your home directory or one of its parents; choose a dedicated directory")
    if _is_or_inside(real, repo_r) or real in repo_r.parents:
        raise OSError(f"projects root {root} overlaps the narrate-mlx checkout; choose a directory outside it")
    if _is_or_inside(real, cache_r) or real in cache_r.parents:
        raise OSError(f"projects root {root} overlaps {cache_dir} (the job cache); choose another directory")
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    except (FileExistsError, NotADirectoryError):
        raise OSError(f"projects root {root} is not a directory") from None
    st = os.lstat(root)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(f"projects root {root} is a symlink or not a directory")
    if st.st_uid != os.getuid():
        raise OSError(f"projects root {root} is not owned by you")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise OSError(f"projects root {root} is writable by group or others; run: chmod go-w {root}")


# ---- opening ----

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _check_dir(fd: int, what: str) -> None:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        raise ProjectError("workdir_invalid", f"{what} is not a directory")
    if st.st_uid != os.getuid():
        raise ProjectError("workdir_invalid", f"{what} is not owned by you")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ProjectError("workdir_invalid", f"{what} is writable by group or others")


def _open_dir(name: str, what: str, dir_fd: int | None = None, check: bool = True) -> int:
    try:
        fd = os.open(name, _DIR, dir_fd=dir_fd)
    except FileNotFoundError:
        raise ProjectError("not_found", f"{what} does not exist") from None
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ProjectError("workdir_invalid", f"{what} is a symlink or not a directory") from None
        raise ProjectError("workdir_invalid", f"{what} cannot be opened ({e.strerror})") from None
    if check:
        try:
            _check_dir(fd, what)
        except BaseException:
            os.close(fd)
            raise
    return fd


class ProjectStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def path(self, name: str) -> Path:
        """The server-built path handed to the CLI. Only for a name that passed policy.is_project_name."""
        if not policy.is_project_name(name):
            raise ProjectError("invalid_params", "project must be 1..48 characters: a-z, 0-9 and -, not starting with -")
        return self.root / name

    @contextlib.contextmanager
    def _root_fd(self):
        fd = _open_dir(str(self.root), "the projects root", check=False)
        try:
            _check_dir(fd, "the projects root")
            yield fd
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def open_project(self, name: str):
        """Yield an fd of the project directory (opened without following symlinks, owner and mode checked)."""
        self.path(name)
        with self._root_fd() as rfd:
            fd = _open_dir(name, "the project", dir_fd=rfd)
        try:
            yield fd
        finally:
            os.close(fd)

    # listing and scanning

    def list_projects(self) -> tuple[list[str], bool]:
        with self._root_fd():
            names = sorted(e.name for e in os.scandir(self.root)
                           if policy.is_project_name(e.name) and e.is_dir(follow_symlinks=False))
        return names[:MAX_PROJECTS], len(names) > MAX_PROJECTS

    def scan(self, name: str) -> int:
        """lstat the whole project (never following links): any symlink, hardlink (st_nlink > 1) or non-regular file is `workdir_invalid`,
        as is a project with more than MAX_SCAN_ENTRIES entries. Contents of out/, public/mermaid, and per-video dirs under
        public/audio/<vid>/ are skipped (the directories themselves — including public/audio/<vid> — are checked). Returns the entry count."""
        with self.open_project(name):
            pass
        count, stack = 0, [(self.path(name), ())]
        while stack:
            d, rel = stack.pop()
            try:
                it = list(os.scandir(d))
            except OSError as e:
                raise ProjectError("workdir_invalid", f"cannot read {'/'.join(rel) or 'the project'} ({e.strerror})") from None
            for e in it:
                count += 1
                if count > MAX_SCAN_ENTRIES:
                    raise ProjectError("workdir_invalid", f"the project has more than {MAX_SCAN_ENTRIES} entries")
                r = rel + (e.name,)
                st = e.stat(follow_symlinks=False)
                mode = st.st_mode
                if stat.S_ISLNK(mode):
                    raise ProjectError("workdir_invalid", f"{'/'.join(r)[:120]} is a symlink; remove it")
                if stat.S_ISDIR(mode):
                    if r not in SKIP_CONTENTS and not (len(r) == 3 and r[:2] == ("public", "audio")):
                        stack.append((Path(e.path), r))
                elif not stat.S_ISREG(mode):
                    raise ProjectError("workdir_invalid", f"{'/'.join(r)[:120]} is not a regular file")
                elif st.st_nlink > 1:
                    raise ProjectError("workdir_invalid", f"{'/'.join(r)[:120]} is a hardlink; remove it")
        return count

    # creating

    def create(self, name: str) -> None:
        self.path(name)
        with self._root_fd() as rfd:
            try:
                os.mkdir(name, 0o700, dir_fd=rfd)
            except FileExistsError:
                raise ProjectError("project_exists", "A project with that name already exists.") from None

    def discard_new(self, name: str) -> None:
        """Roll back a project this very call created (init failed). Only ever called right after `create`."""
        p = self.path(name)
        with contextlib.suppress(OSError):
            if stat.S_ISDIR(os.lstat(p).st_mode):
                shutil.rmtree(p)

    # reading

    def exists(self, name: str, parts: tuple[str, ...]) -> bool:
        """True when <project>/<parts...> exists as a regular single-link file (via O_NOFOLLOW dir fds); raises ProjectError on links/specials."""
        with self.open_project(name) as pfd:
            fds = [pfd]
            try:
                for part in parts[:-1]:
                    try:
                        fds.append(os.open(part, _DIR, dir_fd=fds[-1]))
                    except FileNotFoundError:
                        return False
                    except OSError:
                        raise ProjectError("workdir_invalid", f"{part} is a symlink or not a directory") from None
                try:
                    fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fds[-1])
                except FileNotFoundError:
                    return False
                except OSError as e:
                    raise ProjectError("workdir_invalid", f"{parts[-1][:80]} is a symlink or cannot be opened ({e.strerror})") from None
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                        raise ProjectError("workdir_invalid", f"{parts[-1][:80]} is not a regular file")
                    return True
                finally:
                    os.close(fd)
            finally:
                for fd in fds[1:]:
                    os.close(fd)

    def list_area_files(self, name: str, parts: tuple[str, ...], suffix: str, id_check) -> list[str]:
        """Sorted valid `<id>` stems in `<project>/<parts...>` with `suffix` (regular single-link files only); [] if missing."""
        with self.open_project(name) as pfd:
            fds = [pfd]
            try:
                for part in parts:
                    try:
                        fds.append(os.open(part, _DIR, dir_fd=fds[-1]))
                    except FileNotFoundError:
                        return []
                    except OSError:
                        raise ProjectError("workdir_invalid", f"{part} is a symlink or not a directory") from None
                out = []
                with os.scandir(fds[-1]) as it:
                    for e in it:
                        stem = e.name[:-len(suffix)] if e.name.endswith(suffix) else None
                        if stem is None or not id_check(stem):
                            continue
                        st = e.stat(follow_symlinks=False)
                        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                            raise ProjectError("workdir_invalid", f"{'/'.join(parts)}/{e.name[:80]} is not a regular file")
                        out.append(stem)
                out.sort()
                return out
            finally:
                for fd in fds[1:]:
                    os.close(fd)

    def read(self, name: str, parts: tuple[str, ...], cap: int) -> bytes | None:
        """The bytes of <project>/<parts...> (None when missing), through directory fds without following links. A file over
        `cap` bytes is `too_large`; anything that is not a regular file is `workdir_invalid`."""
        with self.open_project(name) as pfd:
            fds = [pfd]
            try:
                for part in parts[:-1]:
                    try:
                        fds.append(os.open(part, _DIR, dir_fd=fds[-1]))
                    except FileNotFoundError:
                        return None
                    except OSError:
                        raise ProjectError("workdir_invalid", f"{part} is a symlink or not a directory") from None
                return _read_at(fds[-1], parts[-1], cap)
            finally:
                for fd in fds[1:]:
                    os.close(fd)

    def list_scripts(self, name: str, *, skip_invalid: bool = False) -> list[tuple[str, int]]:
        """(id, bytes) of scripts/*.json, sorted by id. Files whose stem is not a valid script id are ignored.
        With `skip_invalid=True`, symlinks/hardlinks/non-regular script entries are skipped rather than raising `workdir_invalid`."""
        with self.open_project(name) as pfd:
            try:
                sfd = os.open("scripts", _DIR, dir_fd=pfd)
            except FileNotFoundError:
                return []
            except OSError:
                if skip_invalid:
                    return []
                raise ProjectError("workdir_invalid", "scripts is a symlink or not a directory") from None
            try:
                out = []
                with os.scandir(sfd) as it:
                    for e in it:
                        stem = e.name[:-5] if e.name.endswith(".json") else None
                        if stem is None or not policy.is_script_id(stem):
                            continue
                        st = e.stat(follow_symlinks=False)
                        if not stat.S_ISREG(st.st_mode):
                            if skip_invalid:
                                continue
                            raise ProjectError("workdir_invalid", f"scripts/{e.name[:80]} is not a regular file")
                        if st.st_nlink > 1:
                            if skip_invalid:
                                continue
                            raise ProjectError("workdir_invalid", f"scripts/{e.name[:80]} is a hardlink")
                        out.append((stem, st.st_size))
            finally:
                os.close(sfd)
        out.sort()
        if len(out) > MAX_SCRIPTS:
            raise ProjectError("too_large", f"The project has more than {MAX_SCRIPTS} scripts.")
        return out

    # writing

    @contextlib.asynccontextmanager
    async def lock(self, name: str, timeout: float = LOCK_WAIT_S) -> AsyncIterator[None]:
        """The per-project writer lock (flock on <root>/.locks/<name>.lock). `conflict` when it stays busy for `timeout` seconds."""
        self.path(name)
        with self._root_fd() as rfd:
            try:
                os.mkdir(".locks", 0o700, dir_fd=rfd)
            except FileExistsError:
                pass
            lfd = _open_dir(".locks", "the lock directory", dir_fd=rfd)
        try:
            fd = os.open(f"{name}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=lfd)
        finally:
            os.close(lfd)
        try:
            end = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise ProjectError("conflict", "The project is busy (another write is in progress); try again.") from None
                    await asyncio.sleep(0.05)
            yield
        finally:
            os.close(fd)    # closing releases the flock

    def write_script_cas(self, name: str, script_id: str, data: bytes, expected: str | None) -> str:
        """Replace scripts/<id>.json with `data` if its current sha256 equals `expected` (None: it must not exist). The caller holds
        `lock(name)`. Atomic: an O_EXCL temp file in the same directory, fsync, os.replace. Returns the new sha256."""
        if not policy.is_script_id(script_id):
            raise ProjectError("invalid_params", "id must be a-z, 0-9, _ and -, 1..64 characters, not starting with _ or -")
        if expected is not None and not is_sha256(expected):
            raise ProjectError("invalid_params", "expected_sha256 must be 64 lower-case hex digits or null")
        fname = f"{script_id}.json"
        with self.open_project(name) as pfd:
            try:
                os.mkdir("scripts", 0o755, dir_fd=pfd)
            except FileExistsError:
                pass
            try:
                sfd = os.open("scripts", _DIR, dir_fd=pfd)
            except OSError:
                raise ProjectError("workdir_invalid", "scripts is a symlink or not a directory") from None
            try:
                return _write_cas_at(
                    sfd, fname, data, expected, MAX_READ_BYTES,
                    missing_msg="There is no such script (expected_sha256 was given); use null to create it.",
                    exists_msg="The script already exists; pass its sha256 as expected_sha256 to replace it.",
                    changed_msg="The script changed since you read it (expected_sha256 does not match); read it again and redo the edit.",
                )
            finally:
                os.close(sfd)

    def write_ledger_cas(self, name: str, data: bytes, expected: str | None, cap: int = 2_000_000) -> str:
        """Replace ledger.json with `data` if its current sha256 equals `expected` (None: must not exist). Caller holds `lock(name)`."""
        if expected is not None and not is_sha256(expected):
            raise ProjectError("invalid_params", "expected_sha256 must be 64 lower-case hex digits or null")
        with self.open_project(name) as pfd:
            return _write_cas_at(
                pfd, "ledger.json", data, expected, cap,
                missing_msg="There is no ledger.json (expected_sha256 was given); use null to create it.",
                exists_msg="ledger.json already exists; pass its sha256 as expected_sha256 to replace it.",
                changed_msg="ledger.json changed since you read it (expected_sha256 does not match); read it again and redo the edit.",
            )


def _write_cas_at(dir_fd: int, fname: str, data: bytes, expected: str | None, cap: int, *,
                  missing_msg: str, exists_msg: str, changed_msg: str) -> str:
    tmp = f".{fname}.{secrets.token_hex(6)}.tmp"
    made = False
    try:
        cur = _read_at(dir_fd, fname, cap)
        if (cur is None) != (expected is None) or (cur is not None and sha256_hex(cur) != expected):
            raise ProjectError("conflict", changed_msg if cur is not None else missing_msg if expected is not None else exists_msg)
        wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
        made = True
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(wfd, view):]
            os.fsync(wfd)
        finally:
            os.close(wfd)
        os.replace(tmp, fname, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        made = False
        os.fsync(dir_fd)
    finally:
        if made:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=dir_fd)
    return sha256_hex(data)


def _read_at(dir_fd: int, name: str, cap: int) -> bytes | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ProjectError("workdir_invalid", f"{name[:80]} is a symlink or cannot be read ({e.strerror})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ProjectError("workdir_invalid", f"{name[:80]} is not a regular file")
        if st.st_nlink > 1:
            raise ProjectError("workdir_invalid", f"{name[:80]} is a hardlink")
        if st.st_size > cap:
            raise ProjectError("too_large", f"{name[:80]} is over {cap // 1000} KB")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise ProjectError("too_large", f"{name[:80]} is over {cap // 1000} KB")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)
