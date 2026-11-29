"""Shared constants, environment/tool discovery, and script I/O for explainer-video. Stdlib only."""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import events

SKILL = Path(__file__).resolve().parent
_CONSTANTS = json.loads((SKILL / "src/constants.json").read_text(encoding="utf-8"))

FPS: int = int(_CONSTANTS["fps"])
LEAD: float = float(_CONSTANTS["leadSec"])
TAIL: float = float(_CONSTANTS["tailSec"])
CHAPTER_FRAMES: int = int(_CONSTANTS["chapterFrames"])
TRANSITION_FRAMES: int = int(_CONSTANTS["transitionFrames"])
WPS: dict[str, float] = {k: float(v) for k, v in _CONSTANTS["wps"].items()}
SPEED_MIN = 0.5
SPEED_MAX = 2.0


def scene_starts(scenes: list[dict]) -> tuple[list[tuple[dict, int]], int]:
    """Start frame of each scene and total video frames, accounting for chapter cards and transitions."""
    out: list[tuple[dict, int]] = []
    pos = 0
    for i, sc in enumerate(scenes):
        if sc.get("chapter"):
            pos += CHAPTER_FRAMES - (2 * TRANSITION_FRAMES if i > 0 else TRANSITION_FRAMES)
        out.append((sc, pos))
        pos += sc["frames"]
    return out, pos

ALIGN_MODEL = os.environ.get("EXPLAINER_ALIGN_MODEL", "mlx-community/Qwen3-ForcedAligner-0.6B-8bit")
KOKORO_MODEL = "mlx-community/Kokoro-82M-bf16"
SILMA_MODEL = "silma-ai/silma-tts"
_BROWSER_ANNOUNCED = False

# Languages. A script says which in its top-level "language" (default "en"); "ar" is Modern Standard Arabic and also
# switches the layout to right to left (src/rtl.ts). Each language has one voice model.
LANGS = ("en", "ar")
LANG_MODEL = {"en": "kokoro", "ar": "silma"}
ALIGN_LANGUAGE = {"en": "English", "ar": "Arabic"}   # the aligner's language name; Qwen3-ForcedAligner lists no Arabic, so
                                                       # for "ar" it is a best-effort attempt behind SILMA's own word times
MAX_WORDS = {"en": 75, "ar": 48}                       # about 30 s of narration
TASHKEEL_MIN = 0.5                                     # share of Arabic words that should carry a vowel mark


def die(msg: str, *, code: str) -> None:
    """Print `explainer: msg` and exit 1. `code` is a required machine-readable reason (events.ERROR_CODES) that only the
    --events stream sees; the message and exit status do not depend on it."""
    events.error(code, msg)
    events.done(False)
    sys.exit(f"explainer: {msg}")


_WARNINGS: list[str] = []
MAX_COLLECTED_WARNINGS = 500


def warn(msg: str, flush: bool = False) -> None:
    """Print `warning: {msg}` to stderr exactly as before, and additionally report it as a `warning` event (events.py)
    and keep it in a collector (`collected_warnings`) for `check --json`. Output with events off is unchanged."""
    print(f"warning: {msg}", file=sys.stderr, flush=flush)
    events.warning("warning", msg)
    if len(_WARNINGS) < MAX_COLLECTED_WARNINGS:
        _WARNINGS.append(msg)


def collected_warnings() -> list[str]:
    return list(_WARNINGS)


def cli_hint(*parts: object) -> str:
    """Return a copy-pasteable shell command invoking explainer.py."""
    return " ".join(["python3", shlex.quote(str(SKILL / "explainer.py")), *(shlex.quote(str(p)) for p in parts)])


def find_uv() -> str:
    """Locate the `uv` binary via PATH or standard macOS/user install locations."""
    uv = shutil.which("uv")
    if uv:
        return uv
    for p in (Path.home() / ".local/bin/uv", Path("/opt/homebrew/bin/uv"), Path("/usr/local/bin/uv")):
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    die("uv not found. Install it: brew install uv (or set PATH)", code="tool_missing")


_MEDIA_TOOL_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")


def _find_tool(name: str) -> str:
    """`name` via PATH, else the standard Homebrew locations (a GUI-launched server has a minimal PATH); else the bare
    name, so a missing tool fails exactly as before (FileNotFoundError at the call)."""
    found = shutil.which(name)
    if found:
        return found
    for d in _MEDIA_TOOL_DIRS:
        p = Path(d) / name
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return name


def find_ffmpeg() -> str:
    return _find_tool("ffmpeg")


def find_ffprobe() -> str:
    return _find_tool("ffprobe")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write `data` to `path` via a sibling temp file and os.replace so crashes never leave truncated files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    atomic_write_bytes(path, text.encode(encoding))


