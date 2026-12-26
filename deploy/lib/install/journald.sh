#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Persistent journald storage for deploy/install.sh.

install_journald_persistent_storage() {
    # Raspberry Pi OS forces Storage=volatile (40-rpi-volatile-storage.conf). A watchdog
    # reset of a wedged box would then wipe the evidence. The drop-in caps the size, to
    # bound the SD-card writes.
    install -d -m 0755 /etc/systemd/journald.conf.d
    install -m 0644 \
        "${REPO_DIR}/deploy/journald/50-jts-persistent-storage.conf" \
        /etc/systemd/journald.conf.d/50-jts-persistent-storage.conf
    systemctl restart systemd-journald
    # systemd-journal-flush.service runs only at boot; without this the running system
    # writes to /var/log/journal/ only after a reboot.
    journalctl --rotate >/dev/null 2>&1 || true
    journalctl --flush >/dev/null 2>&1 || true
}
