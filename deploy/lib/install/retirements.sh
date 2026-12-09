#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Reader-less files from earlier installs. REMOVAL CONDITION: every
# box has taken one install after this lands. build-sandbox.sh remains live:
# deploy/bin/jasper-contained-build sources it alone.
JASPER_RETIRED_FILES=(
    "/etc/systemd/system/jasper-dongle-recover.service"
    "/etc/systemd/system/jasper-headphone-monitor.service"
    "/etc/systemd/system/multi-user.target.wants/jasper-headphone-monitor.service"
    "/usr/local/bin/jasper-headphone-monitor"
    "/etc/systemd/system/jasper-usbgadget-forensics.path"
    "/etc/systemd/system/jasper-usbgadget-forensics.service"
    "/etc/systemd/system/multi-user.target.wants/jasper-usbgadget-forensics.path"
    "/var/lib/jasper/usb_gadget_forensics.env"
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
    "/usr/local/lib/jasper/jasper-core-graph-park-units.sh"
    "/usr/local/lib/jasper/jasper-apple-dongle.sh"
    "/var/lib/jasper/wake_corpus_bridge.env"
    "/var/lib/jasper/control_token"
    "/etc/systemd/system/jasper-turntable-autostop@.service"
    "/etc/udev/rules.d/99-jasper-turntable-autostop.rules"
)

retire_leftovers() {
    rm -f -- "${JASPER_RETIRED_FILES[@]}" || true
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