def sync_uv_env(project: Path, env: dict | None = None, quiet: bool = True) -> None:
    """Sync a uv project, retrying with --system-certs if a TLS proxy rejects the default trust store."""
    cmd = [find_uv(), "sync", *(["--quiet"] if quiet else []), "--project", str(project)]
    if subprocess.run(cmd, env=env, stdout=sys.stderr).returncode == 0:
        return
    warn("uv sync failed; retrying with system TLS certificates", flush=True)
    subprocess.run([*cmd, "--system-certs"], env=env, stdout=sys.stderr, check=True)


def inside(workdir: Path, p: Path) -> bool:
    try:
        p.resolve().relative_to(workdir.resolve())
        return True
    except ValueError:
        return False


def tool_env() -> dict:
    """Environment with node on PATH (falls back to the newest nvm install)."""
    env = dict(os.environ)
    if shutil.which("node", path=env.get("PATH")) is None:
        versions = sorted((Path.home() / ".nvm/versions/node").glob("v*/bin/node"),
                          key=lambda p: [int(x) for x in re.findall(r"\d+", p.parts[-3])])
        if not versions:
            die("node not found. Install Node.js (brew install node).", code="tool_missing")
        env["PATH"] = f"{versions[-1].parent}{os.pathsep}{env.get('PATH', '')}"
    return env


def _required_node_paths(skill_dir: Path) -> tuple[str, ...]:
    bins = ("node_modules/.bin/remotion", "node_modules/.bin/tsx")
    pkg_json = skill_dir / "package.json"
    if not pkg_json.is_file():
        return bins
    deps = json.loads(pkg_json.read_text(encoding="utf-8")).get("dependencies", {})
    return bins + tuple(f"node_modules/{pkg}/package.json" for pkg in sorted(deps))


def ensure_deps(env: dict) -> None:
    if all((SKILL / f).exists() for f in _required_node_paths(SKILL)):
        return
    print("[setup] installing Remotion (first run only)...", file=sys.stderr, flush=True)
    cmd = ["npm", "ci" if (SKILL / "package-lock.json").exists() else "install", "--no-audit", "--no-fund"]
    subprocess.run(cmd, cwd=SKILL, env=env, stdout=sys.stderr, check=True)


_SYSTEM_BROWSERS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def _cached_headless_shell() -> str | None:
    """Return the newest locally cached executable chrome-headless-shell without triggering a download."""
    roots = (
        SKILL / "node_modules/.remotion/chrome-headless-shell",
        Path.home() / ".cache/puppeteer/chrome-headless-shell",
    )
    for root in roots:
        if not root.is_dir():
            continue
        candidates = [
            p for p in root.rglob("chrome-headless-shell")
            if p.is_file() and os.access(p, os.X_OK)
        ]
        if candidates:
            candidates.sort(key=lambda p: [int(x) for x in re.findall(r"\d+", str(p.relative_to(root)))])
            return str(candidates[-1])
    return None


def browser_exe() -> str | None:
    """Resolve the browser executable: $EXPLAINER_BROWSER > cached chrome-headless-shell > installed Chrome/Edge."""
    exe = os.environ.get("EXPLAINER_BROWSER")
    if exe:
        return exe
    exe = _cached_headless_shell()
    if exe:
        return exe
    for p in _SYSTEM_BROWSERS:
        if Path(p).exists():
            return p
    return None


def browser_args() -> list[str]:
    exe = browser_exe()
    return [f"--browser-executable={exe}"] if exe else []


def hf_cache_dir() -> Path:
    """Return the Hugging Face Hub cache directory."""
    hub_cache = os.environ.get("HF_HUB_CACHE", "").strip()
    if hub_cache:
        return Path(hub_cache).expanduser()
    hf_home = os.environ.get("HF_HOME", "").strip()
    if hf_home:
        return Path(hf_home).expanduser() / "hub"
    return Path.home() / ".cache/huggingface/hub"


def hf_model_cached(repo_id: str) -> bool:
    """True when `repo_id` has at least one cached snapshot directory in the HF hub cache."""
    snaps = hf_cache_dir() / f"models--{repo_id.replace('/', '--')}" / "snapshots"
    try:
        return snaps.is_dir() and any(p.is_dir() for p in snaps.iterdir())
    except OSError:
        return False


def announce_model_download_if_missing(
    repo_id: str,
    approx_size: str,
    announced: set[str] | None = None,
) -> bool:
    """Log a first-run model download notice to stderr if `repo_id` is not yet cached."""
    if announced is not None and repo_id in announced:
        return False
    if hf_model_cached(repo_id):
        return False
    print(f"[setup] downloading {repo_id} ({approx_size}, first run only)...", file=sys.stderr, flush=True)
    if announced is not None:
        announced.add(repo_id)
    return True


def announce_browser_download_if_missing(exe: str | None) -> bool:
    """Log a first-run Remotion browser download notice to stderr when no local browser was found."""
    global _BROWSER_ANNOUNCED
    if exe is not None or _BROWSER_ANNOUNCED:
        return False
    _BROWSER_ANNOUNCED = True
    print(
        "[setup] no local Chrome/Edge or cached headless shell found; Remotion will download "
        "chrome-headless-shell (~150 MB, first run only)...",
        file=sys.stderr,
        flush=True,
    )
    return True


