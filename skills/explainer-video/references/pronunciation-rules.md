# Pronunciation Rules (Kokoro English)

Teaches the English voiceover how to pronounce terms without changing on-screen captions or transcripts.

## Core Principles

1. **Never guess or save unconfirmed spellings.** If the user describes a sound problem without giving an exact spelling, generate **three genuinely different** candidate spoken forms inside one real sentence from the script (`"Variant 1. ..."`, `"Variant 2. ..."`, `"Variant 3. ..."`), audition them, and wait for the user's pick.
2. **Respect precedence and scope.** Precedence is `project` > `global` > built-in. Ask explicitly whether to save globally across all projects (recommended unless the term is project-specific) or only for the current project.
3. **Avoid common English words globally.** Never map everyday words (`the`, `and`, `for`, ...) in the global table; use project scope if a local script needs a special reading.

## Writing Spoken Forms for Kokoro

- **Words spoken as words:** write phonetic ordinary words or hyphenated syllables (`PKCE` -> `pixie`, `JWT` -> `jot`, `SAML` -> `sam-ul`, `CSRF` -> `sea surf`, `JSON` -> `jay-son`).
- **Acronyms spelled letter by letter:** map plain ALL-CAPS to itself (`URL` -> `URL`). Kokoro naturally spells ALL-CAPS with end stress (`API` -> ay-pee-EYE). **Never** space letters apart (`A P I`): the phonemizer reads `A` as "uh" and stresses every letter. Use dots only when a bare ALL-CAPS word is misread as a word (`GA` -> `G.A.`).
- **Avoid hyphenated letters** (`M-C-P`), which receive unnatural even stress.
- **Do not add plurals manually:** plurals (`URL` -> `URLs`, `pixie` -> `pixies`) are derived automatically; add a plural entry only if the derived pronunciation sounds wrong.
- **After saving:** re-run audio/render for affected scenes only (unchanged scenes remain cached).
