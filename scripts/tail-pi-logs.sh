#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Live-tail jasper logs from the Pi, redacted. Ctrl-C to stop.
#
# Usage:
#   bash scripts/tail-pi-logs.sh
#   bash scripts/tail-pi-logs.sh jasper-voice  # tail one unit
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib.sh
. "${SCRIPT_DIR}/_lib.sh"
# shellcheck disable=SC1091
. "${SCRIPT_DIR}/_diagnostic_redaction.sh"

# SYSTEMD_COLORS=0: with `-t`, journalctl colours its output, and the redactor can swallow a colour reset
# after a value.
if [[ $# -eq 0 ]]; then
    set -- 'jasper-*' librespot shairport-sync nqptp bluealsa bluealsa-aplay bt-agent
fi
units=()
for u in "$@"; do
    units+=(-u "$u")
done
remote_cmd="SYSTEMD_COLORS=0 $(quote_args journalctl -f --output=short-iso "${units[@]}")"

# A read loop, because GNU sed (-u) and BSD sed (-l) spell "unbuffered" differently. `2>&1` sends the
# remote stderr through the redactor too, and `|| [[ -n "$line" ]]` keeps a last line without a newline.
# `ssh -t` owns the remote pty, so Ctrl-C stops journalctl.
ssh -t "${PI_USER}@${PI_HOST}" "$remote_cmd" 2>&1 \
    | while IFS= read -r line || [[ -n "$line" ]]; do
        printf '%s\n' "$line" | redact_jasper_diagnostics
    done
