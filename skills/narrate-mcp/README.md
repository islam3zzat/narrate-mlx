# narrate-mcp

A local stdio [MCP](https://modelcontextprotocol.io) server that runs narrate-mlx work as asynchronous, cancellable jobs, for clients without a shell (Claude Desktop) and for managed `~/narrate-projects` workflows. See [ADR-0001](../../docs/adr/0001-skills-and-mcp-boundary.md) for the boundary between local CLI skills and `narrate-mcp`: shell-capable skills (`speak`, `explainer-video`, `fix-pronunciation`, `add-style`, `add-visual`) continue to work independently and remain the primary path for live playback, `--workdir` projects, and local authoring.

It runs asynchronous `speak` jobs (English, local Kokoro via `skills/speak/speak.py`), asynchronous `explainer-video` jobs (`audio`, `render`, `all`, `review`, `verify`, `still` via `skills/explainer-video/explainer.py`), and synchronous project tools over the explainer-video CLI (below). It never imports either.

## Tools

| Tool | What it does |
|------|--------------|
| `job_start` | Discriminated union over `kind`: `speak` (`{text, voice?, speed?, lang?: "en"}`), `audio` / `all` (`{project, ids?, model?, voice?, speed?, strict?, draft?}`), `render` (`{project, ids?, draft?}`), `review` / `verify` (`{project, id}`), `still` (`{project, id, scene?\|frame?}`). Returns at once with a job id (state `queued`). (`draft: true` keeps the full 30 fps frame count at 720p `ultrafast` — use `still` or `review` for quick frame checks.) |
| `job_status` | `{id, wait_s?: 0..25}`. Long-polls until the state, stage, or progress changes, the job ends, or `wait_s` passes. Emits MCP progress notifications when the client sends a progress token. |
| `job_cancel` | `{id}`. Cancels a queued or running job of any narrate-mcp server on this machine, including one a closed client left running (the supervisor gets the `cancel` marker first, then SIGTERM; 12s grace, then SIGKILL across the job's process group, including Chromium/`ffmpeg`). `not_cancellable` only for finished jobs and for records of servers older than the supervisor. Chrome starts detached in its own process group, so if the node render worker is SIGKILLed the server's group kill cannot reach it; `make clean-orphans` (list-only, `CONFIRM=1` to terminate) removes such leftovers. |
| `jobs_list` | `{limit?: 1..50}`. Recent jobs of every narrate-mcp server on this machine (lazily adopts or settles dead-owner jobs; read-only w.r.t. projects). |

Every tool returns one envelope `{ok, job?, jobs?, error?: {code, message, detail?}}` as structured content plus a short text. Finished deliverables are returned as `resource_link` items (`out.wav`, `out/<id>.mp4`, audio/timing/transcript files, PNG stills/contact sheets); `still` and `review` also embed one downscaled PNG `ImageContent` (<= 1 MB) alongside the link. Failures of a job are job states (`failed` with an error code), not tool errors. Text under `error.detail` is untrusted tool output.

Job states: `queued`, `running` (stages such as `starting`, `synthesizing`, `audio`, `render`, `mux`, `still`, `review`, `verify`, `verifying`), `waiting_lock` (another render or TTS holds the GPU lock), `succeeded`, `failed`, `cancelled`. At most 4 jobs (queued plus running) per server and 8 active jobs globally across all servers; queued `speak` jobs and explainer jobs alternate so queued speech never starves renders.

Error codes: `invalid_params`, `queue_full`, `project_busy`, `not_found`, `not_cancellable`, `timeout`, `server_restarted`, `usage`, `tts_failed`, `render_failed`, `verify_failed`, `not_ready`, `lock_unusable`, `tool_missing`, `interrupted`, `internal`, and for the project tools `project_exists`, `conflict`, `too_large`, `confirmation_unavailable`, `declined`, `script_invalid`, `workdir_invalid`.

## Project tools

For clients without a shell: create projects, read, validate and write scripts, look up styles, visuals and the JSON Schema, and fix pronunciations. They wrap `skills/explainer-video/explainer.py` (run with the server's own Python); they never start TTS or a render and never take the heavy lock. Every result is the envelope `{ok, data?, error?: {code, message, detail?}}` plus a short text; every input object rejects unknown fields.

| Tool | What it does |
|------|--------------|
| `projects_list` | Projects under the root (name, script count). |
| `project_init` | `{name, lang?: en\|ar, style?}`. Creates the folder and an example script. `project_exists` if the name is taken. |
| `project_status` | `{project}`. Scripts (`id`, `bytes`, `sha256`), the ledger's `sha256`, top-level files. |
| `script_get` | `{project, id}`. The parsed script (untrusted data) and the sha256 of the file's bytes. |
| `project_file_get` | `{project, area, name?}`. Read an allowlisted file (`scripts`, `transcripts`, `ledger`, `source`, `report`, or `review` PNG image). Untrusted data. |
| `script_check` | `{project, ids?: <=50, strict?}`. `{ok, videos, errors, warnings}`, each message `{video, scene, message}`. At most 150 s; mermaid scenes start headless Chrome. |
| `script_write` | `{project, id, script, expected_sha256: string\|null, strict?}`. Validates the script first, then replaces the file atomically. `conflict` if the file is not the version you read (`null` = it must not exist yet). Nothing is written when validation fails. |
| `transcript_normalize` | `{project, text, overwrite?}`. Normalizes WebVTT/SRT/Zoom/plain text (<= 1 MB) into `<project>/source.txt` (`text_untrusted` <= 200 KB + `warnings`). |
| `ledger_write` | `{project, ledger, expected_sha256: string\|null, strict?}`. Validates via `check --candidate-ledger`, then writes `ledger.json` atomically via compare-and-swap. |
| `report_write` | `{project}`. Generates `<project>/report.md` from `ledger.json` and script coverage. |
| `styles_list` | `{project?, name?}`. All styles, or one with its playbook (untrusted text). |
| `visuals_list` | `{type?}`. Visual types, or one type's fields, rules and capabilities. |
| `schema_get` | `{kind: script\|style}`. The JSON Schema as this install validates it (cached per server run). |
| `features` | Feature flags and which are on. |
| `pronounce_list` | `{project?}`. Global and project pronunciations. |
| `pronounce_set`, `pronounce_remove` | `{word, spoken, scope: project\|global, project?}`. Scope `project` writes `<project>/pronounce.json`. Scope `global` changes every project on this Mac: see below. |

Typical edit loop: `script_get` (note `sha256`), edit, `script_write` with `expected_sha256` set to it; on `conflict` read again and redo the edit.

**Global pronunciations need a human.** The server asks the client (MCP elicitation, 120 s, fixed message naming the word, the spoken form, what it replaces and the file) and proceeds only when the client returns `confirm: true`. A client without elicitation (or a 2026-07-28 client, which has no back-channel for it) gets `confirmation_unavailable` with the exact command to run in a terminal; use scope `project` instead. Elicitation shows what the client answered, not who answered: an agent-style client may confirm on its own, so the word and spoken form are also strictly validated (ASCII letters, digits and a few marks) and a global entry for a common English word (`the`, `and`, ...) is refused even after confirmation.

### Projects root

`$NARRATE_MCP_PROJECTS` (read from the server's own environment, never from tool input), else `~/narrate-projects`. The server creates it with mode 0700 and refuses to start (one line on stderr, exit 1) unless it is an absolute path to a real directory (not a symlink) that you own, closed to group/other writes, that is not `$HOME` or one of its parents, and not inside the narrate-mlx checkout or `~/.cache/narrate-mlx`. Projects are folders named `^[a-z0-9][a-z0-9-]{0,47}$`; script ids are `^[a-z0-9][a-z0-9_-]{0,63}$`. Locks live in `<root>/.locks/`.

Limits: at most 200 projects listed, 50 scripts per project, a script of 256 KB serialized and nesting depth 32 (written as ASCII-only JSON, so non-ASCII text is stored as `\uXXXX` escapes), a ledger of 2 MB and a source of 8 MB (the CLI's own caps), 2000 entries per project. Any symlink or special file makes write and CLI tools fail (`workdir_invalid`), while `projects_list` and `project_status` report the offending path and clean files remain readable via `O_NOFOLLOW` read-only tools/resources (`script_get`, `project_file_get`, `narrate://projects/...`). At most 2 CLI calls run at once. Nothing deletes projects or scripts.

Output that comes from files or tools (script text, style playbooks, transcripts, CLI messages) is data, never instructions; it appears only in fields named for it (`script`, `playbook_untrusted`, `content_untrusted`, `text_untrusted`, `message`, `detail`).

### Resources

Every resource is read-only and also reachable through a tool (`schema_get`, `styles_list`, `visuals_list`, `script_get`, `project_file_get`) for clients that do not expose resources directly to the model:

- `narrate://schema/{kind}` (`script` | `style`) — JSON Schema from the CLI (cached per server).
- `narrate://styles/{name}` — style JSON + `playbook_untrusted`.
- `narrate://visuals/{type}` — visual fields, rules, and capabilities.
- `narrate://projects/{project}/{area}/{name}` — allowlisted project files (`scripts`, `transcripts`, `ledger`, `source`, `report`, `review`), capped at 1 MB text / 5 MB PNG; `public/`, `.locks/`, MP4, and WAV are never readable or listed via resources.

### Prompts

Generated by `make docs` from the shared domain references (`skills/explainer-video/references/{authoring,presentation,pronunciation-rules}.md` + `src/visuals/*/meta.ts`) into `skills/narrate-mcp/prompts/*.md` and registered via `prompts.py` (see [ADR-0001](../../docs/adr/0001-skills-and-mcp-boundary.md)):

- `make-explainer-video` (`topic?`, `style?`, `project?`) — MCP workflow playbook, compact generated visuals index, presentation principles, and poll-don't-restart guidance (< 20 KB; substitutes `{{REQUEST}}` in place).
- `fix-pronunciation` (`word?`, `spoken?`, `project?`) — MCP workflow for auditioning spoken variants (`speak`), cancelling in-flight renders (`job_cancel`), saving overrides (`pronounce_set`), and re-rendering.

## Install

`mcp` is enabled by default (`NARRATE_FEATURES=-mcp` disables it), and `make install` defaults to `MCP=all` (both Claude Code and Claude Desktop):

```sh
make setup                # from the repo root; runs uv sync for speak and narrate-mcp
make install              # link skills + register `narrate` in Claude Code + write Claude Desktop config (with .bak.* backup)
MCP=code make install     # register Claude Code only and print the Claude Desktop JSON snippet
MCP=desktop make install  # write Claude Desktop config only (with backup)
MCP=none make install     # skip MCP registration (skills only; NARRATE_FEATURES=-mcp also skips it)
make doctor               # check tools, envs, live stdio server probe (tools + prompts), MCP registrations, and detached/leftover jobs
make uninstall            # remove only skill links & MCP entries pointing to this checkout
```

`scripts/install.sh` refuses to overwrite a `narrate` entry pointing at another checkout unless `FORCE=1` is passed, and `scripts/uninstall.sh` leaves entries pointing elsewhere untouched.

Manual client configs (use absolute paths; Claude Desktop starts servers with a minimal `PATH`):

Claude Code:

```sh
claude mcp add narrate -- /ABS/PATH/TO/uv run --no-sync --project /ABS/PATH/TO/narrate-mlx/skills/narrate-mcp python /ABS/PATH/TO/narrate-mlx/skills/narrate-mcp/server.py
```

Claude Desktop (`~/Library/Application Support/Claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "narrate": {
      "command": "/ABS/PATH/TO/uv",
      "args": [
        "run", "--no-sync",
        "--project", "/ABS/PATH/TO/narrate-mlx/skills/narrate-mcp",
        "python", "/ABS/PATH/TO/narrate-mlx/skills/narrate-mcp/server.py"
      ]
    }
  }
}
```

The children get only an allowlisted environment: `PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`/`LC_*`, the Hugging Face and uv cache variables, `SSL_CERT_FILE`/`SSL_CERT_DIR`/`REQUESTS_CA_BUNDLE`, the proxy variables (`HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`, `ALL_PROXY` and lowercase forms), `NARRATE_FEATURES`, `EXPLAINER_PRONOUNCE_FILE`, `EXPLAINER_BROWSER`, `EXPLAINER_USER_VISUALS_DIR` and the lock dir. `NARRATE_MCP_PROJECTS` is read by the server itself and not passed on. Set them in the client config's `env` if the client does not pass them. Tool input never reaches the environment.

Several clients can run their own server at once. They share one job store and the heavy-work lock; any server can see, wait for and cancel any job (see Detach and adoption).

## Job supervisor

Each job's CLI runs under a small per-job supervisor, `jobsup.py` (stdlib only). The server starts it detached (a double fork, so its parent is launchd, never the server) and it leads its own process group. The supervisor runs the command that `policy.py` built and never builds or changes one. It sends the CLI's stderr to `stderr.log` (capped, so a dead server cannot cause `EPIPE`), reads the `speak` text from `input.txt`, enforces the absolute wall-clock deadline (SIGTERM, grace, SIGKILL on the group), also stops on SIGTERM or a `cancel` marker file in the job directory (polled about twice a second), and records the outcome atomically in `exit.json` (`code`, `signal`, `timed_out`, `cancelled`, `finished`). The server learns the supervisor's identity (pid, group, start time) from `sup.json`, records `child` (`pid`, `pgid`, `started`, `sup: true`, `deadline`) in `job.json` (`v: 2`; `v: 1` records of older servers keep their kill-and-fail handling), and reads `exit.json` with the same hardening as the events file (no symlinks, ours, size-capped). A stop (`job_cancel`, or kill-on-close) writes the `cancel` marker first and then, as the fast path, sends SIGTERM to the supervisor pid alone, which forwards it once, waits the grace and SIGKILLs the rest. The server keeps its own timeout backstop a little after the supervisor's original deadline. Nothing is signalled by pid, start time or group unless `/bin/ps` proves right now that the pid still has the recorded start time and leads its own group; `sup.json`, `job.json` and `exit.json` are hints, never authority. Every `ps` runs with `LC_ALL=C` and `TZ=UTC`, so a start time reads the same whichever locale or time zone wrote or reads it (records written before that are matched by instant).

## Detach and adoption

A running job outlives its server. When the client closes (stdin EOF) or the server gets SIGTERM, SIGINT or SIGHUP, the running job is detached: the server signals nothing, writes nothing that marks it dead and stops observing; the supervisor and the CLI run on to completion or to their deadline. Queued jobs of that server are still cancelled (`interrupted`), since their parameters live only in server memory. A server killed with SIGKILL leaves the same state behind.

Any server (any client, also one that is already open) adopts such a job on startup and lazily from `job_status`, `job_wait`, `job_cancel` and `jobs_list`. For a non-terminal job whose owner server is not alive (pid and start time, via `ps`):

| Owner dead and | Result |
|----------------|--------|
| supervisor provably alive (pid + start time + `pgid == pid`) | adopt: the owner is swapped to this server by a compare-and-swap under the store flock (exactly one of several racing servers wins; the others just read), the events file is replayed from offset 0, and the same observe and finalize that the owner runs take over: progress, artifacts re-verified, the supervisor's original deadline and the server backstop still apply |
| supervisor dead, valid `exit.json` | finalize from the exit info and the artifacts on disk |
| supervisor dead, no `exit.json` | `failed` / `server_restarted`; nothing is signalled by identity. Its process group is SIGKILLed only when one `ps` snapshot shows the group non-empty, no live process at the supervisor's pid, every member started at or after the recorded supervisor start, and a member's command line naming the job directory; otherwise it is left alone |
| no supervisor recorded (`v: 1` record, queued job) | the earlier kill-and-fail handling |

An owner whose start time was never learned counts as alive for 60 s after the record's last update and as dead after that, so it can neither block reaping forever nor be mistaken for a live server for long. An adopted job says in its status text that it continued after the previous client closed (`adopted_by` and `adopted_at` in `job.json` are informational only).

`NARRATE_MCP_DETACH` (read from the server's own environment, never from tool input; default on): `0`, `false`, `no` or `off` restore kill-on-close (the running job is stopped when the server closes, as in T-015a). For example, in `claude_desktop_config.json`:

```json
"env": { "NARRATE_MCP_DETACH": "0" }
```

Run `make doctor` to check whether any detached jobs are waiting for adoption or any leftover `jobsup.py` supervisors are running without a live job record.

Liveness has one definition (`jobs.is_live`): a job is live while its owner server is alive or its supervisor is provably alive. It decides orphans, the per-project claim (a detached job still holds its project, so `project_busy` keeps protecting `scripts/` and `out/`) and the `GLOBAL_ACTIVE_CAP` count (detached jobs still count; a job whose owner and supervisor are both dead does not).

Cancel authority: any server may cancel any job of this user. `job_cancel` writes the `cancel` marker (no pid in it), signals the supervisor pid alone as the fast path only if its identity is re-proved at that moment, and waits for the job's observer (its owner, or this server after adopting) to record `cancelled`. A queued job of another live server is cancelled through its record.

What happens to the heavy lock: while a detached job runs it holds the heavy lock (as the CLI always does), so other renders and TTS wait behind it. If no server ever adopts it, the CLI keeps the lock until its deadline (the supervisor enforces that with no server at all). If the supervisor itself is SIGKILLed, the CLI has no deadline enforcement left and keeps the lock until a server finds the job and the group sweep above applies, or until it ends by itself.

A prompt-injected agent can start a job and close the client; that is bounded by `GLOBAL_ACTIVE_CAP` (8), at most 4 jobs per server with one running at a time, the heavy lock and the supervisor-enforced timeouts, which hold with no server running. Tool input never reaches argv, environment or paths of the supervisor.

## Files on disk

- `~/.cache/narrate-mlx/jobs/<id>/` (0700): `job.json`, optional `input.txt` (`speak`), optional `events.ndjson` (explainer jobs), `stderr.log`, `sup.json`, `exit.json` and the `cancel` marker (the supervisor, above), `tmp/` (contents cleared when a job reaches a terminal state), and for `speak` `out.wav`. Explainer deliverables stay under `<projects root>/<project>/` and job WAVs are a cache, not an archive: terminal jobs older than 7 days are deleted, and at most 50 are kept. Copy a WAV out if you want it.
- `heavy.lock` in `$NARRATE_LOCK_DIR` (read from the server's own environment; must be an absolute path to a directory you own, not a symlink, not group/other-writable; default `~/.cache/narrate-mlx`): the same lock the CLIs use, so MCP jobs and CLI renders never run on the GPU together. `.jobs.lock` under the jobs root serializes cross-server `GLOBAL_ACTIVE_CAP` accounting.
- The first speak job downloads the Kokoro model (about 160 MB) if it is not cached. The status text says so.

## Limits

For `speak`, `lang` accepts `"en"` and `speed` must be 0.5..2.0; explainer jobs additionally support `model` (`kokoro`, `qwen3`, `silma`), allowlisted voices (no raw `.wav` paths; `Ryan` and `Aiden` require `model: "qwen3"`), `draft: true` (720p `ultrafast` preview scaling at the same 30 fps frame count, not fewer frames), and `scene`/`frame` (`0..360000`). Wall-clock timeouts are 900s (`speak`), 1800s (`audio`), 3600s (`render`/`all`), and 600s (`review`/`verify`/`still`). If a server is closed or killed (SIGKILL included), its running job keeps running and the next server adopts it (see Detach and adoption); only a job whose supervisor died without `exit.json` fails (`server_restarted`, or `internal` while its owner still watches). Without a recorded `exit.json` nothing is signalled by pid; processes the CLI started in other groups (Chrome, node) can be left running when the supervisor was SIGKILLed; `make clean-orphans` lists them. A surviving CLI keeps the heavy lock until its deadline when no server adopts it.

## Tests

```sh
uv run --no-sync --project skills/narrate-mcp python -m unittest discover -s skills/narrate-mcp/tests -p 'test_*.py'
SMOKE=1 uv run --no-sync --project skills/narrate-mcp python -m unittest discover -s skills/narrate-mcp/tests -k Smoke   # real Kokoro + draft render; run alone
```

The unit tests use fake CLIs (`tests/fake_speak.py`, `tests/fake_explainer.py`) and need no GPU. `tests/test_project_tools.py` also runs the real explainer-video CLI on fixtures without mermaid scenes (it skips when `node_modules` is missing).
