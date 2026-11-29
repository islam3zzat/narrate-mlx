#!/usr/bin/env bash
# Upload local videos to a GitHub repo and print their player URLs.
#
# GitHub strips <video> tags from README markdown and does not play files
# linked from the repo tree. Its own upload path ("user-attachments") does
# play inline: a bare https://github.com/user-attachments/assets/<uuid> URL on
# its own line renders as a player. `gh --attach` is the CLI route to that
# upload. It needs push access to the target repo.
#
# Usage:
#   scripts/attach-video.sh [--repo OWNER/REPO] [--title TITLE] [--dry-run] [--close] FILE.mp4 [FILE ...]
#
# Output: one line per video, in argument order, as "<file>  <url>".
#
# The upload is hosted on a new issue in OWNER/REPO. Keep that issue open:
# its attachments are what the README links to. --close closes it after the
# upload; check that the players still play before you do.
#
# Bash 3.2 compatible (macOS default).
set -euo pipefail

REPO="islam3zzat/narrate-mlx"
TITLE="Video attachments for README"
DRY_RUN=0
CLOSE=0
FILES=()

usage() { sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --repo)    REPO="${2:?--repo needs OWNER/REPO}"; shift 2 ;;
    --title)   TITLE="${2:?--title needs a value}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --close)   CLOSE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    --)        shift; while [ $# -gt 0 ]; do FILES+=("$1"); shift; done ;;
    -*)        echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
    *)         FILES+=("$1"); shift ;;
  esac
done

if [ "${#FILES[@]}" -eq 0 ]; then
  echo "no video files given" >&2
  usage >&2
  exit 2
fi

case "$REPO" in
  */*) ;;
  *) echo "--repo must be OWNER/REPO, got: $REPO" >&2; exit 2 ;;
esac

ABS=()
for f in "${FILES[@]}"; do
  case "$f" in
    *.mp4|*.MP4|*.mov|*.MOV|*.webm|*.WEBM) ;;
    *) echo "not a video file (expected mp4, mov or webm): $f" >&2; exit 2 ;;
  esac
  if [ ! -f "$f" ]; then
    echo "no such file: $f" >&2
    exit 2
  fi
  dir="$(cd "$(dirname "$f")" && pwd -P)"
  ABS+=("$dir/$(basename "$f")")
done

if ! command -v gh >/dev/null 2>&1; then
  echo "gh not found on PATH (https://cli.github.com)" >&2
  exit 1
fi

if [ "$DRY_RUN" -eq 1 ]; then
  echo "would upload to $REPO via a new issue titled \"$TITLE\":"
  for a in "${ABS[@]}"; do echo "  $a"; done
  exit 0
fi

tmp="$(mktemp -d "${TMPDIR:-/tmp}/attach-video.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
body="$tmp/body.md"

# One paragraph per video: the bare image reference is the only content, so
# gh replaces it with the uploaded player URL.
: > "$body"
i=0
for a in "${ABS[@]}"; do
  i=$((i + 1))
  printf '**Video %d**\n\n![](%s)\n\n' "$i" "$a" >> "$body"
done

ATTACH=()
for a in "${ABS[@]}"; do ATTACH+=(--attach "$a"); done
create_out="$(gh issue create --repo "$REPO" --title "$TITLE" --body-file "$body" "${ATTACH[@]}")"
issue_url="$(printf '%s\n' "$create_out" | tail -n 1)"
issue_num="${issue_url##*/}"

urls="$(gh issue view "$issue_num" --repo "$REPO" --json body -q .body \
  | grep -o -E 'https://github\.com/user-attachments/assets/[0-9a-f-]{36}' || true)"

count="$(printf '%s\n' "$urls" | grep -c . || true)"
if [ "$count" -ne "${#ABS[@]}" ]; then
  echo "expected ${#ABS[@]} player URLs in $issue_url, found $count" >&2
  exit 1
fi

i=0
while IFS= read -r u; do
  printf '%s  %s\n' "${ABS[$i]}" "$u"
  i=$((i + 1))
done <<EOF
$urls
EOF

echo "uploaded on $issue_url" >&2
if [ "$CLOSE" -eq 1 ]; then
  gh issue close "$issue_num" --repo "$REPO" >/dev/null
  echo "closed $issue_url (verify the players still play)" >&2
fi
