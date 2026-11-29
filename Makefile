.DEFAULT_GOAL := help
SHELL := /bin/bash

help:
	@echo "narrate-mlx: speak + explainer-video skills"
	@echo
	@echo "  make setup         install dependencies (uv sync for speak and narrate-mcp, npm ci for explainer-video)"
	@echo "  make install       symlink skills and register narrate-mcp in Claude Code & Claude Desktop"
	@echo "  make uninstall     remove skill symlinks and narrate-mcp registrations pointing to this repo"
	@echo "  make doctor        check tools, environments, path length and skill links"
	@echo "  make clean-orphans list orphaned chrome-headless-shell processes from this repo (CONFIRM=1 terminates them)"
	@echo "  make catalog       open the interactive Visual Catalog in Remotion Studio"
	@echo "  make pages         build the static Remotion Studio Visual Catalog into out/pages"
	@echo "  make docs          regenerate visual registries, SKILL.md visuals block, schemas, and MCP prompts"
	@echo "  make test-unit     run fast zero-Chrome checks (tsc, docs/schemas, Python + TS unit tests)"
	@echo "  make test          run make test-unit followed by diff-scoped golden compare"
	@echo "  make golden        record golden audio + stills from tests/corpus"
	@echo "  make golden-type   compare stills for one visual type (T=<type>)"
	@echo "  make install-hooks install repo-managed git hooks (pre-commit / pre-push)"
	@echo "  make verify-seq    sequential 2D + 3D MP4 regression check (svg + surface3d)"
	@echo "  make flicker       render svg corpus videos and check for frame flicker"
	@echo
	@echo "  SKILL_DIRS=\"dir1 dir2\" make install   link into other directories (e.g. ~/.codex/skills)"
	@echo "  FORCE=1 make install                  replace links/MCP entries that point elsewhere"
	@echo "  MCP=all|code|desktop|none make install  MCP targets (default: all = Code + Desktop; code prints Desktop snippet; none skips MCP)"
	@echo "  SMOKE=1 make doctor                   also generate a short test speech"
	@echo "  CONFIRM=1 make clean-orphans          actually terminate the listed orphans (default is list-only)"
	@echo "  DRY_RUN=1 make clean-orphans          list only; wins over CONFIRM=1"
	@echo "  FORCE=1 make clean-orphans            clean even if heavy.lock is held (with CONFIRM=1)"
	@echo "  NARRATE_FEATURES=\"arabic,3d\" make ...   turn on feature flags (default on: transcripts, mcp; prefix with - to turn off)"

setup:
	@scripts/setup.sh

install:
	@scripts/install.sh

uninstall:
	@scripts/uninstall.sh

doctor:
	@scripts/doctor.sh

clean-orphans:
	@python3 scripts/clean_orphans.py

EV := skills/explainer-video

# Launch the interactive Remotion Studio Visual Catalog across all visual types
catalog:
	cd $(EV) && python3 explainer.py catalog

# Build the static Remotion Studio Visual Catalog for GitHub Pages (PUBLIC_PATH=/narrate-mlx/ by default)
pages:
	@scripts/build-pages.sh

# Safety net for explainer-video refactors (see skills/explainer-video/tests/golden.py)
golden-audio: export NARRATE_FEATURES += 3d svg
golden-audio:
	cd $(EV) && HF_HUB_OFFLINE=1 python3 explainer.py audio tests/corpus

golden: export NARRATE_FEATURES += 3d svg
golden: golden-audio
	python3 $(EV)/tests/golden.py record

# regenerate what is derived from the visual types' meta: registries, the visual-types section of SKILL.md and the JSON Schema
docs:
	cd $(EV) && python3 explainer.py visual regen

test-unit: export NARRATE_FEATURES += 3d svg
test-unit:
	cd $(EV) && node scripts/ensure-local-visuals.mjs
	cd $(EV) && node_modules/.bin/tsc -p tsconfig.tests.json --noEmit
	cd $(EV) && node_modules/.bin/tsx src/cli.ts check-generated
	cd skills/speak && uv run --no-sync --project . python -m unittest discover -s . -p 'test_*.py'
	cd skills/narrate-mcp && uv run --no-sync --project . python -m unittest discover -s tests -p 'test_*.py'
	cd $(EV) && python3 ../../scripts/run_pytests.py
	cd $(EV) && node_modules/.bin/tsx --test tests/vectors/*.test.ts

test: export NARRATE_FEATURES += 3d svg
test: test-unit
	python3 scripts/golden_gate.py   # golden scope follows the diff against main (shared atoms: full); FULL=1 forces the full compare

# install repo-managed git hooks (pre-commit / pre-push)
install-hooks:
	git config core.hooksPath scripts/hooks
	@echo "Installed git hooks (core.hooksPath=scripts/hooks)"

# sequential 2D + 3D MP4 regression check: render svg & surface3d, verify frame-vs-still PSNR, check flicker
verify-seq: export NARRATE_FEATURES += 3d svg
verify-seq: export HF_HUB_OFFLINE ?= 1
verify-seq:
	cd $(EV) && python3 explainer.py render tests/corpus svg surface3d
	cd $(EV) && python3 explainer.py verify tests/corpus svg && python3 explainer.py verify tests/corpus surface3d
	cd $(EV) && python3 tests/flicker.py tests/corpus/out/svg.mp4

# render the svg corpus videos (several tabs) and check them for flicker (frames that differ from both neighbours)
flicker: export NARRATE_FEATURES += svg
flicker:
	cd $(EV) && python3 explainer.py render tests/corpus svg svg-ar && python3 tests/flicker.py tests/corpus/out/svg.mp4 tests/corpus/out/svg-ar.mp4

# fast loop while moving one visual type: make golden-type T=bullets (stills for that type only; data/check for all)
golden-type: export NARRATE_FEATURES += 3d svg
golden-type:
	python3 $(EV)/tests/golden.py compare --type $(T)

.PHONY: flicker docs golden-type help setup install uninstall doctor clean-orphans golden golden-audio test test-unit install-hooks verify-seq pages
