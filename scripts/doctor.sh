#!/usr/bin/env bash
# Check that everything needed to run both skills is in place. Exit 1 if anything FAILs.
# SMOKE=1 also generates short test speeches (Kokoro; with the arabic feature also Arabic with SILMA).
set -u
. "$(dirname "$0")/lib.sh"
use_node_path
fails=0
chk() { # chk "label" command... ; FAIL if the command fails
  local label="$1"; shift
  if "$@" >/dev/null 2>&1; then ok "$label"; else bad "$label"; fails=$((fails+1)); fi
}

echo "Tools"
chk "uv ($(uv --version 2>/dev/null))" command -v uv
chk "node ($(node --version 2>/dev/null))" command -v node
chk "npm"     command -v npm
chk "ffmpeg"  command -v ffmpeg
chk "ffprobe" command -v ffprobe
if [ -x "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" ] || [ -x "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" ] || [ -n "${EXPLAINER_BROWSER:-}" ]; then
  ok "Chrome/Edge for rendering"
else
  warn "no Chrome/Edge found; Remotion will download its own browser (can fail behind a proxy). Set EXPLAINER_BROWSER to override"
fi
[ "$(uname -m)" = arm64 ] && ok "Apple Silicon" || warn "not Apple Silicon: MLX models will not run"

