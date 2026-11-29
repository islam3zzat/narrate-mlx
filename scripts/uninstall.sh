#!/usr/bin/env bash
# Remove skill symlinks and MCP registrations that provably point into this repo.
# Never touches entries belonging to another copy or unrelated configuration.
set -u
. "$(dirname "$0")/lib.sh"
n=0
for d in $(all_dirs); do
  for s in $(skill_names); do
    dest="$d/$s"
    if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$ROOT/skills/$s" ]; then rm "$dest"; ok "removed $dest"; n=$((n+1)); fi
  done
done

if command -v claude >/dev/null 2>&1; then
  if python3 "$ROOT/scripts/mcp_config.py" claude-owns-repo --repo "$ROOT" >/dev/null 2>&1; then
    if claude mcp remove --scope user narrate >/dev/null 2>&1; then
      ok "removed Claude Code MCP 'narrate'"
      n=$((n+1))
    else
      warn "could not remove Claude Code MCP 'narrate'"
    fi
  fi
fi

dout="$(python3 "$ROOT/scripts/mcp_config.py" desktop-uninstall --repo "$ROOT" 2>&1 || true)"
case "$dout" in
  removed*) ok "Claude Desktop: $dout"; n=$((n+1)) ;;
  skipped*) warn "Claude Desktop: $dout" ;;
  error:*) warn "Claude Desktop: $dout" ;;
esac

[ "$n" -eq 0 ] && info "nothing to remove"
exit 0
