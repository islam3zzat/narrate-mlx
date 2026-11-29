"""Pure policy for the narrate MCP server: what a tool call may ask for, and the exact argv/env a job runs with.

No I/O, no clock, no process state: everything is a function of its arguments, so it is table-testable.
Tool input is limited to text, a voice from the speak skill's allowlist and a speed. It never carries a path,
an environment variable, an argv fragment, a model, a tool location or a timeout; those are decided here.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any, Mapping, Sequence

JOB_ID_RE = r"^j_[0-9a-f]{16}$"
_JOB_ID = re.compile(JOB_ID_RE)

MAX_TEXT_CHARS = 8000
MAX_TEXT_BYTES = 32 * 1024
DEFAULT_VOICE = "af_heart"  # same default as skills/speak/speak.py LANGS["en"]
DEFAULT_SPEED = 1.0
SPEED_MIN = 0.5  # mirrors skills/speak/speak.py SPEED_MIN/SPEED_MAX (a test parses speak.py to catch drift)
SPEED_MAX = 2.0
MODEL = "kokoro"  # derived from lang, never an input
LANGS = ("en",)
MAX_WAIT_S = 25
MAX_LIST = 50

# Codes this server emits that skills/explainer-video/events.py ERROR_CODES does not define.
SERVER_CODES = {
    "invalid_params": "The tool input failed validation.",
    "queue_full": "This server already has the maximum number of queued and running jobs.",
    "not_cancellable": "The job has already finished, or was started by a server too old to be stopped from here.",
    "timeout": "The job ran past its wall-clock limit and was killed.",
    "server_restarted": "The server that owned the job exited before it finished.",
    "project_exists": "A project with that name already exists.",
    "project_busy": "An explainer job (audio, render, all, review, verify or still) is queued or running on this project, so it cannot be changed or get a second job now.",
    "conflict": "The file changed since it was read (expected_sha256 does not match), or the project is busy.",
    "too_large": "The input or the tool output is over a size limit.",
    "confirmation_unavailable": "The change needs a human confirmation and this client cannot ask for one.",
    "declined": "The human declined, cancelled or did not answer the confirmation.",
}
# Codes shared with events.ERROR_CODES (same names, same meaning).
# not_found is shared too: events.py already defines it ("a named ... does not exist"); here it means an unknown job id.
SHARED_CODES = ("usage", "tts_failed", "render_failed", "not_ready", "lock_unusable", "tool_missing", "interrupted",
                "internal", "not_found", "script_invalid", "workdir_invalid", "verify_failed")
# What the project tools pass through from the CLI's typed `error` event (events.ERROR_CODES); anything else becomes `internal`.
CLI_PASSTHROUGH = ("usage", "workdir_invalid", "script_invalid", "not_found", "tool_missing", "interrupted", "internal")
# What long-running explainer jobs (audio, render, ...) also pass through from the CLI's `error` event.
JOB_CLI_PASSTHROUGH = CLI_PASSTHROUGH + ("tts_failed", "render_failed", "not_ready", "verify_failed")

# The only environment variables a child inherits from the server (plus LC_*).
ENV_ALLOW = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "HF_HOME", "HF_HUB_CACHE", "HF_HUB_OFFLINE", "UV_CACHE_DIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    # explainer-video settings the owner may have put in the server's own environment (never from tool input)
    "NARRATE_FEATURES", "EXPLAINER_PRONOUNCE_FILE", "EXPLAINER_BROWSER", "EXPLAINER_USER_VISUALS_DIR",
    # corporate proxies (model download, uv): the server's own environment is trusted, tool input never reaches it
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "no_proxy", "all_proxy",
)
# Desktop clients start servers with a minimal PATH; uv usually lives in one of these.
EXTRA_PATH = ("{home}/.local/bin", "/opt/homebrew/bin")


def is_job_id(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 18 and _JOB_ID.match(value) is not None


class PolicyError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SpeakParams:
    text: str
    voice: str
    speed: float
    lang: str = "en"

    def public(self) -> dict:
        """What the job record stores: never the text itself (it lives in input.txt), only its length."""
        return {"voice": self.voice, "speed": self.speed, "lang": self.lang, "chars": len(self.text)}


def validate_speak(params: Any, voices: Sequence[str]) -> SpeakParams | PolicyError:
    """Check the `params` object of a speak job_start. Returns the parsed value or a PolicyError (never raises)."""
    bad = lambda msg: PolicyError("invalid_params", msg)  # noqa: E731
    if not isinstance(params, Mapping):
        return bad("params must be an object")
    extra = sorted(str(k) for k in params if k not in ("text", "voice", "speed", "lang"))
    if extra:
        return bad(f"unknown params: {', '.join(extra)[:80]}")
    text = params.get("text")
    if not isinstance(text, str):
        return bad("params.text is required and must be a string")
    if not 1 <= len(text) <= MAX_TEXT_CHARS:
        return bad(f"params.text must be 1..{MAX_TEXT_CHARS} characters (got {len(text)})")
    if "\x00" in text:
        return bad("params.text must not contain NUL")
    try:
        nbytes = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return bad("params.text is not valid Unicode text")
    if nbytes > MAX_TEXT_BYTES:
        return bad(f"params.text must be at most {MAX_TEXT_BYTES} bytes of UTF-8 (got {nbytes})")
    lang = params.get("lang", "en")
    if lang not in LANGS:
        return bad("params.lang must be \"en\" (only English is supported)")
    voice = params.get("voice", DEFAULT_VOICE)
    if not isinstance(voice, str) or voice not in voices:
        return bad("params.voice is not one of the English voices (skills/speak/voices.json)")
    speed = params.get("speed", DEFAULT_SPEED)
    if isinstance(speed, bool) or not isinstance(speed, (int, float)) or not math.isfinite(speed):
        return bad("params.speed must be a finite number")
    if not SPEED_MIN <= speed <= SPEED_MAX:
        return bad(f"params.speed must be between {SPEED_MIN} and {SPEED_MAX}")
    return SpeakParams(text=text, voice=voice, speed=float(speed), lang=lang)


def speak_argv(uv: str, speak_dir: PurePath, job_dir: PurePath, p: SpeakParams) -> list[str]:
    """The one place a speak command line is built. The text goes through stdin (a positional argument would be a file path)."""
    return [
        uv, "run", "--no-sync", "--project", str(speak_dir),
        "python", str(speak_dir / "speak.py"),
        "--model", MODEL, "--voice", p.voice, f"--speed={p.speed!r}",
        "--out", str(job_dir / "out.wav"),
    ]


def child_env(parent: Mapping[str, str], lock_dir: PurePath, job_dir: PurePath) -> dict[str, str]:
    """Allowlisted environment for a job's child. Everything else (NARRATE_LOCK_HELD, NARRATE_EVENTS*, PYTHON*, VIRTUAL_ENV, ...) is dropped."""
    env = {k: parent[k] for k in ENV_ALLOW if k in parent}
    env.update({k: v for k, v in parent.items() if k.startswith("LC_")})
    home = env.get("HOME", "")
    have = [p for p in env.get("PATH", "").split(":") if p]
    for tmpl in EXTRA_PATH:
        if "{home}" in tmpl and not home:
            continue
        extra = tmpl.format(home=home)
        if extra not in have:
            have.append(extra)
    env["PATH"] = ":".join(have)
    env["TMPDIR"] = str(job_dir / "tmp")
    env["NARRATE_LOCK_DIR"] = str(lock_dir)
    return env


