#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# librespot, nqptp, shairport-sync, bluez and the boot and Wi-Fi settings of a
# headless speaker, for deploy/install.sh.

install_renderers() {
    # Before the AirPlay and BlueZ configs, which take the name from it.
    seed_speaker_name_env

    # The librespot project ships no binaries, and a cargo build takes 20+ minutes
    # on a Pi. JTS runs its own unit, not the raspotify one.
    if ! pinned_binary_current /usr/bin/librespot "${RASPOTIFY_SHA256}" \
            "${LIBRESPOT_VERSION}" --version; then
        echo "Installing librespot via raspotify ${RASPOTIFY_VERSION}..."
        local tmpdir
        tmpdir="$(mktemp -d)"
        curl -fsSL --retry 3 --retry-connrefused --max-time 300 \
            -o "${tmpdir}/raspotify.deb" "${RASPOTIFY_URL}"
        echo "${RASPOTIFY_SHA256}  ${tmpdir}/raspotify.deb" | sha256sum -c -
        # A rolled-back pin is a downgrade.
        DEBIAN_FRONTEND=noninteractive apt install -y --allow-downgrades "${tmpdir}/raspotify.deb"
        stamp_pinned_binary /usr/bin/librespot "${RASPOTIFY_SHA256}"
        rm -rf "${tmpdir}"
        systemctl disable --now raspotify.service 2>/dev/null || true
        echo "  Installed /usr/bin/librespot ($(librespot --version 2>&1 | head -1 || echo unknown))"
    fi
    install -m 0755 \
        "${REPO_DIR}/deploy/bin/jasper-librespot-event" \
        /usr/local/bin/jasper-librespot-event

    if ! pinned_binary_current /usr/local/bin/nqptp "${NQPTP_SHA256}" \
            "${NQPTP_VERSION}" -V; then
        echo "Building nqptp from source..."
        local tmpdir
        tmpdir="$(mktemp -d)"
        fetch_verified_source_archive \
            "${NQPTP_ARCHIVE_URL}" \
            "${NQPTP_SHA256}" \
            "${tmpdir}/nqptp" \
            "nqptp (${NQPTP_COMMIT})"
        (
            cd "${tmpdir}/nqptp" || exit 1
            autoreconf -fi
            ./configure --with-systemd-startup
            run_contained_build "nqptp" -- \
                make -j"$(build_sandbox_jobs "${BUILD_SANDBOX_KB_PER_JOB_C}")"
            make install
        )
        stamp_pinned_binary /usr/local/bin/nqptp "${NQPTP_SHA256}"
        rm -rf "${tmpdir}"
        echo "  Installed /usr/local/bin/nqptp"
    fi

    # Debian's package is AirPlay 1 only. `-V` prints "<version>-AirPlay2-smi10-...".
    local need_build=0
    if [[ ! -x /usr/local/bin/shairport-sync ]]; then
        need_build=1
    elif [[ "$(/usr/local/bin/shairport-sync -V 2>&1 | head -1)" != "${SHAIRPORT_SYNC_VERSION}-"* ]]; then
        need_build=1
    elif ! /usr/local/bin/shairport-sync -V 2>&1 | grep -q "AirPlay2"; then
        need_build=1
    fi
    if [[ "$need_build" == "1" ]]; then
        echo "Building shairport-sync ${SHAIRPORT_SYNC_VERSION} with AirPlay 2..."
        # The old binary serves until the new one is built.
        local tmpdir
        tmpdir="$(mktemp -d)"
        fetch_verified_source_archive \
            "${SHAIRPORT_SYNC_ARCHIVE_URL}" \
            "${SHAIRPORT_SYNC_SHA256}" \
            "${tmpdir}/sps" \
            "shairport-sync ${SHAIRPORT_SYNC_VERSION} (${SHAIRPORT_SYNC_COMMIT})"
        (
            cd "${tmpdir}/sps" || exit 1
            autoreconf -fi
            ./configure --sysconfdir=/etc \
                --with-alsa --with-soxr --with-avahi \
                --with-ssl=openssl \
                --with-airplay-2 \
                --with-metadata --with-dbus-interface \
                --with-mpris-interface
            run_contained_build "shairport-sync" -- \
                make -j"$(build_sandbox_jobs "${BUILD_SANDBOX_KB_PER_JOB_C}")"
        )
        # Remove and not purge: that keeps /etc/shairport-sync.conf.
        systemctl stop shairport-sync 2>/dev/null || true
        apt-get remove -y shairport-sync 2>/dev/null || true
        (
            cd "${tmpdir}/sps" || exit 1
            # Its unit-file step can fail on Trixie after the binary is in place.
            make install || true
        )
        rm -rf "${tmpdir}"
        echo "  Installed /usr/local/bin/shairport-sync"
    fi

    # Only the Debian package makes this user.
    if ! getent group shairport-sync >/dev/null 2>&1; then
        groupadd -r shairport-sync
    fi
    if ! getent passwd shairport-sync >/dev/null 2>&1; then
        useradd -r -M -s /usr/sbin/nologin -g shairport-sync -G audio shairport-sync
    fi

    # The unit's ExecStartPre renders the template again on every start.
    install -m 0644 \
        "${REPO_DIR}/deploy/shairport-sync.conf.template" \
        /etc/shairport-sync.conf.template
    install -m 0755 \
        "${REPO_DIR}/deploy/bin/jasper-apply-airplay-mode" \
        /usr/local/sbin/jasper-apply-airplay-mode
    # The template's volume hook (ADR-0206).
    install -m 0755 \
        "${REPO_DIR}/deploy/bin/jasper-airplay-volume" \
        /usr/local/sbin/jasper-airplay-volume
    # Seed the first-start config with the repo script and its matching lib.
    bash "${REPO_DIR}/deploy/bin/jasper-apply-airplay-mode"

    bash "${REPO_DIR}/deploy/configure-bluez.sh"
}

