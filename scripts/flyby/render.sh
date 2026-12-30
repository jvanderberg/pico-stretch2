#!/usr/bin/env bash
# Render the Pico Stretch 2 flyby from the KiCad board.
#
#   scripts/flyby/render.sh preview [workdir]   960x540, low samples, a few minutes
#   scripts/flyby/render.sh final   [workdir]   1920x1080, full samples
#
# Output: <workdir>/pico-stretch2-flyby-<quality>.mp4
# Requires: kicad-cli (KiCad >= 9), blender (>= 5), ffmpeg, python3 (Pillow is
# installed into <workdir>/venv on first run).

set -euo pipefail

QUALITY="${1:-preview}"
ROOT="$(cd "$(dirname "$0")/.." && cd .. && pwd)"
WORK="${2:-$ROOT/flyby-build}"
HERE="$ROOT/scripts/flyby"
KICAD_CLI="${KICAD_CLI:-/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli}"
JOBS="${JOBS:-3}"

case "$QUALITY" in
  preview) RES=960x540;   SAMPLES=12; CRF=20 ;;
  final)   RES=1920x1080; SAMPLES=40; CRF=15 ;;
  *) echo "usage: $0 preview|final [workdir]" >&2; exit 1 ;;
esac

OUT="$WORK/$QUALITY"
mkdir -p "$OUT"

if [[ ! -x "$WORK/venv/bin/python" ]]; then
  python3 -m venv "$WORK/venv"
  "$WORK/venv/bin/pip" -q install pillow
fi

echo ">> export board"
"$KICAD_CLI" pcb export glb -f --subst-models --include-tracks --include-pads --include-zones \
  --include-silkscreen --include-soldermask -o "$WORK/board.glb" "$ROOT/pico-stretch2.kicad_pcb" >/dev/null 2>&1

echo ">> bake"
rm -rf "$OUT/frames" "$OUT/comp"
blender -b --python "$HERE/build_scene.py" -- --glb "$WORK/board.glb" --out "$OUT" --res "$RES" --samples "$SAMPLES" >"$OUT/bake.log" 2>&1
N=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['frames'])" "$OUT/flyby.json")

echo ">> render $N frames in $JOBS jobs"
pids=()
for ((j = 0; j < JOBS; j++)); do
  a=$((j * N / JOBS + 1)); b=$(((j + 1) * N / JOBS))
  blender -b --python "$HERE/build_scene.py" -- --glb "$WORK/board.glb" --out "$OUT" --res "$RES" --samples "$SAMPLES" \
    --no-save --range "$a" "$b" >"$OUT/render-$j.log" 2>&1 &
  pids+=($!)
done
for p in "${pids[@]}"; do wait "$p"; done
[[ $(find "$OUT/frames" -name '*.png' | wc -l) -eq $N ]] || { echo "error: missing frames, see $OUT/render-*.log" >&2; exit 1; }

echo ">> callouts"
"$WORK/venv/bin/python" "$HERE/overlay.py" "$OUT/flyby.json" "$OUT/frames" "$OUT/comp" 10

echo ">> encode"
ffmpeg -loglevel error -y -framerate 30 -i "$OUT/comp/%04d.png" -c:v libx264 -preset slow -crf "$CRF" \
  -pix_fmt yuv420p -movflags +faststart "$WORK/pico-stretch2-flyby-$QUALITY.mp4"
echo "done: $WORK/pico-stretch2-flyby-$QUALITY.mp4"
