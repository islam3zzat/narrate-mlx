"""Render manifest builder and helpers for explainer-video. Stdlib only."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from env import (
    ALIGN_MODEL,
    CHAPTER_FRAMES,
    FPS,
    KOKORO_MODEL,
    LEAD,
    SILMA_MODEL,
    TAIL,
    TRANSITION_FRAMES,
    atomic_write_text,
    find_ffprobe,
    scene_starts,
)

_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


def build_manifest(
    data: dict,
    *,
    mp4: dict,
    draft: bool,
    scale: float,
    preset: str,
    pronounce_table: dict,
    source: dict,
    dedup: dict | None = None,
    speak: dict | None = None,
    user_visuals: dict | None = None,
) -> dict:
    """Build a render manifest dictionary from rendered timing data and encode metadata."""
    language = data.get("language") or "en"
    fps = data["fps"]

    canonical = json.dumps(pronounce_table, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    pronounce_sha = hashlib.sha256(canonical.encode("ascii")).hexdigest()

    started, _ = scene_starts(data["scenes"])
    scenes_out: list[dict] = []
    for sc, start in started:
        frames = sc["frames"]
        lead_frames = sc["leadFrames"]
        offset_sec = (start + lead_frames) / fps
        words_out: list[dict] = []
        for w in sc.get("words") or []:
            start_sec = round(float(offset_sec + w["start"]), 4)
            end_sec = round(float(offset_sec + w["end"]), 4)
            words_out.append({
                "text": w["w"],
                "startSec": start_sec,
                "endSec": end_sec,
                "startFrame": round(float(start + lead_frames + w["start"] * fps), 3),
                "endFrame": round(float(start + lead_frames + w["end"] * fps), 3),
            })
        scenes_out.append({
            "id": sc["id"],
            "startFrame": start,
            "endFrame": start + frames,
            "frames": frames,
            "leadFrames": lead_frames,
            "durationSec": sc["durationSec"],
            "words": words_out,
        })

    return {
        "v": 1,
        "videoId": data["id"],
        "language": language,
        "fps": fps,
        "totalFrames": data["totalFrames"],
        "mp4": mp4,
        "render": {
            "draft": draft,
            "scale": scale,
            "x264Preset": preset,
            "dedup": dedup if dedup is not None else {"enabled": False, "uniqueFrames": None},
        },
        "timeline": {
            "fps": FPS,
            "leadSec": LEAD,
            "tailSec": TAIL,
            "chapterFrames": CHAPTER_FRAMES,
            "transitionFrames": TRANSITION_FRAMES,
        },
        "models": {
            "tts": SILMA_MODEL if language == "ar" else KOKORO_MODEL,
            "align": ALIGN_MODEL,
        },
        "pronunciations": {
            "sha256": pronounce_sha,
            "entries": len(pronounce_table),
        },
        "source": source,
        "speak": speak if speak is not None else {"dir": None, "commit": None, "dirty": None, "contentSha256": None},
        "userVisuals": user_visuals if user_visuals is not None else {"sha256": None, "slugs": []},
        "scenes": scenes_out,
    }


def sha256_file(path: Path) -> tuple[str, int]:
    """Return (sha256_hex, byte_size) for `path`."""
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _git_env() -> dict:
    """Without GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE...: inside a git hook they point at the hook's repo and would
    override `-C <dir>`."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git_source(repo_dir: Path) -> dict:
    """Return {"commit": 40-hex|None, "dirty": bool|None} for the checkout containing `repo_dir`; `dirty` looks only at
    changes under `repo_dir` (so unrelated files elsewhere in the repo do not count). No git -> both None."""
    try:
        head = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            env=_git_env(),
        )
        if head.returncode != 0:
            return {"commit": None, "dirty": None}
        commit = head.stdout.strip().lower()
        if not _COMMIT_RE.fullmatch(commit):
            return {"commit": None, "dirty": None}
        status = subprocess.run(
            ["git", "-C", str(repo_dir), "status", "--porcelain", "--", "."],
            capture_output=True,
            text=True,
            timeout=5,
            env=_git_env(),
        )
        if status.returncode != 0:
            return {"commit": None, "dirty": None}
        return {"commit": commit, "dirty": bool(status.stdout.strip())}
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None}


_SKIP_DIRS = {".venv", "__pycache__", "node_modules", ".git"}
_SPEAK_SUFFIXES = {".py", ".json", ".toml", ".lock"}


def _tree_sha256(root: Path, files: list[Path]) -> str:
    """sha256 over `relpath NUL sha256(file)` lines of `files` (sorted), so renames and edits both change it."""
    h = hashlib.sha256()
    for f in sorted(files, key=lambda p: p.relative_to(root).as_posix()):
        h.update(f"{f.relative_to(root).as_posix()}\0{sha256_file(f)[0]}\n".encode("utf-8"))
    return h.hexdigest()


def speak_source(speak_dir: Path) -> dict:
    """The speak skill the TTS ran from (EXPLAINER_TTS_DIR or the sibling skills/speak): resolved dir, plus the commit
    of the git checkout it is in (and whether that directory has uncommitted changes), else a content hash of its
    source files (.py/.json/.toml/.lock, no .venv). The hash is always filled when there is no commit."""
    speak_dir = speak_dir.resolve()
    git = git_source(speak_dir)
    content = None
    if git["commit"] is None:
        files = [
            f for f in speak_dir.rglob("*")
            if f.suffix in _SPEAK_SUFFIXES and f.is_file() and not f.is_symlink()
            and not any(part in _SKIP_DIRS or part.startswith(".") for part in f.relative_to(speak_dir).parts)
        ]
        content = _tree_sha256(speak_dir, files)
    return {"dir": str(speak_dir), "commit": git["commit"], "dirty": git["dirty"], "contentSha256": content}


def _visual_types(node, out: set) -> None:
    if isinstance(node, dict):
        t = node.get("type")
        if isinstance(t, str):
            out.add(t)
        for v in node.values():
            _visual_types(v, out)
    elif isinstance(node, list):
        for v in node:
            _visual_types(v, out)


def user_visuals_used(data: dict, stage: Path) -> dict:
    """Hash of the user-local visuals this video actually references. `stage` is the mirror the bundle was built from
    (src/visuals-local/<slug>/, synced from ~/.config/explainer-video/visuals before every command). Only slugs that
    appear as a visual `type` in a scene are hashed; none used -> {"sha256": null, "slugs": []}."""
    types: set = set()
    for sc in data.get("scenes", []):
        _visual_types(sc.get("visual"), types)
    slugs = sorted(t for t in types if (stage / t).is_dir() and not t.startswith("."))
    if not slugs:
        return {"sha256": None, "slugs": []}
    h = hashlib.sha256()
    for slug in slugs:
        root = stage / slug
        files = [f for f in root.rglob("*") if f.is_file() and not f.is_symlink()
                 and not any(part.startswith(".") for part in f.relative_to(root).parts)]
        h.update(f"{slug}\0{_tree_sha256(root, files)}\n".encode("utf-8"))
    return {"sha256": h.hexdigest(), "slugs": slugs}


def ffprobe_duration(path: Path) -> float:
    """Return media duration in seconds rounded to 3 decimals using ffprobe."""
    out = subprocess.run(
        [find_ffprobe(), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return round(float(out.stdout.strip()), 3)


def write_manifest(path: Path, manifest: dict) -> None:
    """Atomically write `manifest` as indented ASCII JSON ending with a newline."""
    atomic_write_text(path, json.dumps(manifest, indent=1, ensure_ascii=True) + "\n")
