#!/usr/bin/env bash
# Install Cursor Amnesia Kit into a target project's .cursor/ directory.
# Usage: ./install.sh /path/to/your/project
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${1:-}"

if [[ -z "$TARGET" ]]; then
  echo "Usage: $0 /path/to/your/project" >&2
  exit 1
fi
if [[ ! -d "$TARGET" ]]; then
  echo "Target project dir not found: $TARGET" >&2
  exit 1
fi

mkdir -p "$TARGET/.cursor/tools" "$TARGET/.cursor/rules"
cp "$SRC_DIR"/tools/*.py "$TARGET/.cursor/tools/"
cp "$SRC_DIR"/rules/*.mdc "$TARGET/.cursor/rules/"

echo "Installed:"
echo "  tools -> $TARGET/.cursor/tools/"
echo "  rules -> $TARGET/.cursor/rules/"
echo
echo "Optional: register the MCP server in $TARGET/.cursor/mcp.json (see README)."
echo "Done. Restart Cursor to pick up new rules/MCP."
