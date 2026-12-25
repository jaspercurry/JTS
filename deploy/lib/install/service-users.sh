# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# shellcheck shell=bash
# The non-root service users and the JTS groups, for deploy/install.sh.

# jasper: the primary group of the daemons; owns their /run sockets and
#   /var/lib/jasper. jts-ring: reads /dev/shm/jts-ring.
# jasper-secrets: LLM keys and the Google tree. jasper-intsecrets: Home
#   Assistant and Spotify.
JASPER_SERVICE_GROUPS=(jasper jasper-secrets jasper-intsecrets jts-ring)

# Rows: user|useradd options|supplementary groups. dbus-daemon reads the grants
# for BlueZ (`bluetooth`) and bluealsa (`audio`, ADR-0455) from the user
# database. voice, mux and input hold `bluetooth` only here: their units would
# fail 216/GROUP on an image without bluez.
JASPER_SERVICE_USERS=(
    "jasper-voice|-M -g jasper|audio,jasper-secrets,jasper-intsecrets,bluetooth"
    "jasper-mux|-M -g jasper|audio,jasper-intsecrets,bluetooth"
    # input: /dev/input/event*.
    "jasper-input|-M -g jasper|input,bluetooth"
    # Not jasper-input: the microphone relay must not read the input devices.
    "jasper-usbmic|-M -g jasper|audio"
    # video: vcgencmd opens /dev/vcio.
    "jasper-control|-M -g jasper|systemd-journal,jasper-intsecrets,jts-ring,video"
    # One account for both wizard units: they share state files, the secrets
    # compartment and the restart broker's client list.
    "jasper-web|-M -g jasper|audio,systemd-journal,jasper-secrets,jasper-intsecrets,jts-ring,bluetooth"
    "jasper-recon|-M -g jasper|audio"
    "librespot|-M -g audio|"
    # The home holds the cargo registry cache.
    "jasper-build|-U -m -d /var/lib/jasper-build|"
)

create_jasper_service_users() {
    local group row user options groups
    for group in "${JASPER_SERVICE_GROUPS[@]}"; do
        getent group "${group}" >/dev/null 2>&1 || groupadd -r "${group}"
    done
    for row in "${JASPER_SERVICE_USERS[@]}"; do
        IFS='|' read -r user options groups <<<"${row}"
        if ! getent passwd "${user}" >/dev/null 2>&1; then
            # shellcheck disable=SC2086  # options is a list of words
            useradd -r -s /usr/sbin/nologin ${options} "${user}"
        fi
        # The bluez package makes this group, and `deps` runs after this step:
        # an image without bluez gets the membership on its next install.
        if [[ "${groups}" == *,bluetooth ]] && ! getent group bluetooth >/dev/null 2>&1; then
            groups="${groups%,bluetooth}"
        fi
        # Not in useradd, so that one path serves a new and an existing user.
        if [[ -n "${groups}" ]]; then
            usermod -aG "${groups}" "${user}"
        fi
        echo "  service user ${user}: ${groups:-no supplementary group}"
    done
}
