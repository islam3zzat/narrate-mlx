#!/usr/bin/env python3
"""Safe MCP client config inspection and updates (Claude Desktop / Claude Code). Stdlib only (Python 3.9+)."""
from __future__ import annotations

import argparse
import datetime
import errno
import json
import math
import os
import secrets
import stat
import sys
from pathlib import Path
from typing import Any

MAX_CONFIG_BYTES = 2 * 1024 * 1024
DEFAULT_DESKTOP_CONFIG = Path.home() / "Library/Application Support/Claude/claude_desktop_config.json"
DEFAULT_CLAUDE_CONFIG = Path.home() / ".claude.json"


class ConfigError(Exception):
    pass


def _mcp_dir(repo: Path) -> Path:
    return Path(os.path.realpath(repo / "skills/narrate-mcp"))


def server_entry(repo: Path, uv_bin: str) -> dict[str, Any]:
    mcp_dir = _mcp_dir(repo)
    return {
        "command": uv_bin,
        "args": ["run", "--no-sync", "--project", str(mcp_dir), "python", str(mcp_dir / "server.py")],
    }


def entry_points_to_repo(entry: Any, repo: Path) -> bool:
    if not isinstance(entry, dict):
        return False
    args = entry.get("args")
    if not isinstance(args, list) or not all(isinstance(x, str) and "\x00" not in x for x in args):
        return False
    want_dir = _mcp_dir(repo)
    want_server = want_dir / "server.py"
    try:
        has_proj = any(
            i + 1 < len(args) and "\x00" not in args[i + 1] and Path(os.path.realpath(args[i + 1])) == want_dir
            for i, tok in enumerate(args)
            if tok == "--project"
        )
        has_srv = any("\x00" not in tok and Path(os.path.realpath(tok)) == want_server for tok in args)
    except (ValueError, OSError):
        return False
    return has_proj and has_srv


def _ensure_safe_parent(parent: Path) -> None:
    if parent.is_symlink():
        raise ConfigError(f"{parent} is a symlink; refusing to use it")
    if not parent.exists():
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parent.is_symlink():
        raise ConfigError(f"{parent} is a symlink; refusing to use it")
    st = os.lstat(parent)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise ConfigError(f"{parent} is not a directory owned by you")


def _reject_constant(token: str) -> Any:
    raise ConfigError(f"non-finite JSON constant: {token}")


def _parse_finite_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise ConfigError(f"non-finite JSON number: {token}")
    return val


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ConfigError(f"duplicate JSON key: {k!r}")
        out[k] = v
    return out


