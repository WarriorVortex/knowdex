#!/bin/sh
set -eu

usage() {
  cat <<'EOF'
Install the knowdex knowledge-base skill into an agent skills directory.

Usage:
  sh skills/install.sh [--force] TARGET_DIR

TARGET_DIR is the skills directory of your agent, for example:
  OpenCode:     "$HOME/.config/opencode/skills"
  Claude Code:  "$HOME/.claude/skills"
  Generic:      "/path/to/agent/skills"

The skill is copied to TARGET_DIR/knowledge-base.
Use --force to overwrite an existing installation.
EOF
}

FORCE=0
TARGET=""
while [ $# -gt 0 ]; do
  case "$1" in
    -f|--force)
      FORCE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      if [ -n "$TARGET" ]; then
        echo "only one TARGET_DIR is allowed" >&2
        exit 2
      fi
      TARGET="$1"
      shift
      ;;
  esac
done

if [ -z "$TARGET" ]; then
  usage >&2
  exit 2
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SOURCE="$SCRIPT_DIR/knowledge-base"

if [ ! -f "$SOURCE/SKILL.md" ]; then
  echo "skill source not found: $SOURCE/SKILL.md" >&2
  exit 1
fi

DEST="$TARGET/knowledge-base"

if [ -e "$DEST" ] && [ "$FORCE" -ne 1 ]; then
  echo "destination already exists: $DEST (use --force to overwrite)" >&2
  exit 1
fi

mkdir -p "$TARGET"
rm -rf "$DEST"
cp -R "$SOURCE" "$DEST"

echo "installed: $DEST"
echo "next: run 'knowdex version' and 'knowdex parsers --json'"
