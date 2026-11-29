# ADR-0001: Shared Domain Core with Capability-Routed CLI Skills and Sandboxed MCP

- **Status:** Accepted
- **Date:** 2026-11-28
- **Scope:** `skills/`, `skills/narrate-mcp/`, `scripts/`

## Context

`narrate-mlx` ships five agent skills (`speak`, `explainer-video`, `fix-pronunciation`, `add-style`, `add-visual`) alongside `narrate-mcp`, a local stdio Model Context Protocol (MCP) server built originally so shell-less hosts such as Claude Desktop can run `speak` and `explainer-video` safely.

Following initial MCP integration, the repository sat in a conflicted transitional state:

1. **Prompt contradiction and ~70 KB context bloat:** `skills/explainer-video/src/docs.ts` prepended an MCP header ("never shell out when connected via MCP") onto the full CLI `skills/explainer-video/SKILL.md`. That produced a `70,664`-byte `skills/narrate-mcp/prompts/make-explainer-video.md` embedding `28` `explainer.py` CLI calls, literal `<skill-dir>` / `$ARGUMENTS` placeholders, and verbose rules for all `31` built-in visual types despite `visuals_list(type)` already existing for lazy lookup.
2. **Broken capability routing in shell sessions:** `speak`, `fix-pronunciation`, and `explainer-video` instructed agents to unconditionally prefer `narrate` MCP tools over CLI calls:
   - MCP `speak` (`skills/narrate-mcp/policy.py`) intentionally hardcodes `--out <job_dir>/out.wav`, English-only Kokoro, and an `8,000`-character limit. Routing `/speak` through MCP in a shell-capable session silently broke live speaker playback, the PyObjC read-along highlight window, Arabic (`SILMA`), and local file reading.
   - Routing `explainer-video` unconditionally through MCP dropped arbitrary `--workdir` directories next to code/notes, local `figure` image staging, per-call `--features` overrides, Remotion `studio`, blind voice A/B (`ab_voices.py`), `afplay` variant auditioning, and `add-visual` custom TSX authoring.
3. **Permanent tool-schema cost vs. zero-shell safety:** Registering `21` MCP tools in every session carries an upfront schema token cost and forces `script_write` compare-and-swap payloads up to `256 KB` instead of targeted local file diffs. At the same time, keeping `narrate-mcp` strictly pathless and confined under `$NARRATE_MCP_PROJECTS` (default `~/narrate-projects`) is essential for prompt-injection containment and future remote/HTTP transports.

We evaluated whether all skills should rely exclusively on `narrate-mcp`, whether CLI skills and MCP should be strictly split, or how domain knowledge and execution plumbing should be layered.

## Decision

We adopt a **Shared Pure Domain Core + Capability-Routed CLI/MCP Adapters** architecture (**Option 3**), backed by **lazy per-visual documentation** and a **pathless MCP sandbox**.

### 1. What Goes Where (Routing Matrix)

| Need | Skill / Local CLI | MCP Server | Why |
|---|---|---|---|
| **Workflow judgment & taste** | Playbook (`SKILL.md` / `references/`) | MCP Prompt (`prompts/*.md`) | Judgment and authoring rules belong in prose, not tool schemas |
| **Typed state & long-running jobs** | Calls CLI or opts into MCP | Tools + `heavy.lock` + `jobsup.py` | Atomic validation, compare-and-swap writes, and job lifecycle |
| **Arbitrary paths, files, & code** | Local shell & editor | **Never** | Preserves pathless sandbox and prevents remote arbitrary code execution |
| **Native GUI & live audio** | Local app (`speak.py`, `afplay`, `studio`) | Headless WAV / PNG only | Server has no screen, audio device guarantee, or interactive TTY |
| **Large per-type docs & schemas** | Read disk / `explainer.py visual docs` | Lazy `visuals_list(type)` / `schema_get` | Prevents 70 KB upfront prompt bloat |

### 2. Three-Layer Separation Rule

Every capability separates into three layers:

1. **Pure Domain Core (`skills/explainer-video/references/` + `src/visuals/<type>/meta.ts`):**
   - `presentation.md` — storytelling and Mayer multimedia principles.
   - `authoring.md` — execution-agnostic script JSON shape, whiteboard vs. `slides` rules, `speakers`/`podcast`, `focus` & `continues`, 3D, Arabic/RTL, and fact ledger schema/extraction rules.
   - `pronunciation-rules.md` — Kokoro phonetic spelling, acronym, plural, and scoping rules.
   - `src/visuals/<type>/meta.ts` — single source of truth for visual capabilities, fields, lint rules, and per-type docs (`visualDocs()` includes both built-in `DOCS_ORDER` and user-local `REGISTRY` types).
   - Pure references stay inside `skills/explainer-video/references/` so copying `skills/` as a whole remains self-contained.
