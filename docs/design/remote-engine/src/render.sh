#!/usr/bin/env bash
# Rebuild the screenshots, videos and comparison sheets from ../prototype.html.
# Needs node with Playwright, ffmpeg and the Inter font. The today-*.png files are captures of the app and are not rebuilt.
set -euo pipefail
cd "$(dirname "$0")"
FONT="${FONT:-/usr/share/fonts/opentype/inter/Inter-SemiBold.otf}"
WORK="${WORK:-$(mktemp -d)}"
names=(a-routing-board b-computers c-tidy-list d-patch-bay)
if [ -z "${SKIP_CAPTURE:-}" ]; then
  pids=(); node shots.js 2 & pids+=($!)
  for o in a b c d; do node video.js "$o" "$WORK/fr-$o" & pids+=($!); done
  for p in "${pids[@]}"; do wait "$p"; done
fi
pids=()
for n in "${names[@]}"; do
  ffmpeg -loglevel error -y -framerate 24 -i "$WORK/fr-${n:0:1}/f_%04d.jpg" -c:v libx264 -threads 1 -crf 22 -preset medium \
    -pix_fmt yuv420p -movflags +faststart -an "../videos/$n.mp4" & pids+=($!)
done
for p in "${pids[@]}"; do wait "$p"; done
for n in "${names[@]}"; do echo "file '$(realpath "../videos/$n.mp4")'"; done > "$WORK/all.txt"
ffmpeg -loglevel error -y -f concat -safe 0 -i "$WORK/all.txt" -c copy -movflags +faststart ../videos/00-all-four.mp4
sheet() { # out, then label=file pairs, two to a row
  local out="$1" in=() f="" l="" i=0; shift
  for x in "$@"; do
    printf '%s' "${x%%=*}" > "$WORK/l$i.txt"; in+=(-i "../screenshots/${x#*=}.png")
    f+="[$i]scale=1040:760,pad=1080:832:20:62:color=0x0b0b0c,drawtext=fontfile=$FONT:textfile=$WORK/l$i.txt:fontcolor=white:fontsize=26:x=22:y=20[p$i];"; i=$((i + 1))
  done
  for ((r = 0; r < i; r += 2)); do f+="[p$r][p$((r + 1))]hstack[r$r];"; l+="[r$r]"; done
  ffmpeg -loglevel error -y "${in[@]}" -filter_complex "$f${l}vstack=inputs=$((i / 2))" "../$out"
}
sheet before-after.png "Today, using a host=today-client" "Today, being the host=today-host" \
  "A. Routing board, using a host=a-routing-board-client" "A. Routing board, being the host=a-routing-board-host"
sheet overview.png "A. Routing board=a-routing-board-client" "A. As the host=a-routing-board-host" "B. Computers=b-computers-client" "B. As the host=b-computers-host" \
  "C. Tidy list=c-tidy-list-client" "C. As the host=c-tidy-list-host" "D. Patch bay=d-patch-bay-client" "D. As the host=d-patch-bay-host"