echo; echo "Repo location"
espeak="$SPEAK_DIR/.venv/lib/python3.12/site-packages/espeakng_loader/espeak-ng-data"
len=${#espeak}
if [ "$len" -gt 150 ]; then
  warn "checkout path is long ($len chars to espeak data); speech failed at 198, worked at 112. Move the repo somewhere shorter"
else ok "path length ($len chars) is fine"; fi

echo; echo "speak"
if [ -x "$SPEAK_DIR/.venv/bin/python" ]; then
  ok "venv exists"
  chk "imports (mlx_audio, misaki, spacy model, pyobjc)" \
    uv run --no-sync --project "$SPEAK_DIR" python -c "import mlx_audio, misaki, spacy, en_core_web_sm, markdown_it, AVFoundation"
else bad "no venv: run make setup"; fails=$((fails+1)); fi
if [ "${SMOKE:-0}" = 1 ]; then
  out="$(mktemp -t narrate-doctor).wav"
  if echo "Narrate is working." | uv run --no-sync --project "$SPEAK_DIR" python "$SPEAK_DIR/speak.py" --out "$out" >/dev/null 2>&1 && [ -s "$out" ]; then
    ok "smoke test: generated speech"; else bad "smoke test: speech generation failed (run speak.py by hand to see why)"; fails=$((fails+1)); fi
  rm -f "$out"
else info "      (SMOKE=1 make doctor also generates a test speech)"; fi

echo; echo "speak (Arabic, SILMA)"
if feature_on arabic; then
  if [ -x "$SPEAK_DIR/silma/.venv/bin/python" ]; then
    ok "venv exists"
    chk "imports (silma_tts, nemo stub, onnxruntime)" \
      uv run --no-sync --project "$SPEAK_DIR/silma" python -c "import silma_tts, onnxruntime, nemo_text_processing.text_normalization.normalize"
  else bad "no venv in skills/speak/silma: run make setup"; fails=$((fails+1)); fi
  if [ "${SMOKE:-0}" = 1 ]; then
    out="$(mktemp -t narrate-doctor-ar).wav"
    if echo 'مَرْحَبًا بِكُمْ.' | uv run --no-sync --project "$SPEAK_DIR" python "$SPEAK_DIR/speak.py" --lang ar --out "$out" >/dev/null 2>&1 && [ -s "$out" ]; then
      ok "smoke test: generated Arabic speech"; else bad "smoke test: Arabic speech generation failed (run speak.py --lang ar by hand to see why)"; fails=$((fails+1)); fi
    rm -f "$out"
  fi
else
  info "      skipped (optional; add "arabic" to NARRATE_FEATURES to check it)"
fi

echo; echo "explainer-video"
if [ -x "$EXPLAINER_DIR/node_modules/.bin/remotion" ]; then ok "remotion installed"
else bad "node_modules missing: run make setup"; fails=$((fails+1)); fi
tmp="$(mktemp -d)"
chk "explainer.py runs (init + check)" bash -c "python3 '$EXPLAINER_DIR/explainer.py' init '$tmp' && python3 '$EXPLAINER_DIR/explainer.py' check '$tmp'"
rm -rf "$tmp"

echo; echo "Models"
hf_hub="${HF_HUB_CACHE:-${HF_HOME:-$HOME/.cache/huggingface}/hub}"
chk_model() {
  local repo="$1" label="$2"
  local snaps="$hf_hub/models--${repo//\//--}/snapshots"
  if [ -d "$snaps" ] && [ -n "$(find "$snaps" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | head -n1)" ]; then
    ok "$label ($repo cached)"
  else
    info "      $label ($repo not cached yet; downloads on first use)"
  fi
}
chk_model "mlx-community/Kokoro-82M-bf16" "English TTS (~160 MB)"
chk_model "mlx-community/Qwen3-ForcedAligner-0.6B-8bit" "Forced aligner (~1.3 GB)"
if feature_on arabic; then
  chk_model "silma-ai/silma-tts" "Arabic TTS (~900 MB)"
fi

echo; echo "narrate-mcp (read-only)"
MCP_DIR="$ROOT/skills/narrate-mcp"
if [ -x "$MCP_DIR/.venv/bin/python" ]; then
  ok "venv exists"
  chk "imports (mcp)" uv run --no-sync --project "$MCP_DIR" python -c "import mcp.server.mcpserver"
  if probe_out="$(uv run --no-sync --project "$MCP_DIR" python "$MCP_DIR/probe.py" 2>&1)"; then
    ok "server stdio probe ($probe_out)"
  else
    bad "server stdio probe failed: $probe_out"; fails=$((fails+1))
  fi
else bad "no venv: run make setup"; fails=$((fails+1)); fi
if feature_on mcp; then
  cstatus="$(python3 "$ROOT/scripts/mcp_config.py" claude-status --repo "$ROOT" 2>/dev/null || echo unusable)"
  case "$cstatus" in
    this-repo) ok "Claude Code MCP 'narrate' -> this repo" ;;
    other-repo) warn "Claude Code MCP 'narrate' points to another copy" ;;
    missing) warn "Claude Code MCP 'narrate' not registered (run make install)" ;;
    *) warn "Claude Code config unreadable or unsafe" ;;
  esac
  dstatus="$(python3 "$ROOT/scripts/mcp_config.py" desktop-status --repo "$ROOT" 2>/dev/null || echo unusable)"
  case "$dstatus" in
    this-repo) ok "Claude Desktop MCP 'narrate' -> this repo" ;;
    other-repo) warn "Claude Desktop MCP 'narrate' points to another copy" ;;
    missing) warn "Claude Desktop MCP 'narrate' not configured (run make install; or MCP=code to skip Desktop)" ;;
    *) warn "Claude Desktop config unreadable or unsafe" ;;
  esac
else
  info "      MCP registration checks skipped (NARRATE_FEATURES=-mcp)"
