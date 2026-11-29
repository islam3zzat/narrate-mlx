"""Validation of the files a job leaves behind, and the PNG embedding, split out of runner.py (a pure move).

Every deliverable is re-checked before the server returns it: regular file, ours, not a link, sane size and header
(`verify_wav`, `verify_project_artifact`), and a still is downscaled for embedding with a size cap (`embed_png`).
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import wave
from pathlib import Path
from struct import error as struct_error
from typing import Any, Mapping

import policy

MAX_WAV_BYTES = 200 * 1024 * 1024
MIN_WAV_BYTES = 44
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MIN_PNG_BYTES = 67
MAX_PNG_BYTES = 50 * 1024 * 1024
MAX_PNG_DIM = 8192   # width and height limit for embedding: ffmpeg decodes the whole bitmap (60000x60000 is ~14 GB of RGBA)


class EmbedRefused(Exception):
    """The PNG is not embedded because its header claims impossible or unsafe dimensions. `code` is a typed error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def png_dimensions(raw: bytes) -> tuple[int, int] | None:
    """(width, height) from the IHDR chunk, which must directly follow the 8-byte signature; None when it is not there."""
    if len(raw) < 24 or not raw.startswith(PNG_MAGIC) or raw[8:12] != b"\x00\x00\x00\x0d" or raw[12:16] != b"IHDR":
        return None
    return int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")
VALID_ARTIFACT_KINDS = frozenset({"mp4", "png", "contact-sheet", "wav", "json", "md"})
MIN_MP4_BYTES = 128
MAX_MP4_BYTES = 2 * 1024 * 1024 * 1024
MAX_DOC_BYTES = 20 * 1024 * 1024


def _valid_wav_file(f: Any, size: int) -> bool:
    head = f.read(12)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return False
    f.seek(0)
    try:
        with wave.open(f) as w:  # read-only header parse; the position afterwards is the start of the sample data
            frame_bytes = w.getnchannels() * w.getsampwidth()
            return (1 <= w.getnchannels() <= 2 and 1 <= w.getsampwidth() <= 4 and 8000 <= w.getframerate() <= 192000
                    and w.getnframes() > 0 and f.tell() + w.getnframes() * frame_bytes <= size)
    except (wave.Error, EOFError, struct_error, RuntimeError):
        return False


def verify_wav(job_dir: Path, path: Path | str) -> Path | None:
    """The real path of a WAV that is safe to hand to a client, or None. It must live inside the real job dir, be a
    regular file (lstat: a symlink is refused), 44 B .. 200 MB, and start with RIFF....WAVE."""
    try:
        real_dir = Path(os.path.realpath(job_dir))
        p = Path(path)
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or not MIN_WAV_BYTES <= st.st_size <= MAX_WAV_BYTES:
            return None
        real = Path(os.path.realpath(p))
        if real.parent != real_dir:
            return None
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev):
                return None
            ok = _valid_wav_file(f, fst.st_size)
        return real if ok else None
    except (OSError, ValueError, OverflowError):
        return None


def _no_symlinks_under(real_root: Path, real_target: Path, raw_path: Path, workdir: Path | None = None) -> bool:
    if not real_target.is_relative_to(real_root) or real_target == real_root:
        return False
    if raw_path.is_absolute():
        if stat.S_ISLNK(os.lstat(raw_path).st_mode):
            return False
        for base in (workdir, real_root):
            if base is not None and raw_path.is_relative_to(base):
                cur_raw = base
                for part in raw_path.relative_to(base).parts:
                    cur_raw = cur_raw / part
                    if stat.S_ISLNK(os.lstat(cur_raw).st_mode):
                        return False
    cur = real_root
    for part in real_target.relative_to(real_root).parts:
        cur = cur / part
        if stat.S_ISLNK(os.lstat(cur).st_mode):
            return False
    return True


def verify_project_artifact(workdir: Path, kind: str, path: Path | str) -> Path | None:
    """Re-verify an explainer-video artifact inside `workdir`: no symlinks or hardlinks, owned by us, valid header/size."""
    if kind not in VALID_ARTIFACT_KINDS:
        return None
    try:
        real_wd = Path(os.path.realpath(workdir))
        p = Path(path)
        if not p.is_absolute():
            return None
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink > 1:
            return None
        real = Path(os.path.realpath(p))
        if not _no_symlinks_under(real_wd, real, p, workdir):
            return None
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or fst.st_nlink > 1:
                return None
            sz = fst.st_size
            if kind == "wav":
                ok = MIN_WAV_BYTES <= sz <= MAX_WAV_BYTES and _valid_wav_file(f, sz)
            elif kind == "mp4":
                head = f.read(12)
                ok = MIN_MP4_BYTES <= sz <= MAX_MP4_BYTES and len(head) >= 12 and head[4:8] == b"ftyp"
            elif kind in ("png", "contact-sheet"):
                head = f.read(8)
                ok = MIN_PNG_BYTES <= sz <= MAX_PNG_BYTES and head == PNG_MAGIC
            elif kind == "json":
                ok = 0 < sz <= MAX_DOC_BYTES
                if ok and sz <= 5 * 1024 * 1024:
                    json.loads(f.read(sz + 1).decode("utf-8"))
            else:  # "md"
                ok = 0 < sz <= MAX_DOC_BYTES
        return real if ok else None
    except (OSError, ValueError, OverflowError, UnicodeDecodeError):
        return None


def _find_ffmpeg(environ: Mapping[str, str] | None = None) -> str | None:
    ff = shutil.which("ffmpeg", path=(environ or os.environ).get("PATH"))
    if ff:
        return ff
    for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def embed_png(path: Path, *, max_bytes: int = policy.EMBED_PNG_MAX_BYTES,
              environ: Mapping[str, str] | None = None) -> bytes | None:
    """Read a verified PNG and downscale via ffmpeg pipe if over `max_bytes`. Returns <= max_bytes PNG bytes or None.
    Raises EmbedRefused (typed) when the IHDR is missing, zero or over MAX_PNG_DIM in either direction (checked before ffmpeg)."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink > 1 or not MIN_PNG_BYTES <= st.st_size <= MAX_PNG_BYTES:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev):
                return None
            raw = f.read(MAX_PNG_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_PNG_BYTES or not raw.startswith(PNG_MAGIC):
        return None
    dims = png_dimensions(raw)   # decided from the header alone, before anything decodes the image
    if dims is None:
        raise EmbedRefused("internal", "The PNG has no valid IHDR header chunk.")
    if dims[0] == 0 or dims[1] == 0:
        raise EmbedRefused("internal", "The PNG header claims a zero width or height.")
    if dims[0] > MAX_PNG_DIM or dims[1] > MAX_PNG_DIM:
        raise EmbedRefused("too_large", f"The PNG is {dims[0]}x{dims[1]} pixels; images over {MAX_PNG_DIM}x{MAX_PNG_DIM} are not embedded.")
    if len(raw) <= max_bytes:
        return raw
    ff = _find_ffmpeg(environ)
    if not ff:
        return None
    for width in (1280, 960, 720, 480, 360):
        try:
            r = subprocess.run(
                [ff, "-v", "error", "-y", "-f", "png_pipe", "-i", "pipe:0",
                 "-vf", f"scale='min({width},iw)':-2", "-c:v", "png", "-compression_level", "9",
                 "-f", "image2pipe", "pipe:1"],
                input=raw, capture_output=True, timeout=20, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode == 0 and r.stdout.startswith(PNG_MAGIC) and len(r.stdout) <= max_bytes:
            return r.stdout
    return None
