---
name: fix-pronunciation
description: Fix a word the explainer-video voiceover pronounced wrongly (spelled letter by letter, wrong stress, "URLS" for URLs) and remember the fix for every future video. Use when the user says a word was mispronounced or spoken wrong in a video, says "say X like Y", "it should be pronounced...", wants to teach the voice a term, or asks what pronunciations have been learned.
argument-hint: "[word] [how it is spoken] [--workdir DIR] [--project]"
allowed-tools: Bash(python3:*)
---

# fix-pronunciation

Teaches the explainer-video voiceover how to say a word, and remembers it so the mistake never comes back. It wraps `explainer.py pronounce`, which lives in the sibling `explainer-video` skill.

**Tool routing:** Use the local CLI below when you have a shell — it auditions candidate variants aloud via `afplay` / `--preview`, works with local `--workdir` paths, and supports promoting mappings into `pronounce.py`. Use the `narrate` MCP tools (`pronounce_list`, `pronounce_set`, `pronounce_remove`, `job_start`, `job_status`, `job_cancel`) when you have no shell or are working on a managed `~/narrate-projects` project (cancel an in-flight render with `job_cancel` before changing pronunciation, and poll `job_status(id, wait_s=25)` instead of restarting).

Arguments: `$ARGUMENTS`

`<ev>` below means the explainer-video skill directory next to this one (`<this-skill-dir>/../explainer-video`). Substitute its absolute path.

First read `<ev>/references/pronunciation-rules.md` for Kokoro phonetic spelling rules, scope precedence, and plural handling.

## Steps

1. **Get the word and audition variants when unsure.** Never pick the spoken form yourself and never save before the user has chosen. If the user describes a problem without an exact spelling:
   1. Stop any running `audio` or `render` job for **this workdir** in the current session. Do **not** run unscoped `pkill`; check other processes with `pgrep -af "explainer\.py.*<workdir>"` and ask the user before stopping them.
   2. Write **three** genuinely different candidate spoken forms inside one real sentence from the scripts starting with `"Variant 1. ..."`, `"Variant 2. ..."`, `"Variant 3. ..."`.
   3. Synthesize each without saving via `--synth-out`:

      ```bash
      mkdir -p <workdir>/out/<word>-variants
      python3 <ev>/explainer.py pronounce --synth-out <workdir>/out/<word>-variants/variant-1.wav "Variant 1. Managed em-see-pee servers."
      ```

   4. Play them one after another with `afplay` in a background command (`run_in_background: true`), show a short table of variant number and spoken form, mention the WAV folder, and wait for the user's pick (if the user already gave an exact spelling, skip straight to step 2).

2. **Choose scope and save.** Ask in one prompt whether to save globally (`~/.config/explainer-video/pronounce.json`, recommended unless project-specific) or only for this project (`--project --workdir <workdir>`). Pass `--workdir <workdir>` to see which scenes are affected, and `--preview` if the user hasn't heard the chosen form yet:

   ```bash
   python3 <ev>/explainer.py pronounce <word> "<spoken form>" --workdir <workdir> --preview
   ```

3. **Redo only what changed.** Re-run audio and render in the background (only scenes whose spoken text changed are re-synthesized) and tell the user which scenes to listen to again:

   ```bash
   python3 <ev>/explainer.py all <workdir>
   ```

4. **Offer to promote broadly useful terms** into `PRONOUNCE` in `<ev>/pronounce.py` so they ship with the repo.

## Other CLI Commands

- `python3 <ev>/explainer.py pronounce --list [--project --workdir <workdir>]`: inspect learned mappings.
- `python3 <ev>/explainer.py pronounce --remove <word> [--project --workdir <workdir>]`: forget a mapping.