fi
if (cd "$MCP_DIR" && uv lock --check --offline) >/dev/null 2>&1; then ok "uv.lock matches pyproject.toml"
else warn "uv lock --check failed or needs the network (run: cd skills/narrate-mcp && uv lock --check)"; fi
[ -f "$SPEAK_DIR/speak.py" ] && [ -f "$SPEAK_DIR/voices.json" ] && ok "skills/speak found next to the server" || { bad "skills/speak (speak.py, voices.json) not found"; fails=$((fails+1)); }
jobs_root="$HOME/.cache/narrate-mlx/jobs"
if [ -L "$jobs_root" ]; then bad "$jobs_root is a symlink; the server refuses it"; fails=$((fails+1))
elif [ -d "$jobs_root" ]; then
  mode="$(stat -f %Lp "$jobs_root" 2>/dev/null)"; owner="$(stat -f %u "$jobs_root" 2>/dev/null)"
  if [ "$owner" = "$(id -u)" ] && [ $((8#${mode:-777} & 8#022)) -eq 0 ]; then ok "job root $jobs_root ($(find "$jobs_root" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' ') job dirs)"
  else bad "job root $jobs_root has owner/mode ($owner/$mode) the server refuses"; fails=$((fails+1)); fi
else info "      no job root yet (created by the server on first start)"; fi
jobs_report="$(python3 "$MCP_DIR/probe.py" --jobs --jobs-root "$jobs_root" 2>/dev/null || true)"
adopt_lines="" fin_lines="" left_lines=""
n_adopt=0 n_fin=0 n_left=0
if [ -n "$jobs_report" ]; then
  while IFS=$'\t' read -r kind c1 c2 c3 c4 c5 c6; do
    case "$kind" in
      adoptable)
        n_adopt=$((n_adopt+1))
        adopt_lines="${adopt_lines}${c1} (${c2}): ${c3}/${c4}, ${c5}, ${c6}"$'\n' ;;
      finalizable)
        n_fin=$((n_fin+1))
        fin_lines="${fin_lines}${c1} (${c2}): ${c3}, ${c4}"$'\n' ;;
      leftover)
        n_left=$((n_left+1))
        left_lines="${left_lines}${c1}, ${c2}, ${c3}"$'\n' ;;
    esac
  done <<EOF
$jobs_report
EOF
fi
if [ "$n_adopt" -eq 0 ] && [ "$n_fin" -eq 0 ] && [ "$n_left" -eq 0 ]; then
  ok "no adoptable jobs or leftover supervisors"
else
  if [ "$n_adopt" -gt 0 ]; then
    info "      $n_adopt adoptable job(s) (owner dead, supervisor alive; next server adopts):"
    while IFS= read -r line; do [ -n "$line" ] && info "        $line"; done <<EOF
$adopt_lines
EOF
  fi
  if [ "$n_fin" -gt 0 ]; then
    info "      $n_fin finished detached job(s) awaiting server finalization:"
    while IFS= read -r line; do [ -n "$line" ] && info "        $line"; done <<EOF
$fin_lines
EOF
  fi
  if [ "$n_left" -gt 0 ]; then
    warn "$n_left leftover job supervisor(s) (no live job record):"
    while IFS= read -r line; do [ -n "$line" ] && info "        $line"; done <<EOF
$left_lines
EOF
  fi
fi
if [ -n "${NARRATE_LOCK_DIR:-}" ]; then
  case "$NARRATE_LOCK_DIR" in /*) ok "NARRATE_LOCK_DIR=$NARRATE_LOCK_DIR (absolute)";; *) bad "NARRATE_LOCK_DIR must be absolute"; fails=$((fails+1));; esac
fi

echo; echo "Skill links"
linked=0
for d in $(all_dirs); do
  for s in $(skill_names); do
    dest="$d/$s"
    if [ -L "$dest" ]; then
      cur="$(readlink "$dest")"
      if [ "$cur" = "$ROOT/skills/$s" ] && [ -f "$dest/SKILL.md" ]; then ok "$dest"; linked=$((linked+1))
      elif [ ! -e "$dest" ]; then bad "$dest is BROKEN (-> $cur)"; fails=$((fails+1))
      else warn "$dest -> $cur (a different copy, not this repo)"; fi
    fi
  done
done
[ "$linked" -eq 0 ] && { warn "no skills linked yet: run make install"; }
for d in $(install_dirs); do for s in $(skill_names); do
  [ -L "$d/$s" ] || { [ -e "$d/$s" ] && warn "$d/$s is not a symlink" || warn "$d/$s missing (make install)"; }
done; done

echo; echo "Git hooks"
if [ "$(git -C "$ROOT" config --get core.hooksPath 2>/dev/null || true)" = "scripts/hooks" ]; then
  ok "git hooks (scripts/hooks)"
else
  info "      git hooks not installed (optional: run make install-hooks)"
fi

echo
if [ "$fails" -eq 0 ]; then ok "all good"; else bad "$fails problem(s)"; fi
exit $([ "$fails" -eq 0 ] && echo 0 || echo 1)
