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

## Embedding in the README

GitHub does not play `.mp4` files from the repo tree inline, and strips `<video>` tags. Upload each video with the attach tool; it prints the player URL, which goes on its own line in the README:

```bash
scripts/attach-video.sh --repo islam3zzat/narrate-mlx docs/video/all-visuals-2d.mp4 docs/video/arch-overview-2d.mp4
```

The upload is hosted on a new issue in that repo. Leave it open: the README's players depend on its attachments. Needs `gh` with push access to the repo.