reconcile_headless_boot_config() {
    # The desktop defaults reserve 64 MB of gpu_mem and 256 MB of CMA, which a
    # 415 MB Zero 2 W cannot spare. cma-64 is the smallest size that vc4-kms-v3d
    # documents. A Pi 5 ignores gpu_mem and has 64 MB of CMA already.
    local cfg="${JTS_BOOT_CONFIG_FILE:-/boot/firmware/config.txt}"
    if [[ ! -f "$cfg" ]]; then
        echo "  $cfg not present; skipping headless boot reconciliation."
        return 0
    fi
    # The block goes first: reconcile_usb_data_role keeps its own block last. An
    # overlay line with other parameters stays as it is. No `sed -i`: BSD sed
    # differs. Every failure leaves the file as packaged.
    local tmp mode
    if ! tmp="$(mktemp "${cfg}.jts.XXXXXX" 2>/dev/null)"; then
        echo "  WARN: could not stage a $cfg rewrite; boot config left as packaged."
        return 0
    fi
    if ! {
        cat <<'EOF'
# BEGIN JTS HEADLESS BOOT
# JTS install — headless speaker: no desktop, no HDMI audio. The bare
# dtoverlay= returns dtparam scope to the base DTB, which a preceding
# overlay line would otherwise capture. Reboot required to apply.
[all]
gpu_mem=16
dtoverlay=
dtparam=audio=off
# END JTS HEADLESS BOOT
EOF
        sed -E \
            -e '/^[[:space:]]*# BEGIN JTS HEADLESS BOOT[[:space:]]*$/,/^[[:space:]]*# END JTS HEADLESS BOOT[[:space:]]*$/d' \
            -e '/^[[:space:]]*gpu_mem(_256|_512|_1024)?=[0-9]+[[:space:]]*(#.*)?$/d' \
            -e '/^[[:space:]]*dtparam=audio(=[A-Za-z0-9]+)?[[:space:]]*(#.*)?$/d' \
            -e 's/^([[:space:]]*dtoverlay=vc4-kms-v3d)(,cma-[A-Za-z0-9]+)?([[:space:]]+#.*)?[[:space:]]*$/\1,cma-64\3/' \
            "$cfg"
    } > "$tmp"; then
        rm -f "$tmp"
        echo "  WARN: could not rewrite $cfg; boot config left as packaged."
        return 0
    fi
    if cmp -s "$tmp" "$cfg"; then
        rm -f "$tmp"
        return 0
    fi
    # The firmware partition is vfat with no journal, and a reboot comes next.
    mode="$(stat -c '%a' "$cfg" 2>/dev/null || stat -f '%Lp' "$cfg" 2>/dev/null || true)"
    if ! { chmod "${mode:-644}" "$tmp" && mv -f "$tmp" "$cfg"; }; then
        rm -f "$tmp"
        echo "  WARN: could not publish $cfg; boot config left as packaged."
        return 0
    fi
    sync
    echo "  headless boot directives written to $cfg (reboot required to apply)."
}

