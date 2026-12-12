#!/usr/bin/env bash
# Batch-convert captured WAVs.
# Usage: ./convert.sh [flac|ogg] [--normalize]
#   --normalize  peak-normalize each file to -1.5 dBTP before converting
#                (rescues recordings made with the Spotify slider turned down)
set -euo pipefail
FMT="flac"; NORM=0
for a in "$@"; do
  case "$a" in
    --normalize) NORM=1;;
    flac|ogg) FMT="$a";;
    *) echo "unknown arg: $a"; exit 1;;
  esac
done
DIR="$(cd "$(dirname "$0")" && pwd)"
OUT="$DIR/captures-$FMT"; mkdir -p "$OUT"
shopt -s nullglob
for f in "$DIR"/captures/*.wav; do
  base=$(basename "${f%.wav}")
  AF=""
  if [ "$NORM" = "1" ]; then
    MV=$(bin/ffmpeg -i "$f" -af volumedetect -f null - 2>&1 | awk '/max_volume/{print $NF}' || true)
    GAIN=$(python3 -c "
mv=float('$MV') if '$MV' else -999.0
print('' if mv < -60 else round(-1.5-mv, 2))" 2>/dev/null || true)
    [ -n "$GAIN" ] && AF="-af volume=${GAIN}dB"
  fi
  case $FMT in
    flac) bin/ffmpeg -nostdin -loglevel error -y -i "$f" $AF -compression_level 8 "$OUT/$base.flac";;
    ogg)  bin/ffmpeg -nostdin -loglevel error -y -i "$f" $AF -c:a libvorbis -q:a 6 "$OUT/$base.ogg";;
  esac
  echo "converted: $base.$FMT${AF:+ (normalized)}"
done
echo "Done -> $OUT"