# ---- project tools: names, ids, words, argv ----

PROJECT_NAME_RE = r"^[a-z0-9][a-z0-9-]{0,47}$"
SCRIPT_ID_RE = r"^[a-z0-9][a-z0-9_-]{0,63}$"   # mirrors skills/explainer-video/env.py SCRIPT_ID_RE (a test parses it)
SCENE_ID_RE = r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$"
STYLE_NAME_RE = r"^[a-z0-9][a-z0-9_-]{0,63}$"
VISUAL_TYPE_RE = r"^[a-z0-9][a-z0-9-]{0,39}$"
WORD_RE = r"^[A-Za-z0-9][A-Za-z0-9.+'-]{0,39}$"
SPOKEN_RE = r"^[A-Za-z0-9 .,'-]{1,80}$"
# fullmatch on the pattern body: `$` would also accept a trailing newline
_FULL = {k: re.compile(v[1:-1]) for k, v in dict(project=PROJECT_NAME_RE, script=SCRIPT_ID_RE, scene=SCENE_ID_RE,
                                                   style=STYLE_NAME_RE, visual=VISUAL_TYPE_RE, word=WORD_RE,
                                                   spoken=SPOKEN_RE).items()}
EXPLAINER_JOB_KINDS = ("audio", "render", "all", "review", "verify", "still")
JOB_KINDS = ("speak",) + EXPLAINER_JOB_KINDS
EXPLAINER_MODELS = ("kokoro", "qwen3", "silma")
QWEN3_VOICES = ("Ryan", "Aiden")
MAX_STILL_FRAME = 360_000
EMBED_PNG_MAX_BYTES = 1_000_000
MAX_SCRIPT_IDS = 50
MAX_SCRIPT_BYTES = 256 * 1024          # serialized script_write payload
MAX_JSON_DEPTH = 32
MAX_TRANSCRIPT_BYTES = 1_000_000
MAX_TRANSCRIPT_OUT_BYTES = 200_000
MAX_RESOURCE_TEXT_BYTES = 1_000_000
MAX_RESOURCE_PNG_BYTES = 5 * 1024 * 1024
RESOURCE_AREAS = ("scripts", "transcripts", "ledger", "source", "report", "review")
# Common English words: a global pronunciation entry for one of these would change every project's narration. Refused
# even after confirmation (a project-scoped entry is fine).
COMMON_WORDS = frozenset(w.lower() for w in (
    "the and of to a in is it you that he was for on are with as I his they be at one have this from or had by but not what all were we "
    "when your can said there use an each which she do how their if will up other about out many then them these so some her would make "
    "like him into time has look two more go see no way could my than been who its now find did get come made may am has does").split())