def find_speak() -> Path:
    # The sibling skills/speak in this repo comes first, so the project is self-contained.
    candidates = [os.environ.get("EXPLAINER_TTS_DIR"), SKILL.parent / "speak"]
    for c in candidates:
        if c and (Path(c) / "speak.py").exists():
            return Path(c).resolve()
    die("'speak' skill not found next to explainer-video. Set EXPLAINER_TTS_DIR to its folder "
        "(the one containing speak.py).", code="tool_missing")


def english_voices() -> list[str]:
    """The valid Kokoro English voices: speak/voices.json, the one list speak.py and src/voices.ts read too."""
    p = find_speak() / "voices.json"
    try:
        voices = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        die(f"{p}: cannot read the voice list: {e}", code="internal")
    if not (isinstance(voices, list) and voices and all(isinstance(v, str) for v in voices)):
        die(f"{p}: expected a non-empty JSON array of voice names", code="internal")
    return voices


SCRIPT_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")   # an id given with `check --candidate` (the MCP server's rule for script ids)


def load_scripts(workdir: Path, ids: list[str], candidate: tuple[str, dict] | None = None,
                 allow_empty: bool = False) -> list[tuple[str, dict]]:
    """The workdir's scripts as (id, script), optionally narrowed to `ids`. `candidate` (id, script) stands in for the file of that
    id, or is added when there is none (`check --candidate`: validate a script before it is written); it needs no scripts/ dir."""
    found = sorted((workdir / "scripts").glob("*.json"))
    if not found and candidate is None:
        if allow_empty and not ids:
            return []
        die(f"no scripts in {workdir / 'scripts'}. Run: {cli_hint('init', workdir)}", code="workdir_invalid")
    out = []
    for p in found:
        if ids and p.stem not in ids:
            continue
        if candidate is not None and p.stem == candidate[0]:
            continue
        try:
            out.append((p.stem, json.loads(p.read_text(encoding="utf-8"))))
        except json.JSONDecodeError as e:
            die(f"{p.name}: invalid JSON: {e}", code="script_invalid")
    if candidate is not None and (not ids or candidate[0] in ids):
        out.append(candidate)
        out.sort(key=lambda t: t[0] + ".json")   # the file order of the real directory
    if ids and len(out) != len(set(ids)):
        have = [p.stem for p in found] + ([candidate[0]] if candidate is not None and candidate[0] not in {p.stem for p in found} else [])
        die(f"unknown video id(s): {sorted(set(ids) - {i for i, _ in out})}. "
            f"Available: {have}", code="not_found")
    return out


def clip_err(text: str | None, head: int = 300, tail: int = 600) -> str:
    """Keep both the opening error line and final traceback frame when truncating long subprocess stderr."""
    s = (text or "").strip()
    if len(s) <= head + tail + 20:
        return s
    return f"{s[:head]}\n...[truncated]...\n{s[-tail:]}"


def env_timeout(name: str, default: float | None) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else None
    except ValueError:
        return default


def run_guarded(
    cmd: list[str],
    *,
    stdin: str | None = None,
    timeout: float | None = None,
    env: dict | None = None,
    cwd: Path | None = None,
    capture: bool = True,
    capture_stderr: bool | None = None,
    kill_grace: float = 2.0,
) -> subprocess.CompletedProcess:
    """Run a non-interactive subprocess in its own process group so timeouts/interrupts reap child browsers cleanly."""
    cap_err = capture if capture_stderr is None else capture_stderr
    p = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin is not None else None,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if cap_err else None,
        text=True,
        env=env,
        cwd=cwd,
        start_new_session=True,
    )
    try:
        so, se = p.communicate(input=stdin, timeout=timeout)
        return subprocess.CompletedProcess(cmd, p.returncode, so or "", se or "")
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            so, se = p.communicate(timeout=kill_grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                so, se = p.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                so, se = "", ""
        raise subprocess.TimeoutExpired(cmd, timeout or 0, output=so, stderr=se) from exc
    except BaseException:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            p.wait(timeout=kill_grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        raise
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def run_cli(args: list[str], stdin: str = "") -> str:
    """Run src/cli.ts (validate / schema / describe) with tsx; returns stdout."""
    env = tool_env()
    ensure_deps(env)
    cmd = [str(SKILL / "node_modules/.bin/tsx"), str(SKILL / "src/cli.ts"), *args]
    timeout = env_timeout("EXPLAINER_CLI_TIMEOUT", 120.0)
    try:
        r = run_guarded(cmd, stdin=stdin, timeout=timeout, env=env, cwd=SKILL, capture=True)
    except subprocess.TimeoutExpired:
        die(f"cli.ts {args[0]} timed out after {timeout:.0f}s", code="internal")
    if r.returncode != 0:
        die(f"cli.ts {args[0]} failed: {clip_err(r.stderr)}", code="internal")
    return r.stdout
