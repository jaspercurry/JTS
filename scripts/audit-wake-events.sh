#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Audit a wake-event corpus that scripts/fetch-wake-events.sh pulled. Reports, for each WAV, its format,
# duration and near-silence; for each event with both legs, AEC ON against AEC OFF (duration, RMS, lag);
# and how many rows fill each database column, which shows a field that is never written.
#
# Usage:
#   bash scripts/audit-wake-events.sh                          # wake-events/latest
#   bash scripts/audit-wake-events.sh wake-events/20260521T215308Z

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/_lib.sh
JTS_LIB_TARGET_OPTIONAL=1 . "${SCRIPT_DIR}/_lib.sh"  # analyses a local corpus; never targets a speaker
TARGET="${1:-${REPO_ROOT}/wake-events/latest}"

PY="$(resolve_repo_python)"
if [[ -z "${PYTHON:-}" && "$PY" == "python3" ]]; then
    echo "WARN: no venv with numpy/scipy found; falling back to python3" >&2
fi

exec "$PY" "${REPO_ROOT}/scripts/_audit_wake_events.py" "$TARGET"