assert {"the", "and", "of", "to", "a", "in", "is", "it", "you", "that", "he", "was", "for", "on", "are", "with", "as", "i", "his", "they",
        "be", "at", "one", "have", "this", "from"} <= COMMON_WORDS


def _fullmatch(kind: str, value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 100 and _FULL[kind].fullmatch(value) is not None


def is_project_name(value: Any) -> bool:
    return _fullmatch("project", value)


def is_script_id(value: Any) -> bool:
    return _fullmatch("script", value)


def is_scene_id(value: Any) -> bool:
    return _fullmatch("scene", value)


def is_style_name(value: Any) -> bool:
    return _fullmatch("style", value)


def is_visual_type(value: Any) -> bool:
    return _fullmatch("visual", value)


def validate_word(value: Any) -> str | None:
    """None when `value` is an acceptable word to remap (letters/digits/.+'-, at least one letter), else a short reason."""
    if not _fullmatch("word", value):
        return "word must be 1..40 characters: ASCII letters, digits and . + ' -, starting with a letter or digit"
    if not any(c.isalpha() for c in value):
        return "word must contain at least one letter"
    return None


def validate_spoken(value: Any) -> str | None:
    if not _fullmatch("spoken", value):
        return "spoken must be 1..80 characters: ASCII letters, digits, spaces and . , ' -"
    if not value.strip():
        return "spoken must not be blank"
    return None


def is_common_word(word: str) -> bool:
    return word.lower() in COMMON_WORDS


def explainer_argv(python: str, skill: PurePath, cmd: str, *opts: str, positionals: Sequence[str] = (), events_file: str | None = None) -> list[str]:
    """The one place an explainer.py command line is built: `python explainer.py CMD [--events-file F] OPTS... [-- POSITIONALS...]`.
    Options are server-built literals; everything that came from input is a positional after `--` (never read as a flag)."""
    argv = [python, str(skill / "explainer.py"), cmd]
    if events_file is not None:
        argv += ["--events-file", events_file]
    argv += list(opts)
    if positionals:
        argv += ["--", *positionals]
    return argv


def map_cli_code(code: str | None) -> str:
    return code if code in CLI_PASSTHROUGH else "internal"


def map_job_cli_code(code: str | None) -> str:
    return code if code in JOB_CLI_PASSTHROUGH else "internal"


def parse_resource_target(area: Any, name: Any = None) -> tuple[tuple[str, ...], str, str] | None:
    """Resolve an allowlisted project resource `(area, name)` to `(relative_parts, canonical_name, mime_type)` or None."""
    if area not in RESOURCE_AREAS:
        return None
    if name is not None and (not isinstance(name, str) or not name or "\x00" in name):
        return None
    if area == "scripts":
        stem = name[:-5] if isinstance(name, str) and name.endswith(".json") else name
        if not is_script_id(stem):
            return None
        return ("scripts", f"{stem}.json"), f"{stem}.json", "application/json"
    if area == "transcripts":
        stem = name[:-3] if isinstance(name, str) and name.endswith(".md") else name
        if not is_script_id(stem):
            return None
        return ("transcripts", f"{stem}.md"), f"{stem}.md", "text/markdown"
    if area == "review":
        stem = name[:-4] if isinstance(name, str) and name.endswith(".png") else name
        if not is_script_id(stem):
            return None
        return ("out", "review", f"{stem}.png"), f"{stem}.png", "image/png"
    fixed = {
        "ledger": (("ledger.json",), "ledger.json", "application/json", ("ledger", "ledger.json")),
        "source": (("source.txt",), "source.txt", "text/plain", ("source", "source.txt")),
        "report": (("report.md",), "report.md", "text/markdown", ("report", "report.md")),
    }[area]
    if name is not None and name not in fixed[3]:
        return None
    return fixed[0], fixed[1], fixed[2]


# ---- explainer-video job params & argv ----

_EXPLAINER_FIELDS: dict[str, tuple[str, ...]] = {
    "audio": ("project", "ids", "model", "voice", "speed", "strict"),
    "render": ("project", "ids", "draft"),
    "all": ("project", "ids", "model", "voice", "speed", "strict", "draft"),
    "review": ("project", "id"),
    "verify": ("project", "id"),
    "still": ("project", "id", "scene", "frame"),
}


@dataclass(frozen=True)
class ExplainerJobParams:
    kind: str
    project: str
    ids: tuple[str, ...] = ()
    video: str | None = None
    model: str | None = None
    voice: str | None = None
    speed: float | None = None
    strict: bool = False
    draft: bool = False
    scene: str | None = None
    frame: int | None = None

    def public(self) -> dict[str, Any]:
        out: dict[str, Any] = {"project": self.project}
        if self.ids:
            out["ids"] = list(self.ids)
        if self.video is not None:
            out["id"] = self.video
        if self.model is not None:
            out["model"] = self.model
        if self.voice is not None:
            out["voice"] = self.voice
        if self.speed is not None:
            out["speed"] = self.speed
        if self.strict:
            out["strict"] = True
        if self.draft:
            out["draft"] = True
        if self.scene is not None:
            out["scene"] = self.scene
        if self.frame is not None:
            out["frame"] = self.frame
        return out


def validate_explainer_job(kind: Any, params: Any, voices: Sequence[str]) -> ExplainerJobParams | PolicyError:
    """Validate an explainer-video job (`audio`, `render`, `all`, `review`, `verify`, `still`). Never raises."""
    bad = lambda msg: PolicyError("invalid_params", msg)  # noqa: E731
    if kind not in EXPLAINER_JOB_KINDS:
        return bad(f"unknown job kind: {kind!r}")
    if not isinstance(params, Mapping):
        return bad("params must be an object")
    allowed = _EXPLAINER_FIELDS[kind]
    extra = sorted(str(k) for k in params if k not in allowed)
    if extra:
        return bad(f"unknown params for {kind}: {', '.join(extra)[:80]}")

    project = params.get("project")
    if not is_project_name(project):
        return bad("params.project must be a valid project name")

    video: str | None = None
    ids: tuple[str, ...] = ()
    if kind in ("review", "verify", "still"):
        raw_id = params.get("id")
        if not is_script_id(raw_id):
            return bad("params.id must be a valid video id")
        video = raw_id
    else:
        raw_ids = params.get("ids")
        if raw_ids is not None:
            if not isinstance(raw_ids, list) or len(raw_ids) > MAX_SCRIPT_IDS or not all(is_script_id(x) for x in raw_ids):
                return bad(f"params.ids must be a list of up to {MAX_SCRIPT_IDS} valid video ids")
            ids = tuple(raw_ids)

    model: str | None = None
    voice: str | None = None
    speed: float | None = None
    strict = False
    if kind in ("audio", "all"):
        raw_model = params.get("model")
        if raw_model is not None:
            if not isinstance(raw_model, str) or raw_model not in EXPLAINER_MODELS:
                return bad(f"params.model must be one of {', '.join(EXPLAINER_MODELS)}")
            model = raw_model
        raw_voice = params.get("voice")
        if raw_voice is not None:
            if model == "silma":
                allowed_voices = {"default"}
            elif model == "qwen3":
                allowed_voices = set(QWEN3_VOICES)
            elif model == "kokoro":
                allowed_voices = set(voices)
            else:
                if isinstance(raw_voice, str) and raw_voice in QWEN3_VOICES:
                    return bad(f"params.voice {raw_voice!r} requires params.model='qwen3'")
                allowed_voices = set(voices) | {"default"}
            if not isinstance(raw_voice, str) or raw_voice not in allowed_voices:
                return bad("params.voice is not in the voice allowlist for this model")
            voice = raw_voice
        raw_speed = params.get("speed")
        if raw_speed is not None:
            if isinstance(raw_speed, bool) or not isinstance(raw_speed, (int, float)) or not math.isfinite(raw_speed):
                return bad("params.speed must be a finite number")
            if not SPEED_MIN <= raw_speed <= SPEED_MAX:
                return bad(f"params.speed must be between {SPEED_MIN} and {SPEED_MAX}")
            speed = float(raw_speed)
        raw_strict = params.get("strict", False)
        if not isinstance(raw_strict, bool):
            return bad("params.strict must be a boolean")
        strict = raw_strict

    draft = False
    if kind in ("render", "all"):
        raw_draft = params.get("draft", False)
        if not isinstance(raw_draft, bool):
            return bad("params.draft must be a boolean")
        draft = raw_draft

    scene: str | None = None
    frame: int | None = None
    if kind == "still":
        raw_scene = params.get("scene")
        raw_frame = params.get("frame")
        if raw_scene is not None and raw_frame is not None:
            return bad("params.scene and params.frame cannot both be set")
        if raw_scene is not None:
            if not is_scene_id(raw_scene):
                return bad("params.scene must be a valid scene id")
            scene = raw_scene
        if raw_frame is not None:
            if isinstance(raw_frame, bool) or not isinstance(raw_frame, int) or not 0 <= raw_frame <= MAX_STILL_FRAME:
                return bad(f"params.frame must be an integer 0..{MAX_STILL_FRAME}")
            frame = raw_frame

    return ExplainerJobParams(kind=kind, project=project, ids=ids, video=video, model=model, voice=voice,
                              speed=speed, strict=strict, draft=draft, scene=scene, frame=frame)


def explainer_job_argv(
    python: str,
    skill: PurePath,
    workdir: PurePath,
    p: ExplainerJobParams,
    *,
    events_file: str | None = None,
) -> list[str]:
    opts: list[str] = []
    if p.kind in ("audio", "all"):
        if p.strict:
            opts.append("--strict")
        if p.model is not None:
            opts += ["--model", p.model]
        if p.voice is not None:
            opts += ["--voice", p.voice]
        if p.speed is not None:
            opts.append(f"--speed={p.speed!r}")
    if p.kind in ("render", "all") and p.draft:
        opts.append("--draft")
    if p.kind == "still":
        if p.scene is not None:
            opts += ["--scene", p.scene]
        if p.frame is not None:
            opts += ["--frame", str(p.frame)]
    positionals = (str(workdir), p.video) if p.video is not None else (str(workdir), *p.ids)
    return explainer_argv(python, skill, p.kind, *opts, positionals=positionals, events_file=events_file)
