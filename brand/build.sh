#!/bin/sh
# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
# Rebuild the icon files from brand/homespeak.svg (the mark), brand/homespeak-small.svg (its 16/32 px drawing) and
# brand/homespeak-fullbleed.svg (square, for icons the system masks).
# Needs rsvg-convert (librsvg) and Python with Pillow (for the .ico). Output: src/homespeak/core/ui/ (the web page)
# and brand/out/ (copy that to homespeak-site).
set -e
cd "$(dirname "$0")"
OUT=out; UI=../src/homespeak/core/ui
mkdir -p "$OUT"
rsvg-convert -w 16 -h 16 homespeak-small.svg -o "$OUT/icon-16.png"
rsvg-convert -w 32 -h 32 homespeak-small.svg -o "$OUT/icon-32.png"
rsvg-convert -w 48 -h 48 homespeak.svg -o "$OUT/icon-48.png"
rsvg-convert -w 192 -h 192 homespeak.svg -o "$OUT/icon-192.png"
rsvg-convert -w 512 -h 512 homespeak.svg -o "$OUT/icon-512.png"
rsvg-convert -w 180 -h 180 homespeak-fullbleed.svg -o "$OUT/apple-touch-icon.png"
rsvg-convert -w 512 -h 512 homespeak-fullbleed.svg -o "$OUT/icon-maskable-512.png"
python3 - "$OUT" <<'PY'
import sys
from PIL import Image
d = sys.argv[1]
imgs = [Image.open(f"{d}/icon-{n}.png").convert("RGBA") for n in (16, 32, 48)]
imgs[2].save(f"{d}/favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)], append_images=imgs[:2])
PY
cp homespeak.svg "$OUT/icon.svg"
cp "$OUT"/icon.svg "$OUT"/favicon.ico "$OUT"/icon-32.png "$OUT"/icon-192.png "$OUT"/icon-512.png \
   "$OUT"/icon-maskable-512.png "$OUT"/apple-touch-icon.png "$UI/"
echo "icons in $OUT and $UI"
