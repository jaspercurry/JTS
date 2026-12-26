#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# The closing jasper-doctor summary for deploy/install.sh.

# See ADR-0242 for both properties. Raise MemoryMax=96M when the journal shows an OOM kill
# of this transient run-u*.service unit (report_oom_collateral in the deploy lists it).
run_doctor_summary() {
    echo; echo "=== jasper-doctor --core ==="
    local rc=0
    systemd-run --quiet --wait --pipe --collect \
        -p MemoryMax=96M -p RuntimeMaxSec=60 \
        /opt/jasper/.venv/bin/jasper-doctor --core || rc=$?
    jasper_install_log "event=install.doctor_core rc=${rc}"
    return "${rc}"
}

# Advisory (ADR-0242): the result is logged and does not stop the install. Remove this
# wrapper when the core doctor becomes a gate.
run_doctor_summary_advisory() {
    run_doctor_summary || true
}