def _read_json_config(path: Path) -> tuple[dict[str, Any], bytes, int, tuple[int, int, int, int]] | None:
    """Return (parsed_dict, raw_bytes, mode, stat_sig) or None when missing. Refuses links, hardlinks, foreign, >2 MB, duplicate keys, NaN/Inf."""
    if path.parent.is_symlink():
        raise ConfigError(f"{path.parent} is a symlink; refusing to read config")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ConfigError(f"cannot stat {path}: {e}") from e
    if stat.S_ISLNK(st.st_mode):
        raise ConfigError(f"{path} is a symlink; refusing to use it")
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink > 1:
        raise ConfigError(f"{path} must be a regular single-link file owned by you")
    if st.st_size > MAX_CONFIG_BYTES:
        raise ConfigError(f"{path} exceeds {MAX_CONFIG_BYTES} bytes")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fst = os.fstat(fd)
        if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or fst.st_nlink > 1 or fst.st_size > MAX_CONFIG_BYTES:
            raise ConfigError(f"{path} changed unsafely while opening")
        raw = os.read(fd, MAX_CONFIG_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ConfigError(f"{path} exceeds {MAX_CONFIG_BYTES} bytes")
    try:
        data = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_constant,
            parse_float=_parse_finite_float,
            object_pairs_hook=_no_duplicate_keys,
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise ConfigError(f"{path} is not valid UTF-8 JSON: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a JSON object at top level")
    stat_sig = (fst.st_dev, fst.st_ino, fst.st_mtime_ns, fst.st_size)
    return data, raw, stat.S_IMODE(fst.st_mode), stat_sig


def _dump_json(doc: dict[str, Any]) -> bytes:
    try:
        text = json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        return text.encode("utf-8")
    except (ValueError, UnicodeEncodeError, RecursionError) as e:
        raise ConfigError(f"config contains non-serializable JSON value: {e}") from e


def _write_atomic(dest: Path, data: bytes, mode: int, *, expected_stat: tuple[int, int, int, int] | None = None) -> None:
    tmp = dest.parent / f".{dest.name}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if expected_stat is None:
            try:
                os.link(tmp, dest)
            except FileExistsError:
                raise ConfigError(f"{dest} was created while updating; retry") from None
            except OSError as e:
                if e.errno in (errno.EPERM, errno.ENOTSUP):
                    try:
                        os.lstat(dest)
                    except FileNotFoundError:
                        os.replace(tmp, dest)
                    else:
                        raise ConfigError(f"{dest} was created while updating; retry") from None
                else:
                    raise
            else:
                os.unlink(tmp)
        else:
            try:
                cur = os.lstat(dest)
            except FileNotFoundError:
                raise ConfigError(f"{dest} was removed while updating; retry") from None
            if (stat.S_ISLNK(cur.st_mode)
                    or not stat.S_ISREG(cur.st_mode)
                    or cur.st_uid != os.getuid()
                    or cur.st_nlink > 1
                    or (cur.st_dev, cur.st_ino, cur.st_mtime_ns, cur.st_size) != expected_stat):
                raise ConfigError(f"{dest} changed while updating; retry")
            os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _backup_file(path: Path, orig_raw: bytes) -> Path:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    for i in range(8):
        suffix = f".bak.{stamp}" if i == 0 else f".bak.{stamp}.{secrets.token_hex(3)}"
        bak = path.with_name(path.name + suffix)
        try:
            fd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(orig_raw)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            try:
                os.unlink(bak)
            except OSError:
                pass
            raise
        return bak
    raise ConfigError(f"could not create backup for {path}")


def _write_with_backup(
    config: Path,
    doc: dict[str, Any],
    raw: bytes,
    mode: int,
    stat_sig: tuple[int, int, int, int],
) -> Path:
    payload = _dump_json(doc)
    bak = _backup_file(config, raw)
    try:
        _write_atomic(config, payload, mode, expected_stat=stat_sig)
    except BaseException:
        try:
            os.unlink(bak)
        except OSError:
            pass
        raise
    return bak


def _config_status(path: Path, repo: Path) -> str:
    loaded = _read_json_config(path)
    if loaded is None:
        return "missing"
    data, _, _, _ = loaded
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or "narrate" not in servers:
        return "missing"
    return "this-repo" if entry_points_to_repo(servers["narrate"], repo) else "other-repo"


def cmd_desktop_snippet(repo: Path, uv_bin: str) -> int:
    print(json.dumps({"mcpServers": {"narrate": server_entry(repo, uv_bin)}}, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


def cmd_desktop_install(config: Path, repo: Path, uv_bin: str, force: bool) -> int:
    _ensure_safe_parent(config.parent)
    loaded = _read_json_config(config)
    entry = server_entry(repo, uv_bin)
    if loaded is None:
        doc: dict[str, Any] = {"mcpServers": {"narrate": entry}}
        _write_atomic(config, _dump_json(doc), 0o600, expected_stat=None)
        print(f"created {config}")
        return 0
    doc, raw, mode, stat_sig = loaded
    servers = doc.get("mcpServers")
    if servers is None:
        servers = {}
        doc["mcpServers"] = servers
    elif not isinstance(servers, dict):
        raise ConfigError(f"{config}: mcpServers must be a JSON object")
    existing = servers.get("narrate")
    if existing == entry:
        print(f"already configured ({config})")
        return 0
    if existing is not None and not entry_points_to_repo(existing, repo) and not force:
        print(f"conflict: {config} already defines mcpServers.narrate for another location (use --force to replace)", file=sys.stderr)
        return 2
    servers["narrate"] = entry
    bak = _write_with_backup(config, doc, raw, mode, stat_sig)
    print(f"updated {config} (backup: {bak})")
    return 0


def cmd_desktop_uninstall(config: Path, repo: Path) -> int:
    loaded = _read_json_config(config)
    if loaded is None:
        print("nothing to remove")
        return 0
    doc, raw, mode, stat_sig = loaded
    servers = doc.get("mcpServers")
    if not isinstance(servers, dict) or "narrate" not in servers:
        print("nothing to remove")
        return 0
    if not entry_points_to_repo(servers["narrate"], repo):
        print(f"skipped: {config} mcpServers.narrate points elsewhere")
        return 0
    del servers["narrate"]
    bak = _write_with_backup(config, doc, raw, mode, stat_sig)
    print(f"removed {config} narrate entry (backup: {bak})")
    return 0


def _desktop_path(arg: str | None) -> Path:
    raw = arg or os.environ.get("CLAUDE_DESKTOP_CONFIG")
    return Path(raw).expanduser() if raw else DEFAULT_DESKTOP_CONFIG


def _claude_path(arg: str | None) -> Path:
    raw = arg or os.environ.get("CLAUDE_CONFIG")
    return Path(raw).expanduser() if raw else DEFAULT_CLAUDE_CONFIG


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("desktop-snippet", "desktop-install", "desktop-uninstall", "desktop-status", "claude-status", "claude-owns-repo"):
        p = sub.add_parser(name)
        p.add_argument("--repo", type=Path, required=True)
        if name in ("desktop-snippet", "desktop-install"):
            p.add_argument("--uv", required=True)
        if name.startswith("desktop-"):
            p.add_argument("--config", default=None)
        if name == "desktop-install":
            p.add_argument("--force", action="store_true")
        if name.startswith("claude-"):
            p.add_argument("--claude-config", default=None)
    a = ap.parse_args()
    repo = a.repo.expanduser().resolve()
    try:
        if a.cmd == "desktop-snippet":
            return cmd_desktop_snippet(repo, a.uv)
        if a.cmd == "desktop-install":
            return cmd_desktop_install(_desktop_path(a.config), repo, a.uv, a.force)
        if a.cmd == "desktop-uninstall":
            return cmd_desktop_uninstall(_desktop_path(a.config), repo)
        if a.cmd == "desktop-status":
            print(_config_status(_desktop_path(a.config), repo))
            return 0
        if a.cmd == "claude-status":
            print(_config_status(_claude_path(a.claude_config), repo))
            return 0
        if a.cmd == "claude-owns-repo":
            return 0 if _config_status(_claude_path(a.claude_config), repo) == "this-repo" else 1
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
