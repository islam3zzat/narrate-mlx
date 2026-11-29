# Demo videos

Two demos rendered with `explainer-video` in the default **`cel-sky`** theme:

- **`all-visuals-2d.mp4`** — 16 of the visual types (`title`, `bullets`, `compare`, `steps`, `flow`, `fanout`, `table`, `graph`, `sequence`, `class`, `mermaid`, `timeline`, `code`, `stat`, `svg`, `callout`).
- **`arch-overview-2d.mp4`** — 7-scene architectural overview of `narrate-mlx`.

## Rebuild

From the repository root:

```bash
python3 skills/explainer-video/explainer.py all docs/video --features svg
```

Scripts are in [`scripts/`](scripts/) and generated transcripts are in [`transcripts/`](transcripts/).
