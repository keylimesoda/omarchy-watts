#!/usr/bin/env bash
set -euo pipefail

SKILL_NAME="battery-efficiency"
SOURCE_PATH="$(readlink -f -- "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(cd -- "$(dirname -- "$SOURCE_PATH")" && pwd -P)"
SKILL_SRC="$SCRIPT_DIR/skills/$SKILL_NAME"

# Matches Omarchy's shared + per-agent skill discovery layout.
TARGETS=(
  "$HOME/.agents/skills/$SKILL_NAME"
  "$HOME/.claude/skills/$SKILL_NAME"
  "$HOME/.codex/skills/$SKILL_NAME"
  "$HOME/.gemini/config/skills/$SKILL_NAME"
)

usage() {
  cat <<USAGE
Usage: $(basename "$0") [--uninstall] [--copy]

Install or remove the '$SKILL_NAME' agent skill for local coding agents
(shared ~/.agents/skills plus Claude, Codex, and Gemini/Antigravity).

Options:
  --copy       Copy the skill files instead of creating symlinks.
  --uninstall  Remove installed links/copies of '$SKILL_NAME'.
  -h, --help   Show this help text.
USAGE
}

MODE="link"
ACTION="install"

while (( $# > 0 )); do
  case "$1" in
    --copy)
      MODE="copy"
      shift
      ;;
    --uninstall)
      ACTION="uninstall"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ "$ACTION" == "uninstall" ]]; then
  removed=0
  for target in "${TARGETS[@]}"; do
    if [[ -L "$target" ]]; then
      rm -f "$target"
      echo "Removed symlink: $target"
      removed=$((removed + 1))
    elif [[ -d "$target" && -f "$target/SKILL.md" ]]; then
      rm -rf "$target"
      echo "Removed copy: $target"
      removed=$((removed + 1))
    fi
  done
  if (( removed == 0 )); then
    echo "Nothing to remove: '$SKILL_NAME' is not installed."
  fi
  exit 0
fi

if [[ ! -f "$SKILL_SRC/SKILL.md" ]]; then
  echo "Skill source not found at: $SKILL_SRC" >&2
  exit 1
fi

for target in "${TARGETS[@]}"; do
  parent="$(dirname "$target")"
  agent_root="$(dirname "$parent")"

  # Always create ~/.agents/skills; for agent-specific dirs, install if the
  # agent's config directory already exists (or its skills dir already exists).
  if [[ "$parent" != "$HOME/.agents/skills" && ! -d "$agent_root" && ! -d "$parent" ]]; then
    continue
  fi

  mkdir -p "$parent"
  if [[ -L "$target" ]]; then
    rm -f "$target"
  elif [[ -e "$target" ]]; then
    echo "Skipping $target (existing non-symlink path; remove it or run --uninstall first)" >&2
    continue
  fi

  if [[ "$MODE" == "copy" ]]; then
    cp -R "$SKILL_SRC" "$target"
    echo "Copied skill to: $target"
  else
    ln -s "$SKILL_SRC" "$target"
    echo "Linked skill: $target -> $SKILL_SRC"
  fi
done

echo ""
echo "Done. Start a new agent session and ask it to audit your laptop's battery efficiency."
