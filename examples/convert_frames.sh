#!/usr/bin/env bash
# Convert a video/GIF animation clip into a 256x256 animated WebP suitable for Conduit avatars.
# Usage: ./convert_frames.sh input.webm output.webp [fps=15] [size=256]
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <input_file> <output.webp> [fps] [size]" >&2
  exit 1
fi

INPUT="$1"
OUTPUT="$2"
FPS="${3:-15}"
SIZE="${4:-256}"

ffmpeg -y -i "$INPUT" \
  -vf "fps=${FPS},scale=${SIZE}:${SIZE}:force_original_aspect_ratio=increase,crop=${SIZE}:${SIZE}" \
  -c:v libwebp -loop 0 -preset default -q:v 75 -an \
  "$OUTPUT"
