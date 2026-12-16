#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Run an ad-hoc Pi diagnostic inside a bounded transient systemd unit.
#
# This is the safe lane for memory-heavy or open-ended operator/Codex
# work on the Pi. It keeps the diagnostic killable and bounded so a
# bad script cannot starve the speaker's product daemons.
#
# Usage:
#   bash scripts/pi-run-diagnostic.sh -- /opt/jasper/.venv/bin/python - <<'PY'
#   print("hello from a bounded diagnostic")
#   PY
#
#   bash scripts/pi-run-diagnostic.sh -- bash -lc 'journalctl -b -1 -k | tail -80'
#
# Tunables:
#   JTS_DIAG_MEMORY_HIGH=256M
#   JTS_DIAG_MEMORY_MAX=384M
#   JTS_DIAG_MEMORY_SWAP_MAX=0
#   JTS_DIAG_RUNTIME_MAX=10min
#   JTS_DIAG_OOM_SCORE_ADJ=500
#   JTS_DIAG_CPU_WEIGHT=20
#   JTS_DIAG_IO_WEIGHT=20
#   JTS_DIAG_WORKDIR   (default: $HOME/jts of the SSH login, on the speaker)

set -euo pipefail

# shellcheck disable=SC1091
JTS_LIB_TARGET_OPTIONAL=1 . "$(dirname "$0")/_lib.sh"  # --help must not need a target

usage() {
    # Drop the SPDX license header (reuse inserts it at lines 2-6) so the
    # extracted doc block is the original prose, not the license text.
    sed '2,6d' "$0" | sed -n '2,/^$/p' | sed 's/^# \{0,1\}//' >&2
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    usage
    exit 0
fi
if [[ "${1:-}" == "--" ]]; then
    shift
fi
if [[ $# -eq 0 ]]; then
    usage
    exit 2
fi
jts_lib_require_target

MEMORY_HIGH="${JTS_DIAG_MEMORY_HIGH:-256M}"
MEMORY_MAX="${JTS_DIAG_MEMORY_MAX:-384M}"
MEMORY_SWAP_MAX="${JTS_DIAG_MEMORY_SWAP_MAX:-0}"
RUNTIME_MAX="${JTS_DIAG_RUNTIME_MAX:-10min}"
OOM_SCORE_ADJ="${JTS_DIAG_OOM_SCORE_ADJ:-500}"
CPU_WEIGHT="${JTS_DIAG_CPU_WEIGHT:-20}"
IO_WEIGHT="${JTS_DIAG_IO_WEIGHT:-20}"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
UNIT="jts-diagnostic-${TS}-$$"

props=(
    "--property=Description=JTS bounded diagnostic"
    "--property=MemoryAccounting=yes"
    "--property=MemoryHigh=${MEMORY_HIGH}"
    "--property=MemoryMax=${MEMORY_MAX}"
    "--property=MemorySwapMax=${MEMORY_SWAP_MAX}"
    "--property=RuntimeMaxSec=${RUNTIME_MAX}"
    "--property=OOMScoreAdjust=${OOM_SCORE_ADJ}"
    "--property=CPUWeight=${CPU_WEIGHT}"
    "--property=IOWeight=${IO_WEIGHT}"
)

prop_text="$(quote_args "${props[@]}")"
if [[ -n "${JTS_DIAG_WORKDIR:-}" ]]; then
    prop_text+=" $(quote_args "--property=WorkingDirectory=${JTS_DIAG_WORKDIR}")"
else
    # Expanded by the remote login shell: PI_USER's home, where deploy rsyncs.
    prop_text+=' "--property=WorkingDirectory=${HOME}/jts"'
fi

echo "Running bounded diagnostic on ${PI_USER}@${PI_HOST} as ${UNIT}.service" >&2
echo "  MemoryHigh=${MEMORY_HIGH} MemoryMax=${MEMORY_MAX} RuntimeMaxSec=${RUNTIME_MAX} OOMScoreAdjust=${OOM_SCORE_ADJ}" >&2

remote_systemd_run=(
    sudo
    systemd-run
    --pipe
    --wait
    --collect
    --quiet
    "--unit=${UNIT}"
)

remote_prefix="$(quote_args "${remote_systemd_run[@]}")"
# One shell layer, quoted once: the exec "$@" script is fixed constant
# text and every token of the caller's own "$@" is quoted exactly once
# -- no re-quoting an already-quoted blob (the bug #4708 / 609625f43
# fixed). scripts/fetch-pi-logs.sh's redaction keys on the literal
# "-- /usr/bin/bash -lc " text this always produces, to strip
# diagnostic command content from the Pi's sudo audit trail -- keep
# both in sync.
remote_tail="$(quote_args -- /usr/bin/bash -lc 'exec "$@"' _ "$@")"

exec ssh "${SSH_BATCH_OPTS[@]}" "${PI_USER}@${PI_HOST}" \
    "${remote_prefix} ${prop_text} ${remote_tail}"
