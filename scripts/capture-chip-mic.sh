#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Record a clip from the Pi's XVF3800 microphone at 16 kHz mono, the format of the wake-word path.
#
# Usage:
#   bash scripts/capture-chip-mic.sh [seconds] [out.wav]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib.sh
. "${SCRIPT_DIR}/_lib.sh"
SECONDS_=${1:-10}
TS=$(date +%Y%m%d-%H%M%S)
OUT=${2:-captures/chip-mic-${TS}.wav}
PI="${PI_USER}@${PI_HOST}"

mkdir -p "$(dirname "$OUT")"

echo "Capturing ${SECONDS_}s from Pi chip mic (XVF3800) → ${OUT}"
echo "(make noise within the next ${SECONDS_} seconds)"

ssh "$PI" "arecord -D plughw:CARD=Array,DEV=0 -f S16_LE -r 16000 -c 1 -d ${SECONDS_} -t wav 2>/dev/null" > "$OUT"

python3 "${SCRIPT_DIR}/_wav_stats.py" --strict "$OUT"

echo "Wrote ${OUT}"
