#!/usr/bin/env bash
# Non-destructive setup helper for hermes-avatar-switch.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
FRAMES_DIR="${HERMES_AVATAR_FRAMES:-$HERMES_HOME/avatar_frames}"
CONFIG_DST="$HERMES_HOME/avatar_switch.json"
LOG_DIR="$HERMES_HOME/logs"

mkdir -p "$FRAMES_DIR" "$LOG_DIR"
chmod +x "$REPO_DIR/avatar_switch.py" "$REPO_DIR/examples/convert_frames.sh"

if [[ ! -f "$CONFIG_DST" ]]; then
  cp "$REPO_DIR/config.example.json" "$CONFIG_DST"
  echo "Created config: $CONFIG_DST"
else
  echo "Config already exists (kept): $CONFIG_DST"
fi

echo "Frames directory: $FRAMES_DIR"
echo "Test with: python3 $REPO_DIR/avatar_switch.py --status"
echo "Watch with: python3 $REPO_DIR/avatar_switch.py --watch 2"
