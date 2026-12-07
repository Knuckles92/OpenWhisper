#!/usr/bin/env bash
# Rebuild every option page, then its screenshot and video, the tour and the overview sheet.
# Needs python3, node with Playwright, ffmpeg, and the Inter font (set FONT to its .otf/.ttf).
set -euo pipefail
cd "$(dirname "$0")"
FONT="${FONT:-/usr/share/fonts/opentype/inter/Inter-SemiBold.otf}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
mkdir -p ../screenshots ../videos "$WORK/frames"

python3 build.py ${CANVAS_ROOT:+"$CANVAS_ROOT"}
node capture.js ../options ../screenshots "$WORK/frames"

tiles=()
i=0
for dir in "$WORK"/frames/*/; do
  name="$(basename "$dir")"
  label="$(python3 -c "import build,sys; o=build.OPTIONS[int(sys.argv[1])]; print(o[0]+' · '+o[3])" "$i")"
  printf '%s' "$label" > "$WORK/label.txt"
  ffmpeg -loglevel error -y -framerate 24 -i "$dir/f_%04d.jpg" -c:v libx264 -crf 23 -preset slow \
    -pix_fmt yuv420p -movflags +faststart -an "../videos/$name.mp4"
  # Five seconds of each for the tour, starting before the first staged request lands.
  ffmpeg -loglevel error -y -framerate 24 -start_number 37 -i "$dir/f_%04d.jpg" -frames:v 120 \
    -vf "pad=1180:836:0:56:color=0x0b0b0c,drawtext=fontfile=$FONT:textfile=$WORK/label.txt:fontcolor=white:fontsize=24:x=24:y=16" \
    -c:v libx264 -crf 23 -preset slow -pix_fmt yuv420p -an "$WORK/tour_$i.mp4"
  echo "file '$WORK/tour_$i.mp4'" >> "$WORK/tour.txt"
  ffmpeg -loglevel error -y -i "../screenshots/$name.png" \
    -vf "scale=1180:780,pad=1180:836:0:56:color=0x0b0b0c,drawtext=fontfile=$FONT:textfile=$WORK/label.txt:fontcolor=white:fontsize=26:x=20:y=14,scale=900:-1,pad=920:658:10:10:color=0x0b0b0c" \
    "$WORK/tile_$i.png"
  tiles+=(-i "$WORK/tile_$i.png")
  i=$((i + 1))
done
ffmpeg -loglevel error -y -f concat -safe 0 -i "$WORK/tour.txt" -c copy -movflags +faststart ../videos/00-tour-all-ten.mp4
ffmpeg -loglevel error -y "${tiles[@]}" -filter_complex \
  "[0][1]hstack[a];[2][3]hstack[b];[4][5]hstack[c];[6][7]hstack[d];[8][9]hstack[e];[a][b][c][d][e]vstack=inputs=5" ../overview.png
echo "done"
