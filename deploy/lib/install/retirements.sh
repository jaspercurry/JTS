#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Reader-less files and directories from earlier installs. REMOVAL
# CONDITION: every box has taken one install after this lands.
JASPER_RETIRED_FILES=(
    "/usr/local/lib/jasper/install/env-migrations.sh"
    "/usr/local/lib/jasper/install/first-party-runtime.sh"
    "/usr/local/lib/jasper/install/memory-resilience.sh"
    "/usr/local/lib/jasper/install/model-staging.sh"
    "/usr/local/lib/jasper/install/python-runtime.sh"
    "/usr/local/lib/jasper/install/renderers.sh"
    "/usr/local/lib/jasper/install/ring-platform.sh"
    "/usr/local/lib/jasper/install/rust-daemons.sh"
    "/usr/local/lib/jasper/install/service-users.sh"
    "/usr/local/lib/jasper/install/systemd-units.sh"
    "/usr/local/lib/jasper/install/web-assets.sh"
    "/usr/local/lib/jasper/install"
    "/usr/local/sbin/jasper-contained-build"
    "/etc/systemd/system/jasper-enhanced-aec-install.service"
    "/etc/systemd/system/jasper-enhanced-aec-reconcile.path"
    "/etc/systemd/system/multi-user.target.wants/jasper-enhanced-aec-install.service"
    "/etc/systemd/system/multi-user.target.wants/jasper-enhanced-aec-reconcile.path"
    "/var/lib/jasper/enhanced-aec-intent.json"
    "/var/lib/jasper/enhanced-aec-install.json"
    "/var/lib/jasper/.enhanced-aec-state.lock"
    "/var/lib/jasper-enhanced-aec"
    "/opt/jasper/.cache/enhanced-aec"
    "/opt/jasper/.cache/webrtc-aec3-v2"
    /opt/jasper/.venv/lib/python3*/site-packages/jasper_aec3/_aec3_v2*.so
    "/usr/local/lib/jasper/jasper-core-graph-park-units.sh"
    "/usr/local/lib/jasper/jasper-apple-dongle.sh"
    "/var/lib/jasper/wake_corpus_bridge.env"
)

retire_leftovers() {
    rm -rf -- "${JASPER_RETIRED_FILES[@]}" || true
}

# The private CA, server cert and :443 server of the deleted browser-mic
# measurement pages. REMOVAL CONDITION: every box has taken one install after
# this lands.
JASPER_RETIRED_TLS_PATHS=(
    "/etc/nginx/snippets/jts-tls-server.conf"
    "/etc/nginx/ssl/jts.local.crt"
    "/etc/nginx/ssl/jts.local.key"
    "/usr/share/jasper-web/jts-root-ca.crt"
    "/var/lib/jasper/ca"
)

retire_tls_leftovers() {
    rm -rf -- "${JASPER_RETIRED_TLS_PATHS[@]}"
    rmdir /etc/nginx/ssl 2>/dev/null || true
}