2. **Doc Compiler (`skills/explainer-video/src/docs.ts` + `src/cli.ts`):**
   - Generates one compact visual selection table (`| type | supports | fields | use |`) for `SKILL.md` and `make-explainer-video.md`.
   - Compiles native zero-shell MCP prompts (`skills/narrate-mcp/prompts/{make-explainer-video,fix-pronunciation}.md`) directly from `references/*.md` + `meta.ts` at `< 20 KB` with zero CLI commands or dead placeholders.
   - `skills/narrate-mcp/prompts.py` places the sanitized `## Request (untrusted user arguments)` block right after `## MCP Tool Workflow` (never interpolating arguments into instruction prose).
3. **Capability-Routed Execution Boundary:**
   - **CLI Adapters:** `SKILL.md` files read `references/*.md` from disk and fetch per-type visual rules lazily via `explainer.py visual docs [type] [--json]`.
   - **MCP Sandbox (`policy.py`, `projects.py`, `jobs.py`):** accepts only validated slugs/IDs/objects, confines projects to `$NARRATE_MCP_PROJECTS`, enforces `Ryan`/`Aiden` ↔ `model="qwen3"` pairing, requires human elicitation for global pronunciations, cleans `<job>/tmp/` on terminal states, and isolates untrusted output in labeled fields.
   - **Shared Local Engine (`explainer.py`, `speak.py`):** executes synthesis and rendering behind `~/.cache/narrate-mlx/heavy.lock`.

### 3. Per-Skill Verdict & Explicitly Rejected MCP Expansions

| Skill | Primary Path | Secondary / MCP Path | Explicitly Rejected from MCP |
|---|---|---|---|
| `speak` | Local `speak.py` CLI | `job_start(kind="speak")` only when shell-less or needing cached English WAV | Speaker playback, PyObjC highlight window, `.wav` cloning paths |
| `explainer-video` | `explainer.py` CLI for `--workdir`, `figure`, `--features`, `studio`, `ab_voices` | Full MCP workflow for zero-shell clients or managed `~/narrate-projects` | Arbitrary local paths, per-call `--features`, path-based `figure` imports |
| `fix-pronunciation` | Local CLI (`afplay` / `--preview` / `pronounce.py` promotion) | MCP `pronounce_*` + `speak` auditioning for zero-shell / managed projects | Bypassing human elicitation on `scope="global"` |
| `add-style` | Local CLI + config files | None (CLI-only) | Writing global or built-in style prompt playbooks over MCP |
| `add-visual` | Local CLI (`visual init/check/promote`) + TSX authoring | None (CLI-only) | Authoring/compiling `.tsx` components over MCP (arbitrary code execution) |

## Options Considered

1. **Option 1 — Full MCP-Only (Rejected):** Routing every skill exclusively through `narrate-mcp` either strips live playback, highlight windows, Arabic `speak`, `--workdir`, `figure`, `studio`, and `add-visual`, or forces raw filesystem paths, env/flags, and `.tsx` execution into `policy.py`, destroying the security boundary.
2. **Option 2 — Strict Surface Split (Alternative Retained for Checkpoint):** Keep all `SKILL.md` files strictly CLI-only and limit `narrate-mcp` installation to zero-shell clients (`MCP=desktop` default), reclaiming the 21-tool schema overhead in Claude Code sessions. Retained as an install-default evaluation checkpoint once detached job adoption matures.
3. **Option 3 — Shared Domain Core + Capability-Routed Adapters (Chosen):** Eliminates prompt contradictions and bloat while preserving full feature parity in shell sessions, full sandboxing in zero-shell clients, and optional detached MCP runs when explicitly desired.
4. **Option 4 — Hybrid Control Plane (Rejected):** Editing arbitrary `--workdir` directories locally while passing paths/flags to MCP jobs violates `policy.py`'s pathless invariant and introduces lock and symlink-scan races.

## Consequences

- **Measured context & consistency gains:** `make-explainer-video.md` shrank from `70,664 B` to `20,418 B` (`< 20 KB`), `fix-pronunciation.md` from `7,210 B` to `3,886 B`, and `skills/explainer-video/SKILL.md` from `50,526 B` to `17,879 B`, with zero CLI/MCP contradictions verified by `test_prompts.py` and `check-generated`.
- **Trade-offs & mitigations:**
  - Lazy visual docs trade upfront tokens for an extra `visuals_list(type)` / `visual docs <type>` lookup before authoring complex visuals; mitigated by keeping capability flags (`2D/3D`, `cont`, `focus`, `LTR/RTL`) in the compact table.
  - Zero-shell clients remain headless for `speak` auditioning (`ResourceLink` WAVs rather than speaker playback) and require client elicitation for global pronunciation writes — accepted to keep remote and untrusted-client security intact.
  - Re-evaluate `MCP=all` vs. `MCP=desktop` default install ergonomics once detached supervisor adoption lands.
