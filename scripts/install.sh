#!/usr/bin/env bash
# Symlink every skill in skills/ into the agents' skill directories, and when the `mcp` feature (default on) or MCP=... is enabled,
# register narrate-mcp in Claude Code (`claude mcp add --scope user`) and Claude Desktop (with backup).
# SKILL_DIRS="a b" overrides skill targets. FORCE=1 replaces links/entries that point elsewhere.
# MCP=all|code|desktop|none|0 overrides MCP targets (default: all when `mcp` feature is on, else none; NARRATE_FEATURES=-mcp skips MCP).
set -u
. "$(dirname "$0")/lib.sh"
fail=0
for d in $(install_dirs); do
  mkdir -p "$d" || { bad "cannot create $d"; fail=1; continue; }
  for s in $(skill_names); do
    src="$ROOT/skills/$s"; dest="$d/$s"
    if [ -L "$dest" ]; then
      cur="$(readlink "$dest")"
      if [ "$cur" = "$src" ]; then ok "$dest (already linked)"; continue; fi
      if [ ! -e "$dest" ] || [ "${FORCE:-0}" = 1 ]; then ln -sfn "$src" "$dest"; ok "$dest -> $src (replaced $cur)"; continue; fi
      warn "$dest points to $cur; skipped (FORCE=1 to replace)"; fail=1
    elif [ -e "$dest" ]; then
      warn "$dest exists and is not a symlink; skipped"; fail=1
    else
      ln -s "$src" "$dest"; ok "$dest -> $src"
    fi
  done
done

mcp_mode="${MCP:-}"
if [ -z "$mcp_mode" ]; then
  if feature_on mcp; then mcp_mode="all"; else mcp_mode="none"; fi
fi

case "$mcp_mode" in
  none|0) ;;
  all|1|code|desktop)
    uv_bin="$(find_uv)"
    if [ -z "$uv_bin" ]; then
      bad "uv not found (required for narrate-mcp)"
      fail=1
    else
      force_arg=""
      [ "${FORCE:-0}" = 1 ] && force_arg="--force"
      if [ "$mcp_mode" = "all" ] || [ "$mcp_mode" = "1" ] || [ "$mcp_mode" = "code" ]; then
        if command -v claude >/dev/null 2>&1; then
          cstatus="$(python3 "$ROOT/scripts/mcp_config.py" claude-status --repo "$ROOT" 2>/dev/null || echo unusable)"
          case "$cstatus" in
            this-repo)
              ok "Claude Code MCP 'narrate' (already registered)"
              ;;
            other-repo)
              if [ "${FORCE:-0}" = 1 ]; then
                if claude mcp remove --scope user narrate >/dev/null 2>&1 \
                  && claude mcp add --scope user narrate -- "$uv_bin" run --no-sync --project "$MCP_DIR" python "$MCP_DIR/server.py" >/dev/null; then
                  ok "Claude Code MCP 'narrate' -> $MCP_DIR (replaced)"
                else
                  bad "failed to replace Claude Code MCP 'narrate'"; fail=1
                fi
              else
                warn "Claude Code MCP 'narrate' points elsewhere; skipped (FORCE=1 to replace)"; fail=1
              fi
              ;;
            missing)
              if claude mcp add --scope user narrate -- "$uv_bin" run --no-sync --project "$MCP_DIR" python "$MCP_DIR/server.py" >/dev/null; then
                ok "Claude Code MCP 'narrate' -> $MCP_DIR"
              else
                bad "claude mcp add narrate failed"; fail=1
              fi
              ;;
            *)
              warn "Claude Code config unreadable or unsafe; skipped"; fail=1
              ;;
          esac
        else
          info "Claude Code CLI not found; add manually: claude mcp add --scope user narrate -- $uv_bin run --no-sync --project $MCP_DIR python $MCP_DIR/server.py"
        fi
      fi

      if [ "$mcp_mode" = "all" ] || [ "$mcp_mode" = "1" ] || [ "$mcp_mode" = "desktop" ]; then
        if out="$(python3 "$ROOT/scripts/mcp_config.py" desktop-install --repo "$ROOT" --uv "$uv_bin" $force_arg 2>&1)"; then
          ok "Claude Desktop: $out"
        else
          bad "Claude Desktop: $out"; fail=1
        fi
      else
        info "Claude Desktop config snippet (run make install or MCP=desktop make install to write with backup):"
        python3 "$ROOT/scripts/mcp_config.py" desktop-snippet --repo "$ROOT" --uv "$uv_bin"
      fi
    fi
    ;;
  *)
    bad "unknown MCP=$mcp_mode (expected: all, code, desktop, none)"
    fail=1
    ;;
esac

exit $fail
