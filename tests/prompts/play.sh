#!/bin/sh
# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
# Play test prompts through the default audio output.
# usage: tests/prompts/play.sh NAME...   (e.g. what-time stop)
#        tests/prompts/play.sh all
set -eu
dir=$(dirname "$0")
[ $# -ge 1 ] || { echo "usage: play.sh all | NAME..." >&2; ls "$dir"/*.wav >&2; exit 2; }
if [ "$1" = all ]; then
    set -- hesitant-time mumbled-math play-ocean-noise stop-the-sound
fi
player=$(command -v paplay || command -v aplay)
for n in "$@"; do
    echo "$n"
    "$player" "$dir/$n.wav"
    sleep 1
done
