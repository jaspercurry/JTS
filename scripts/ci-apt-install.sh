#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Install apt packages in CI with bounded attempts, so a wedged mirror costs
# seconds instead of a job ceiling. See issue #2727 for the incident.
#
# Only the network part retries under the short mirror cap: a kill during
# `--download-only` leaves dpkg clean. The local unpack and triggers then run
# once from the cache (`--no-download`, so no mirror can stall it) under a
# longer cap, so no attempt follows a kill mid-dpkg. `timeout -k` sends TERM,
# then KILL after the grace, because apt can ignore TERM on socket I/O.
#
# Worst-case wall clock, which every caller's cap must exceed:
#   3 attempts x 2 network commands x (30 s + 10 s kill grace) = 240 s
#   + 2 sleeps x 5 s                                           =  10 s
#   + 1 local install x (80 s + 10 s)                          =  90 s
#   -----------------------------------------------------------------
#   = 340 s; the composite action and the rust job cap the call at 360 s.
# Keep that arithmetic true when changing any constant below.
#
# Remove the retry when apt-mirror hangs stop recurring in CI.

set -euo pipefail

ATTEMPTS=3
APT_TIMEOUT=30
LOCAL_TIMEOUT=80
KILL_GRACE=10
RETRY_SLEEP=5

if [ "$#" -eq 0 ]; then
    echo "usage: $0 <package>..." >&2
    exit 2
fi

# Runners are non-root with sudo; release containers already run as root
# without it.
as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
    else
        sudo "$@"
    fi
}

for attempt in $(seq 1 "$ATTEMPTS"); do
    # A vendor index the runner image ships (dl.google.com) can fail its hash
    # while the Ubuntu indexes refresh fine; the download is the verdict.
    as_root timeout -k "$KILL_GRACE" "$APT_TIMEOUT" apt-get update || true
    if as_root timeout -k "$KILL_GRACE" "$APT_TIMEOUT" \
            apt-get install -y --no-install-recommends --download-only "$@"; then
        as_root timeout -k "$KILL_GRACE" "$LOCAL_TIMEOUT" \
            apt-get install -y --no-install-recommends --no-download \
            -o DPkg::Lock::Timeout=30 "$@"
        echo "apt ok on download attempt ${attempt}/${ATTEMPTS}: $*"
        exit 0
    fi
    echo "apt download attempt ${attempt}/${ATTEMPTS} failed for: $*" >&2
    if [ "$attempt" -lt "$ATTEMPTS" ]; then
        sleep "$RETRY_SLEEP"
    fi
done

echo "apt download failed after ${ATTEMPTS} attempts: $*" >&2
exit 1
