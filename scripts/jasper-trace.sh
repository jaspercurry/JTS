#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Live tail of the event lines of every JTS daemon, until Ctrl-C. PATTERN also has a few log strings
# without an `event=`.
#
# Usage:
#   bash scripts/jasper-trace.sh                # last 5 min, follow
#   SINCE='1 hour ago' bash scripts/jasper-trace.sh
#   PI_HOST=192.168.1.42 bash scripts/jasper-trace.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib.sh
. "${SCRIPT_DIR}/_lib.sh"
SINCE="${SINCE:-5 minutes ago}"

PATTERN='event=|wake detected|turn ended|source transition|preempting|active source'

# journalctl expands the unit glob; grep filters before logs cross SSH.
remote_cmd="$(quote_args journalctl --output=short-iso -f --since "$SINCE" -u 'jasper-*') \
    | $(quote_args grep --line-buffered -E "$PATTERN")"

exec ssh "${SSH_BATCH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "${remote_cmd}"