reconcile_usb_data_role() {
    # A Zero's one OTG port is host (USB DAC) or peripheral (USB input). The
    # Python resolver decides from the board and the configured I2S DAC overlay,
    # never from what is plugged in now.
    local cfg="${JTS_BOOT_CONFIG_FILE:-/boot/firmware/config.txt}"
    if [[ ! -f "$cfg" ]]; then
        echo "  $cfg not present; skipping USB data-role reconciliation."
        return 0
    fi
    if grep -qE '^[[:space:]]*usb_max_current_enable=1' "$cfg"; then
        echo "  usb_max_current_enable already present in $cfg."
    else
        cat >> "$cfg" <<'EOF'

# JTS install — allow full USB current without 5A PD confirmation so a Pi 5
# gadget box boots when powered through a USB-C power/data splitter (which
# doesn't pass PD negotiation). No-op with a normal PD supply; safe with a
# capable supply — undervoltage protection still guards a marginal one.
# Reboot required to take effect. See reconcile_usb_data_role().
[all]
usb_max_current_enable=1
EOF
        echo "  usb_max_current_enable=1 added to $cfg (reboot required to apply)."
    fi

    # Last in the file, so that the parser sees one final [all] decision.
    local python="${JASPER_SYSTEM_PYTHON:-python3}"
    # Not fatal: exit 74 already wrote the file, and the boot service runs this
    # again.
    PYTHONPATH="${REPO_DIR}" "$python" -m jasper.cli.usb_port_role \
        --reconcile-boot \
        --model-file "${JASPER_PI_MODEL_FILE:-/proc/device-tree/model}" \
        --boot-config "$cfg" \
        --udc-class-dir "${JASPER_UDC_CLASS_DIR:-/sys/class/udc}" ||
        echo "event=install.usb_role_reconcile_incomplete status=$?" >&2
}

tune_wifi_for_airplay() {
    # powersave 2 = off: radio sleeps stall AirPlay 2's UDP, which has no
    # retransmit. autoconnect-retries 0 = for ever. ipv6 link-local keeps fast
    # .local resolution on iOS and macOS.
    if ! command -v nmcli >/dev/null 2>&1; then
        echo "  nmcli not present; skipping WiFi power-save tweak."
        return 0
    fi
    local wlan_conn
    wlan_conn=$(nmcli -t -f NAME,DEVICE c show --active 2>/dev/null \
        | awk -F: '$2=="wlan0" {print $1; exit}')
    if [[ -z "$wlan_conn" ]]; then
        echo "  no active wlan0 connection; skipping WiFi power-save tweak."
        return 0
    fi
    nmcli c modify "$wlan_conn" \
        connection.autoconnect yes \
        connection.autoconnect-retries 0 \
        802-11-wireless.powersave 2 \
        ipv6.method link-local \
        2>/dev/null || true
    # Some brcmfmac variants refuse this; the change then waits for a reconnect.
    nmcli dev reapply wlan0 2>/dev/null || true
    echo "  WiFi power-save disabled, autoconnect retries set to forever, and link-local IPv6 enabled on connection '$wlan_conn'."
}
