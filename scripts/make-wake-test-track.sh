#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Make an audio track for wake-rate tests on the Pi (OpenAI TTS, with the Pi's API key) and pull it to
# the laptop. The track is N times the phrase with fixed gaps: played from a phone, it keeps your voice
# out of an A/B test.
#
# Usage:
#   bash scripts/make-wake-test-track.sh                      # default Jarvis
#   PHRASE="Hey Buddy" bash scripts/make-wake-test-track.sh
#   REPS=30 GAP_SEC=5 bash scripts/make-wake-test-track.sh
#
# Each phrase has its own directory, logs/wake-test-track/<phrase>/.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib.sh
. "${SCRIPT_DIR}/_lib.sh"
REPS="${REPS:-20}"
GAP_SEC="${GAP_SEC:-4}"
PHRASE="${PHRASE:-Jarvis}"
SLUG=$(echo "$PHRASE" | tr '[:upper:] ' '[:lower:]-')

LOCAL_PY="$REPO_ROOT/scripts/_make_wake_test_track.py"
OUT_LOCAL="$REPO_ROOT/logs/wake-test-track/${SLUG}"
REMOTE_OUT="/tmp/wake-test-track-${SLUG}"
mkdir -p "$OUT_LOCAL"

[[ -f "$LOCAL_PY" ]] || die "ERROR: $LOCAL_PY missing — repo state corrupted?"

scp -q "$LOCAL_PY" "${PI_USER}@${PI_HOST}:/tmp/_make_wake_test_track.py"
ssh_remote "sudo /opt/jasper/.venv/bin/python /tmp/_make_wake_test_track.py \
        --reps ${REPS} --gap-sec ${GAP_SEC} \
        --word '${PHRASE}' --out-dir '${REMOTE_OUT}'"

rsync -avz "${PI_USER}@${PI_HOST}:${REMOTE_OUT}/" "$OUT_LOCAL/"

echo ""
echo "Track ready (phrase='${PHRASE}', slug='${SLUG}'):"
echo "  $OUT_LOCAL/"
ls "$OUT_LOCAL/"
echo ""
echo "Next:"
echo "  1. AirDrop $OUT_LOCAL/wake-test-track.{m4a,wav} to your phone"
echo "     (rename to wake-test-track-${SLUG}.wav if you want both"
echo "     '${PHRASE}' and other tracks coexisting on your phone)"
echo "  2. Play it back at a consistent volume."
echo "  3. Record the playback with the chip mic, then score it offline:"
echo "     bash scripts/capture-chip-mic.sh <seconds> capture.wav"
echo "     python3 scripts/_offline_wake_count.py capture.wav --template $OUT_LOCAL/${SLUG}.wav"
