#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Place, enable, park and restart the systemd units, for deploy/install.sh.

# shellcheck source=deploy/lib/jasper-core-graph-park-units.sh
source "${REPO_DIR}/deploy/lib/jasper-core-graph-park-units.sh"

WIZARD_UNITS=(
    jasper-web
    jasper-correction-web
)

OUTPUTD_FAILURE_PARK_RECORD="/run/jasper-outputd-failure-reconcile.park"

# Keeps the fan-in coupling pass out of the core-graph park. The pass holds the
# lock (jasper.route.coupling.ENTRY_LOCK_PATH) across its broker restarts. The
# drop-in refuses a new manual start, whose Wants= start the graph daemons
# before the lock; a runtime mask loses to the unit's file in /etc.
FANIN_COUPLING_ENTRY_LOCK="/run/jasper-fanin-coupling.lock"
FANIN_COUPLING_FENCE_DROPIN="/run/systemd/system/jasper-fanin-coupling-auto.service.d/jts-install-window.conf"
FANIN_COUPLING_PASS_BOUND_SEC=""
SOURCE_INTENT_PASS_BOUND_SEC=""
# 1 while descriptor 8 holds the lock. A fixed number, because bash 3.2 has no
# `{var}>`: fd 3 is main()'s step rows and fd 9 the env-file lock.
_FANIN_COUPLING_LOCKED=0

# From the incoming checkout: the low-memory park runs before the venv exists.
_load_reconcile_pass_bounds() {
    [[ -z "${SOURCE_INTENT_PASS_BOUND_SEC}" ]] || return 0
    local bounds
    bounds="$(
        cd "${REPO_DIR}" &&
        PYTHONPATH="${REPO_DIR}" "${JASPER_SYSTEM_PYTHON:-python3}" - <<'PYTHON'
from jasper.platform.source_intent_units import (
    RECONCILE_BROKER_TIMEOUT_SECONDS, USB_COUPLING_UNIT, unit_action_timeout_sec,
)
print(f'{unit_action_timeout_sec(USB_COUPLING_UNIT, "start"):g} {RECONCILE_BROKER_TIMEOUT_SECONDS:g}')
PYTHON
    )" || {
        echo "  ERROR: could not read the reconcile pass bounds" >&2
        return 1
    }
    read -r FANIN_COUPLING_PASS_BOUND_SEC SOURCE_INTENT_PASS_BOUND_SEC <<< "${bounds}"
}

# `install [options] SRC DST` that a power cut leaves old or new: systemd reads
# an empty unit file as masked (#6462). The staged name starts with a dot and
# has no unit, .conf or .rules suffix, so every reader skips a leftover.
install_file_atomic() {
    local destination="${!#}"
    local staged="${destination%/*}/.${destination##*/}.jts-new"
    if [[ -n "${install_transaction_dir:-}" ]]; then
        _snapshot_unit_install_destination "${destination}" || return 1
    fi
    if command install "${@:1:$#-1}" "${staged}" \
            && sync -- "${staged}" \
            && mv -f -- "${staged}" "${destination}"; then
        return 0
    fi
    rm -f -- "${staged}"
    return 1
}

# Rows: "<mode> <source under REPO_DIR> <destination>".
_install_file_rows() {
    local row mode src dst
    for row in "$@"; do
        read -r mode src dst <<<"${row}"
        install_file_atomic -m "${mode}" "${REPO_DIR}/${src}" "${dst}"
    done
}

install_jasper_support_files() {
    install -d -m 0755 /usr/local/lib/jasper /usr/local/sbin /usr/local/bin \
        "${SYSTEMD_DIR}"
    # The guardian first: the recovery timer can start it mid-install, and an old
    # one sources the library that the last row replaces.
    _install_file_rows \
        "0755 deploy/bin/jasper-wifi-guardian /usr/local/sbin/jasper-wifi-guardian" \
        "0644 deploy/lib/jasper-asound-render.sh /usr/local/lib/jasper/jasper-asound-render.sh" \
        "0644 deploy/lib/jasper-env-file.sh /usr/local/lib/jasper/jasper-env-file.sh"
}

# Rows: "<profiles> <mode> <source under REPO_DIR> <destination>". Libraries,
# then programs, then the files that name them: systemd reads a missing
# ExecCondition= program as "skip" and a missing `-` program as success.
JASPER_UNIT_FILE_ROWS=(
    "both 0644 deploy/lib/jasper-camilla-guard-common.sh /usr/local/lib/jasper/jasper-camilla-guard-common.sh"
    "both 0755 deploy/bin/jasper-unpark /usr/local/sbin/jasper-unpark"
    "both 0755 deploy/bin/jasper-recover /usr/local/sbin/jasper-recover"
    "both 0755 deploy/bin/jasper-camilla-topology-gate /usr/local/sbin/jasper-camilla-topology-gate"
    "both 0755 deploy/bin/jasper-audio-hardware-reconcile /usr/local/sbin/jasper-audio-hardware-reconcile"
    "both 0755 deploy/bin/jasper-output-hardware-hotplug /usr/local/sbin/jasper-output-hardware-hotplug"
    "both 0755 deploy/bin/jasper-outputd-failure-reconcile /usr/local/sbin/jasper-outputd-failure-reconcile"
    "both 0755 deploy/bin/jasper-camilla-pipe-guard /usr/local/sbin/jasper-camilla-pipe-guard"
    "both 0755 deploy/bin/jasper-fanin-pitch-neutralize /usr/local/sbin/jasper-fanin-pitch-neutralize"
    "full 0755 deploy/bin/jasper-aec-reconcile /usr/local/sbin/jasper-aec-reconcile"
    "both 0755 deploy/bin/jasper-wifi-recover /usr/local/sbin/jasper-wifi-recover"
    "both 0755 deploy/bin/jasper-identity-reconcile /usr/local/sbin/jasper-identity-reconcile"
    "both 0755 deploy/bin/jasper-bootloop-guard /usr/local/sbin/jasper-bootloop-guard"
    "both 0755 deploy/bin/jasper-usb-hcd-recover /usr/local/sbin/jasper-usb-hcd-recover"
    "both 0755 deploy/usbsink/jasper-usbgadget-up /usr/local/sbin/jasper-usbgadget-up"
    "both 0755 deploy/usbsink/jasper-usbgadget-down /usr/local/sbin/jasper-usbgadget-down"
    "both 0755 deploy/usbsink/jasper-usbgadget-snapshot /usr/local/sbin/jasper-usbgadget-snapshot"
    "both 0755 deploy/usbsink/jasper-usbgadget-wanted /usr/local/sbin/jasper-usbgadget-wanted"
    "both 0755 deploy/usbsink/jasper-usbgadget-converge /usr/local/sbin/jasper-usbgadget-converge"
    "both 0644 deploy/usbsink/jasper-usbgadget-compose.sh /usr/local/sbin/jasper-usbgadget-compose.sh"
    "both 0755 deploy/usbsink/jasper-usbmic-apply-result /usr/local/sbin/jasper-usbmic-apply-result"
    "both 0755 deploy/usbsink/jasper-usbsink-wait-card /usr/local/sbin/jasper-usbsink-wait-card"
    "both 0755 deploy/usbsink/jasper-usbsink-name-patch /usr/local/sbin/jasper-usbsink-name-patch"
    "both 0755 deploy/usbsink/uac2_name_patch.py /usr/local/sbin/uac2_name_patch.py"
    "both 0755 deploy/bin/jasper-grouping-reconcile-kick /usr/local/sbin/jasper-grouping-reconcile-kick"
    "both 0755 deploy/bin/jasper-dac-init /usr/local/bin/jasper-dac-init"
    "both 0644 deploy/systemd/jasper-recover@.service ${SYSTEMD_DIR}/jasper-recover@.service"
    "both 0644 deploy/systemd/jasper-recover.service ${SYSTEMD_DIR}/jasper-recover.service"
    "both 0644 deploy/systemd/jasper-recover.timer ${SYSTEMD_DIR}/jasper-recover.timer"
    "both 0644 deploy/systemd/jasper-camilla.service ${SYSTEMD_DIR}/jasper-camilla.service"
    "both 0644 deploy/systemd/jasper-camilla-crossover.service ${SYSTEMD_DIR}/jasper-camilla-crossover.service"
    "both 0644 deploy/systemd/jasper-fanin.service ${SYSTEMD_DIR}/jasper-fanin.service"
    "both 0644 deploy/systemd/jasper-fanin-coupling-auto.service ${SYSTEMD_DIR}/jasper-fanin-coupling-auto.service"
    "both 0644 deploy/systemd/jasper-source-intent-reconcile.service ${SYSTEMD_DIR}/jasper-source-intent-reconcile.service"
    "both 0644 deploy/systemd/jasper-outputd.service ${SYSTEMD_DIR}/jasper-outputd.service"
    "both 0644 deploy/systemd/jasper-control.service ${SYSTEMD_DIR}/jasper-control.service"
    "both 0644 deploy/systemd/jasper-doctor-json.service ${SYSTEMD_DIR}/jasper-doctor-json.service"
    "both 0644 deploy/systemd/jasper-xvf-firmware-update.service ${SYSTEMD_DIR}/jasper-xvf-firmware-update.service"
    "both 0644 deploy/systemd/jasper-aec-commission.service ${SYSTEMD_DIR}/jasper-aec-commission.service"
    "both 0644 deploy/systemd/jasper-audio-hardware-reconcile.service ${SYSTEMD_DIR}/jasper-audio-hardware-reconcile.service"
    "both 0644 deploy/systemd/jasper-voice.service ${SYSTEMD_DIR}/jasper-voice.service"
    "both 0644 deploy/systemd/jasper-web.service ${SYSTEMD_DIR}/jasper-web.service"
    "both 0644 deploy/systemd/jasper-web.socket ${SYSTEMD_DIR}/jasper-web.socket"
    "both 0644 deploy/systemd/jasper-correction-web.service ${SYSTEMD_DIR}/jasper-correction-web.service"
    "both 0644 deploy/systemd/jasper-correction-web.socket ${SYSTEMD_DIR}/jasper-correction-web.socket"
    "both 0644 deploy/systemd/jasper-input.service ${SYSTEMD_DIR}/jasper-input.service"
    "both 0644 deploy/systemd/jasper-accessory-reconcile.service ${SYSTEMD_DIR}/jasper-accessory-reconcile.service"
    "both 0644 deploy/systemd/jasper-accessory-reconcile.path ${SYSTEMD_DIR}/jasper-accessory-reconcile.path"
    "both 0644 deploy/systemd/jasper-wiim-remote-ce.service ${SYSTEMD_DIR}/jasper-wiim-remote-ce.service"
    "full 0644 deploy/systemd/jasper-aec-bridge.service ${SYSTEMD_DIR}/jasper-aec-bridge.service"
    "full 0644 deploy/systemd/jasper-aec-init.service ${SYSTEMD_DIR}/jasper-aec-init.service"
    "full 0644 deploy/systemd/jasper-aec-reconcile.service ${SYSTEMD_DIR}/jasper-aec-reconcile.service"
    "both 0644 deploy/systemd/jasper-wifi-guardian.service ${SYSTEMD_DIR}/jasper-wifi-guardian.service"
    "both 0644 deploy/systemd/jasper-wifi-recover.service ${SYSTEMD_DIR}/jasper-wifi-recover.service"
    "both 0644 deploy/systemd/jasper-wifi-recover.timer ${SYSTEMD_DIR}/jasper-wifi-recover.timer"
    "both 0644 deploy/systemd/jasper-wifi-scan-repair.service ${SYSTEMD_DIR}/jasper-wifi-scan-repair.service"
    "both 0644 deploy/systemd/jasper-identity-reconcile.service ${SYSTEMD_DIR}/jasper-identity-reconcile.service"
    "both 0644 deploy/systemd/jasper-identity-reconcile.timer ${SYSTEMD_DIR}/jasper-identity-reconcile.timer"
    "both 0644 deploy/systemd/jasper-bootloop-guard.service ${SYSTEMD_DIR}/jasper-bootloop-guard.service"
    "both 0644 deploy/systemd/jasper-usb-hcd-recover.service ${SYSTEMD_DIR}/jasper-usb-hcd-recover.service"
    "both 0644 deploy/systemd/jasper-usbgadget.service ${SYSTEMD_DIR}/jasper-usbgadget.service"
    "both 0644 deploy/systemd/jasper-usbsink-name-index.service ${SYSTEMD_DIR}/jasper-usbsink-name-index.service"
    "both 0644 deploy/systemd/jasper-usbsink.service ${SYSTEMD_DIR}/jasper-usbsink.service"
    "both 0644 deploy/systemd/jasper-usbsink-volume.service ${SYSTEMD_DIR}/jasper-usbsink-volume.service"
    "both 0644 deploy/systemd/jasper-usbmic.service ${SYSTEMD_DIR}/jasper-usbmic.service"
    "both 0644 deploy/systemd/jasper-usbmic-apply.service ${SYSTEMD_DIR}/jasper-usbmic-apply.service"
    "both 0644 deploy/systemd/jasper-usbnet-dhcp.service ${SYSTEMD_DIR}/jasper-usbnet-dhcp.service"
    "both 0644 deploy/systemd/jasper-usb-network-plan.service ${SYSTEMD_DIR}/jasper-usb-network-plan.service"
    "both 0644 deploy/systemd/NetworkManager.service.d/jasper-usb-network-plan.conf ${SYSTEMD_DIR}/NetworkManager.service.d/jasper-usb-network-plan.conf"
    "both 0644 deploy/usb-network/90-jasper-usbnet.conf /etc/NetworkManager/conf.d/90-jasper-usbnet.conf"
    "both 0644 deploy/systemd/jasper-snapserver.service ${SYSTEMD_DIR}/jasper-snapserver.service"
    "both 0644 deploy/systemd/jasper-snapclient.service ${SYSTEMD_DIR}/jasper-snapclient.service"
    "both 0644 deploy/systemd/jasper-grouping-reconcile.service ${SYSTEMD_DIR}/jasper-grouping-reconcile.service"
    "both 0644 deploy/systemd/jasper-dac-init.service ${SYSTEMD_DIR}/jasper-dac-init.service"
    "both 0644 deploy/udev/99-jasper-apple-dongle.rules /etc/udev/rules.d/99-jasper-apple-dongle.rules"
    "both 0644 deploy/udev/99-jasper-audio-hardware-reconcile.rules /etc/udev/rules.d/99-jasper-audio-hardware-reconcile.rules"
    "both 0644 deploy/udev/99-jasper-bluetooth-adapter.rules /etc/udev/rules.d/99-jasper-bluetooth-adapter.rules"
    "full 0644 deploy/udev/99-jasper-aec-reconcile.rules /etc/udev/rules.d/99-jasper-aec-reconcile.rules"
    "both 0644 deploy/systemd/librespot.service ${SYSTEMD_DIR}/librespot.service"
    "both 0644 deploy/systemd/shairport-sync.service ${SYSTEMD_DIR}/shairport-sync.service"
    "both 0644 deploy/systemd/nqptp.service ${SYSTEMD_DIR}/nqptp.service"
    "both 0644 deploy/systemd/bt-agent.service ${SYSTEMD_DIR}/bt-agent.service"
    "both 0644 deploy/systemd/jasper-mux.service ${SYSTEMD_DIR}/jasper-mux.service"
    "both 0644 deploy/systemd/bluealsa-aplay.service.d/jts-output.conf ${SYSTEMD_DIR}/bluealsa-aplay.service.d/jts-output.conf"
    "both 0644 deploy/systemd/bluealsa-aplay.service.d/jts-restart.conf ${SYSTEMD_DIR}/bluealsa-aplay.service.d/jts-restart.conf"
    "both 0644 deploy/systemd/bluealsa-aplay.service.d/jts-slice.conf ${SYSTEMD_DIR}/bluealsa-aplay.service.d/jts-slice.conf"
    "both 0644 deploy/systemd/bluealsa.service.d/jts-restart.conf ${SYSTEMD_DIR}/bluealsa.service.d/jts-restart.conf"
    "both 0644 deploy/systemd/bluetooth.service.d/jts-timeout.conf ${SYSTEMD_DIR}/bluetooth.service.d/jts-timeout.conf"
    "both 0644 deploy/systemd/jts-audio.slice ${SYSTEMD_DIR}/jts-audio.slice"
    "both 0644 deploy/systemd/ssh.service.d/oom-protection.conf ${SYSTEMD_DIR}/ssh.service.d/oom-protection.conf"
    "both 0644 deploy/systemd/nginx.service.d/jts-recovery.conf ${SYSTEMD_DIR}/nginx.service.d/jts-recovery.conf"
    "full 0644 deploy/systemd/jts-mic.slice ${SYSTEMD_DIR}/jts-mic.slice"
)

# Every row is tried before the failure is reported, except that a failed
# library stops at once: the guards that source it must stay the old ones.
_stage_unit_files() {
    local row profiles mode source destination failed=0
    for row in "${JASPER_UNIT_FILE_ROWS[@]}"; do
        read -r profiles mode source destination <<<"${row}"
        case "${profiles}" in both|"$1") ;; *) continue ;; esac
        [[ -d "${destination%/*}" ]] || install -d -m 0755 "${destination%/*}"
        install_file_atomic -m "${mode}" "${REPO_DIR}/${source}" "${destination}" && continue
        echo "  ERROR: failed to install ${destination} (from ${source})" >&2
        case "${destination}" in /usr/local/lib/*) return 1 ;; esac
        failed=1
    done
    (( failed == 0 )) || return 1
    # Names an apt binary that JTS does not build.
    local stale="${SYSTEMD_DIR}/shairport-sync.service.d/jts-output.conf"
    if [[ -e "${stale}" ]]; then
        _snapshot_unit_install_destination "${stale}"
        rm -f "${stale}"
    fi
    install_usb_network_files
}

_snapshot_unit_install_destination() {
    local destination="$1" seen existed=0
    if (( ${#install_transaction_paths[@]} > 0 )); then
        for seen in "${install_transaction_paths[@]}"; do
            [[ "${seen}" != "${destination}" ]] || return 0
        done
    fi
    if [[ -e "${destination}" || -L "${destination}" ]]; then
        command install -d -m 0700 \
            "${install_transaction_dir}/existing$(dirname "${destination}")" || return 1
        cp -a -- "${destination}" "${install_transaction_dir}/existing${destination}" || return 1
        existed=1
    fi
    install_transaction_paths+=("${destination}")
    install_transaction_existed+=("${existed}")
}

_rollback_unit_install_transaction() {
    local index destination backup restore
    trap - ERR
    for ((index=${#install_transaction_paths[@]} - 1; index >= 0; index--)); do
        destination="${install_transaction_paths[index]}"
        backup="${install_transaction_dir}/existing${destination}"
        # One path that cannot be restored must not stop the others.
        if [[ "${install_transaction_existed[index]}" == "1" ]]; then
            restore="${destination}.jasper-rollback.$$"
            rm -f -- "${restore}" || true
            if cp -a -- "${backup}" "${restore}"; then
                mv -f -- "${restore}" "${destination}" || true
            fi
        else
            rm -f -- "${destination}" || true
        fi
    done
    systemctl daemon-reload 2>/dev/null || true
    rm -rf -- "${install_transaction_dir:?}"
    echo "  ERROR: rolled back the incomplete unit generation" >&2
}

# Run the stage command "$@" as one rollback domain: a failed copy, or units
# that systemd refuses, restore every destination before the first enable or
# start. The helpers read these locals by dynamic scope.
_with_unit_install_transaction() {
    local install_transaction_dir
    install_transaction_dir="$(mktemp -d /tmp/jasper-unit-install.XXXXXX)"
    local -a install_transaction_paths=()
    local -a install_transaction_existed=()
    local install_transaction_errtrace_was_set=0
    [[ $- == *E* ]] && install_transaction_errtrace_was_set=1
    set -E
    trap '_rollback_unit_install_transaction' ERR

    "$@"

    systemctl daemon-reload
    validate_installed_systemd_units
    # After PID 1 has the gated units' Condition lines and their programs are in
    # place, before the first start that the installer issues.
    clear_install_in_progress
    trap - ERR
    if [[ "${install_transaction_errtrace_was_set}" == "0" ]]; then
        set +E
    fi
    rm -rf -- "${install_transaction_dir:?}"
}

validate_installed_systemd_units() {
    if command -v systemd-analyze >/dev/null 2>&1; then
        local destination unit seen
        local -a verify_units=()
        for destination in "${install_transaction_paths[@]}"; do
            [[ "${destination}" == "${SYSTEMD_DIR}/"* ]] || continue
            unit="${destination#"${SYSTEMD_DIR}/"}"
            unit="${unit%%/*}"
            unit="${unit%.d}"
            case "${unit}" in
                *.service|*.socket|*.timer|*.path|*.slice|*.target) ;;
                *) continue ;;
            esac
            # Snapcast is provisioned on the first grouping opt-in.
            if [[ "${unit}" == jasper-snapserver.service && ! -x /usr/bin/snapserver ]]; then
                continue
            fi
            for seen in "${verify_units[@]}"; do
                [[ "${seen}" == "${unit}" ]] && continue 2
            done
            verify_units+=("${unit}")
        done
        SYSTEMD_UNIT_PATH="${SYSTEMD_DIR}:" \
            timeout --kill-after=5s 60s systemd-analyze verify "${verify_units[@]}"
    fi
}

# On both profiles: `streambox` is a choice, not a board. The unit's own
# ConditionPathExistsGlob= skips a board with no platform xHCI.
enable_usb_hcd_recover() {
    systemctl enable --now jasper-usb-hcd-recover.service || \
        echo "  (USB host-controller recovery not enabled — non-fatal)"
    # `enable --now` does not restart a unit that runs the old script.
    systemctl try-restart jasper-usb-hcd-recover.service 2>/dev/null || true
}

# One plan (jasper.net.usb_network) owns the NetworkManager keyfile and the
# dnsmasq file. When usb0 is live on another address, the converge leaves both
# files for the boot gate to change, so an install over USB keeps its link.
install_usb_network_files() {
    install -d -m 0755 /etc/NetworkManager/system-connections
    local usb_network_state_dir="/var/lib/jasper-usb-network"
    install -d -o root -g root -m 0755 "${usb_network_state_dir}"
    local plan_python="${INSTALL_DIR:-/opt/jasper}/.venv/bin/python"
    if [[ ! -x "${plan_python}" ]]; then
        plan_python=python3
    fi
    local plan_path="${usb_network_state_dir}/plan.json"
    local pending_path="${usb_network_state_dir}/migration_pending"
    local nm_path="/etc/NetworkManager/system-connections/jts-usb.nmconnection"
    local dnsmasq_path="/etc/jasper/usbnet-dnsmasq.conf"
    # The plan owner writes these four, so the rollback must know them first.
    _snapshot_unit_install_destination "${nm_path}"
    _snapshot_unit_install_destination "${dnsmasq_path}"
    _snapshot_unit_install_destination "${plan_path}"
    _snapshot_unit_install_destination "${pending_path}"
    local plan_output
    if ! plan_output="$(PYTHONPATH="${REPO_DIR}" "${plan_python}" \
            -m jasper.net.usb_network converge \
            --plan "${plan_path}" \
            --nm "${nm_path}" \
            --dnsmasq "${dnsmasq_path}" \
            --pending "${pending_path}" 2>&1)"; then
        echo "  ERROR: USB network plan generation/promotion failed; refusing a fleet-wide fallback address. The USB gadget will remain boot-blocked while NetworkManager/Wi-Fi remain available: ${plan_output}" >&2
        return 1
    fi
    echo "  ${plan_output}"
}

activate_usb_network() {
    local pending_path="/var/lib/jasper-usb-network/migration_pending"
    if [[ -e "${pending_path}" ]]; then
        echo "  event=install.usb_network_migration_pending activation=next_boot live_files=preserved"
        return 0
    fi
    # Load only the JTS keyfile: a global connection reload runs netplan and
    # takes about 20 s on a Pi Zero 2 W.
    if command -v nmcli >/dev/null 2>&1; then
        nmcli --wait 10 general reload conf >/dev/null 2>&1 || \
            echo "  WARN: NetworkManager did not reload USB network device policy"
        nmcli --wait 10 connection load \
            /etc/NetworkManager/system-connections/jts-usb.nmconnection \
            >/dev/null 2>&1 || \
            echo "  WARN: NetworkManager did not reload jts-usb profile"
        if [[ -e /sys/class/net/usb0 ]]; then
            nmcli --wait 10 device set usb0 managed yes >/dev/null 2>&1 || \
                echo "  WARN: NetworkManager did not take ownership of usb0"
            if ! nmcli --wait 10 -t -f NAME,DEVICE connection show --active 2>/dev/null | \
                    grep -Fxq 'jts-usb:usb0'; then
                if nmcli --wait 10 connection up jts-usb ifname usb0 \
                        >/dev/null 2>&1; then
                    echo "  event=install.usb_network_converged profile=jts-usb interface=usb0"
                else
                    echo "  WARN: NetworkManager did not activate jts-usb on usb0; jasper-doctor reports the actionable state"
                fi
            fi
        fi
    fi
}

enable_usbgadget() {
    # Install has no composition intent of its own: reapply_source_intent owns
    # the On transition. A false Off here rebinds the gadget twice, which
    # wedged the dwc2 ISO data path (#3194).
    systemctl enable jasper-usb-network-plan.service >/dev/null 2>&1 || {
        echo "  ERROR: could not enable USB network address-plan boot gate" >&2
        return 1
    }

    # A board with no UDC yet is a condition skip and exits 0, so this WARN is a
    # real failure.
    systemctl enable --now jasper-usbgadget.service >/dev/null 2>&1 || \
        echo "  WARN: jasper-usbgadget failed to enable/compose. Check 'journalctl -u jasper-usbgadget'"
    # Its [Install] pulls it in when usb0 appears.
    systemctl enable jasper-usbnet-dhcp.service >/dev/null 2>&1 || true

    # Writes nothing when the live gadget already has the wanted functions, so a
    # deploy over USB keeps its link. A failed converge can leave UAC2
    # advertised with no consumer, so it stops the install.
    "${JASPER_USBGADGET_CONVERGE:-/usr/local/sbin/jasper-usbgadget-converge}" install || {
        echo "  ERROR: jasper-usbgadget did not converge to the desired composition; refusing to continue with possibly stale UAC2 advertised. Check 'journalctl -u jasper-usbgadget'" >&2
        return 1
    }
}

enable_usbmic_relay() {
    # Full profile only: its wants links and its ExecCondition name
    # jasper-aec-bridge, which a streambox parks (#4139). The enable plants the
    # links; it starts nothing.
    systemctl enable jasper-usbmic.service >/dev/null 2>&1 || \
        echo "  WARN: could not enable jasper-usbmic dependency links"
}

activate_staged_unit_files() {
    local distro_unit
    systemctl disable --now jasper-wiim-remote-mic.service \
        >/dev/null 2>&1 || true
    rm -f "${SYSTEMD_DIR}/jasper-wiim-remote-mic.service" \
          "${SYSTEMD_DIR}/multi-user.target.wants/jasper-wiim-remote-mic.service"
    rm -f "${LOCAL_SBIN_DIR}/jasper-outputd-unpark"
    # Distro Snapcast competes with the JTS-owned server on port 1704.
    for distro_unit in snapserver.service snapclient.service; do
        if systemctl list-unit-files "${distro_unit}" 2>/dev/null \
                | grep -q "^${distro_unit}"; then
            systemctl disable --now "${distro_unit}" >/dev/null 2>&1 || true
        fi
    done
    systemctl daemon-reload
    reload_audio_recovery_udev_rules_for_install
    activate_usb_network
}

pin_attached_apple_dongle_power_control() {
    # The udev rule's autosuspend-off for a dongle that is already attached,
    # with no synthetic hotplug event: the hardware reconcile owns the mixer.
    local device vendor product control
    for device in /sys/bus/usb/devices/*; do
        [[ -d "${device}" ]] || continue
        [[ -r "${device}/idVendor" && -r "${device}/idProduct" ]] || continue
        read -r vendor < "${device}/idVendor" || continue
        read -r product < "${device}/idProduct" || continue
        [[ "${vendor}" == "05ac" && "${product}" == "110a" ]] || continue
        control="${device}/power/control"
        [[ -w "${control}" ]] || continue
        printf 'on\n' 2>/dev/null > "${control}" || true
    done
}

reload_audio_recovery_udev_rules_for_install() {
    udevadm control --reload-rules
    pin_attached_apple_dongle_power_control
}

park_audio_clients_for_core_graph_restart() {
    # Fan-in before outputd: when it loses that pacer while Camilla runs, it can
    # trip its RLIMIT_RTTIME. Record before each stop, so an aborted install
    # restores every unit.
    fence_fanin_coupling
    retire_stale_outputd_park_if_active
    local unit
    for unit in "${JASPER_CORE_GRAPH_RESTART_TARGETS[@]}" \
                "${JASPER_CORE_GRAPH_PARK_UNITS[@]}"; do
        _record_parked_unit "${unit}"
        if ! systemctl stop "${unit}" 2>/dev/null; then
            if [[ "$(systemctl show -p LoadState --value "${unit}" 2>/dev/null)" != "not-found" ]]; then
                echo "  ERROR: could not stop ${unit}; keeping the audio rings" >&2
                return 1
            fi
        fi
        systemctl reset-failed "${unit}" 2>/dev/null || true
    done
}

retire_stale_outputd_park_if_active() {
    systemctl is-active --quiet jasper-outputd.service || return 0
    [[ -e "$OUTPUTD_FAILURE_PARK_RECORD" ]] || return 0
    "${LOCAL_SBIN_DIR}/jasper-unpark" \
        "$OUTPUTD_FAILURE_PARK_RECORD" outputd.retry_admitted
    [[ ! -e "$OUTPUTD_FAILURE_PARK_RECORD" ]] || {
        echo "  ERROR: could not retire the jasper-outputd config-fault park" >&2
        return 1
    }
}

# Entered twice when the build park ran: there, and at the core-graph restart.
fence_fanin_coupling() {
    [[ "${_FANIN_COUPLING_LOCKED}" == 0 ]] || return 0
    _load_reconcile_pass_bounds || return 1
    # Remove the drop-in when jasper-fanin-coupling-auto no longer Wants= the
    # graph daemons.
    install -d -m 0755 "${FANIN_COUPLING_FENCE_DROPIN%/*}"
    printf '[Unit]\nRefuseManualStart=yes\n' >"${FANIN_COUPLING_FENCE_DROPIN}"
    systemctl daemon-reload
    exec 8<>"${FANIN_COUPLING_ENTRY_LOCK}"
    chmod 0600 "${FANIN_COUPLING_ENTRY_LOCK}"
    if ! flock -n 8; then
        _build_sandbox_log "coupling_drain" \
            "waiting up to ${FANIN_COUPLING_PASS_BOUND_SEC}s for the fan-in coupling pass"
        flock -w "${FANIN_COUPLING_PASS_BOUND_SEC}" 8 || {
            echo "  ERROR: a fan-in coupling pass still holds ${FANIN_COUPLING_ENTRY_LOCK}; keeping the audio graph" >&2
            return 1
        }
    fi
    _FANIN_COUPLING_LOCKED=1
    # The pass's own contention report names the holder from this stamp.
    printf '%s\n' "$$" >"${FANIN_COUPLING_ENTRY_LOCK}"
}

# The explicit unlock matters: install children inherit descriptor 8.
release_fanin_coupling_fence() {
    if [[ "${_FANIN_COUPLING_LOCKED}" == 1 ]]; then
        : >"${FANIN_COUPLING_ENTRY_LOCK}"
        flock -u 8
        exec 8>&-
        _FANIN_COUPLING_LOCKED=0
    fi
    [[ -e "${FANIN_COUPLING_FENCE_DROPIN}" ]] || return 0
    rm -f "${FANIN_COUPLING_FENCE_DROPIN}"
    systemctl daemon-reload
}

forget_core_graph_park_record() {
    # After a good tail the reconcilers own these units, and one that they left
    # stopped is stopped on purpose. After a degraded tail nobody owns them, so
    # the record stays for the EXIT trap.
    if (( JASPER_CORE_GRAPH_TAIL_DEGRADED )); then
        _build_sandbox_log "core_graph_park_kept" "reason=tail_degraded"
        return 0
    fi
    # Only these: the tail does not restart every unit of the build park.
    local unit dropped=0
    local -a parked=()
    if (( ${#JASPER_UNIT_PARK_RECORD[@]} )); then
        for unit in "${JASPER_UNIT_PARK_RECORD[@]}"; do
            if _jasper_unit_in_list "${unit}" \
                "${JASPER_CORE_GRAPH_RESTART_TARGETS[@]}" \
                "${JASPER_CORE_GRAPH_PARK_UNITS[@]}"; then
                dropped=$(( dropped + 1 ))
                continue
            fi
            parked+=("${unit}")
        done
    fi
    JASPER_UNIT_PARK_RECORD=()
    # bash 3.2 with `set -u` calls an empty array unbound.
    if (( ${#parked[@]} )); then
        JASPER_UNIT_PARK_RECORD=("${parked[@]}")
    fi
    _build_sandbox_log "core_graph_park_forgotten" "dropped=${dropped}"
}

restart_core_camilla_after_dsp_reconcile() {
    # After the DSP reconcile: a stale statefile would open the new ring files
    # with the old chunk size.
    local verb=try-restart
    if (( ${#JASPER_UNIT_PARK_RECORD[@]} )) &&
        _jasper_unit_in_list jasper-camilla.service "${JASPER_UNIT_PARK_RECORD[@]}"; then
        verb=restart
    fi
    systemctl "${verb}" jasper-camilla.service 2>/dev/null || true
}

# Stop fan-in before outputd removes its downstream pacer.
JASPER_CORE_GRAPH_RESTART_TARGETS=(
    jasper-fanin.service
    jasper-camilla.service
)

# The sources must stay a superset of
# jasper.local_sources.registry.local_source_audio_refresh_units(), which owns
# the try-restart-only rule. nqptp and bt-agent are support daemons.
JASPER_LOCAL_SOURCE_REFRESH_UNITS=(
    bluealsa-aplay.service
    nqptp.service
    shairport-sync.service
    librespot.service
    bt-agent.service
    jasper-usbsink.service
    jasper-usbsink-volume.service
)

# What the build park stops together with JASPER_CORE_GRAPH_PARK_UNITS.
JASPER_LOW_MEMORY_BUILD_PARK_UNITS=(
    jasper-fanin.service
    jasper-camilla.service
    jasper-camilla-crossover.service
    jasper-control.service
    jasper-web.service
    jasper-input.service
    jasper-accessory-reconcile.service
    jasper-aec-init.service
    jasper-aec-reconcile.service
    bt-agent.service
)

# The units that this install stopped while they ran, for the EXIT trap.
JASPER_UNIT_PARK_RECORD=()

# Those of them that were already disabled or masked: a reconciler, not
# systemd, starts them (the snapcast pair).
JASPER_UNIT_PARK_OFF_AT_PARK=()

# 1 when a step of the restart tail failed: every one of them only warns.
JASPER_CORE_GRAPH_TAIL_DEGRADED=0

# Restored first, in the order of the units' After=, so that a renderer does
# not attach to a graph with no sink.
JASPER_UNIT_UNPARK_FIRST=(
    jasper-outputd.service
    jasper-fanin.service
    jasper-camilla.service
    jasper-camilla-crossover.service
    jasper-mux.service
)

_jasper_unit_in_list() {
    local needle="$1" candidate
    shift
    for candidate in "$@"; do
        [[ "${candidate}" == "${needle}" ]] && return 0
    done
    return 1
}

_jasper_unit_was_off_at_park() {
    # bash 3.2 with `set -u` calls an empty array unbound.
    (( ${#JASPER_UNIT_PARK_OFF_AT_PARK[@]} )) || return 1
    _jasper_unit_in_list "$1" "${JASPER_UNIT_PARK_OFF_AT_PARK[@]}"
}

_record_parked_unit() {
    local unit="$1" enablement
    if (( ${#JASPER_UNIT_PARK_RECORD[@]} )) &&
        _jasper_unit_in_list "${unit}" "${JASPER_UNIT_PARK_RECORD[@]}"; then
        return 0
    fi
    systemctl is-active --quiet "${unit}" 2>/dev/null || return 0
    JASPER_UNIT_PARK_RECORD+=("${unit}")
    enablement="$(systemctl is-enabled "${unit}" 2>/dev/null || true)"
    case "${enablement}" in
        disabled|masked|masked-runtime)
            JASPER_UNIT_PARK_OFF_AT_PARK+=("${unit}")
            ;;
    esac
    return 0
}

_JASPER_BUILD_PARKED=0

# apt and pip beside the audio daemons do not fit in 415 MB (ADR-0226).
park_smallest_host_units() {
    (( $(host_memtotal_kb) < 600000 )) || return 0
    park_units_before_build
}

# Called just before each step that really builds, so that an install with
# nothing to build keeps the music on until the restart tail. Not from a
# subshell: the EXIT trap reads the record.
park_units_before_build() {
    low_memory_host && (( ! _JASPER_BUILD_PARKED )) || return 0
    _JASPER_BUILD_PARKED=1
    _build_sandbox_log "low_memory_build_park" \
        "stopping runtime units before a constrained build"
    local unit
    # Before the first stop, which takes other units down with it.
    for unit in "${JASPER_CORE_GRAPH_RESTART_TARGETS[@]}" \
                "${JASPER_CORE_GRAPH_PARK_UNITS[@]}"; do
        _record_parked_unit "${unit}"
    done
    for unit in "${JASPER_LOW_MEMORY_BUILD_PARK_UNITS[@]}"; do
        _jasper_unit_in_list "${unit}" "${JASPER_CORE_GRAPH_RESTART_TARGETS[@]}" \
            "${JASPER_CORE_GRAPH_PARK_UNITS[@]}" && continue
        _record_parked_unit "${unit}"
    done

    park_audio_clients_for_core_graph_restart
    for unit in "${JASPER_LOW_MEMORY_BUILD_PARK_UNITS[@]}"; do
        _jasper_unit_in_list "${unit}" "${JASPER_CORE_GRAPH_RESTART_TARGETS[@]}" \
            "${JASPER_CORE_GRAPH_PARK_UNITS[@]}" && continue
        systemctl stop "${unit}" 2>/dev/null || true
        systemctl reset-failed "${unit}" 2>/dev/null || true
    done
}

_JASPER_UNPARK_RESTORED=0
_JASPER_UNPARK_FAILED=0

_unpark_one_unit() {
    local unit="$1" enablement
    systemctl is-active --quiet "${unit}" 2>/dev/null && return 0

    # Skip a unit that this install turned off on purpose (a full to streambox
    # conversion parks the brain units). A unit that was off before the park is
    # restored: a reconciler starts it and nothing else would before a reboot.
    enablement="$(systemctl is-enabled "${unit}" 2>/dev/null || true)"
    case "${enablement}" in
        disabled|masked|masked-runtime)
            if ! _jasper_unit_was_off_at_park "${unit}"; then
                _build_sandbox_log "unpark_skip" \
                    "unit=${unit} state=${enablement} left off on purpose"
                return 0
            fi
            ;;
    esac

    if systemctl start "${unit}" 2>/dev/null; then
        if [[ "${unit}" == "jasper-outputd.service" &&
              -e "${OUTPUTD_FAILURE_PARK_RECORD}" ]] &&
            ! systemctl is-active --quiet "${unit}" 2>/dev/null; then
            _build_sandbox_log "unpark_skip" \
                "unit=${unit} reason=config_fault_parked"
            return 0
        fi
        _JASPER_UNPARK_RESTORED=$(( _JASPER_UNPARK_RESTORED + 1 ))
        return 0
    fi
    _JASPER_UNPARK_FAILED=$(( _JASPER_UNPARK_FAILED + 1 ))
    # A masked unit cannot start: the advice unmasks it and masks it again,
    # because the mask was somebody's decision.
    local recover="systemctl start ${unit}"
    local recover_sudo="sudo systemctl start ${unit}"
    local remask=""
    case "${enablement}" in
        masked)         remask="systemctl mask ${unit}" ;;
        masked-runtime) remask="systemctl mask --runtime ${unit}" ;;
    esac
    case "${remask}" in
        ?*)
            recover="systemctl unmask ${unit} && ${recover} && ${remask}"
            recover_sudo="sudo systemctl unmask ${unit} && ${recover_sudo} && sudo ${remask}"
            ;;
    esac
    _build_sandbox_log "unpark_failed" \
        "unit=${unit} recover=${recover}"
    echo "  WARN: could not restart ${unit} after a failed install;" >&2
    echo "  recover with: ${recover_sudo}" >&2
}

unpark_recorded_units() {
    # From the EXIT trap. A parked unit exited cleanly, so nothing else would
    # restart it or report it.
    (( ${#JASPER_UNIT_PARK_RECORD[@]} )) || return 0
    local unit
    _JASPER_UNPARK_RESTORED=0
    _JASPER_UNPARK_FAILED=0
    for unit in "${JASPER_UNIT_UNPARK_FIRST[@]}"; do
        _jasper_unit_in_list "${unit}" "${JASPER_UNIT_PARK_RECORD[@]}" || continue
        _unpark_one_unit "${unit}"
    done
    for unit in "${JASPER_UNIT_PARK_RECORD[@]}"; do
        _jasper_unit_in_list "${unit}" "${JASPER_UNIT_UNPARK_FIRST[@]}" && continue
        _unpark_one_unit "${unit}"
    done
    _build_sandbox_log "unpark" \
        "parked=${#JASPER_UNIT_PARK_RECORD[@]} restored=${_JASPER_UNPARK_RESTORED} failed=${_JASPER_UNPARK_FAILED}"
    JASPER_UNIT_PARK_RECORD=()
    JASPER_UNIT_PARK_OFF_AT_PARK=()
}

park_streambox_brain_units() {
    # Fan-in coupling and jasper-input stay: both profiles run the same audio
    # graph, and a streambox keeps its volume remote. jasper-usbmic goes with the
    # AEC bridge that its ExecCondition needs (#4139).
    local brain_unit
    for brain_unit in \
        jasper-voice.service jasper-aec-bridge.service jasper-aec-init.service \
        jasper-aec-reconcile.service jasper-usbmic.service; do
        systemctl disable --now "${brain_unit}" >/dev/null 2>&1 || true
    done
    # Their only writer is parked above. A stale voice-input-absent blocks the
    # voice of a paired mic remote; a stale aec-bridge-ready starts a bridge with
    # no XVF. See ADR-0217 and ADR-0224.
    rm -f "${STATE_DIR}/voice-input-absent"
    rm -f /run/jasper-aec-reconcile/aec-bridge-ready
}

# `restart`, not `start`: an active socket keeps its old ListenStream= set, and
# nginx then answers 502 on a new route.
enable_wizard_sockets() {
    local unit
    for unit in "${WIZARD_UNITS[@]}"; do
        systemctl stop "${unit}.service" 2>/dev/null || true
        systemctl enable "${unit}.socket"
        systemctl restart "${unit}.socket" 2>/dev/null || true
    done
}

reapply_source_intent() {
    _load_reconcile_pass_bounds || return 1
    # No reader may take an older pass for this one, so the status goes now, under
    # the coordinator's lock, and again after a failure.
    rm -f /run/jasper-source-intent/status.json
    if ! /usr/bin/timeout --foreground --kill-after=5s "${SOURCE_INTENT_PASS_BOUND_SEC}s" \
        /opt/jasper/.venv/bin/jasper-source-intent-reconcile \
            --reason install --invalidate-status-before; then
        rm -f /run/jasper-source-intent/status.json
        echo "  WARN: source intent reconcile failed. Check logs with: journalctl -u jasper-source-intent-reconcile -e"
        logger -t jasper-install -- "event=source_intent.replay_failed" 2>/dev/null || true
        JASPER_CORE_GRAPH_TAIL_DEGRADED=1
    fi
}

restart_jasper_control_and_input() {
    # A spent start burst would refuse the restart.
    systemctl reset-failed jasper-control.service 2>/dev/null || true
    systemctl restart jasper-control.service || \
        echo "  WARN: jasper-control restart failed; /system/ will 502. Check logs with: journalctl -u jasper-control -e"
    # Ordered after jasper-control, which is what the input bridge posts key
    # events to. Start only: the accessory pass restarts it (ADR-0372).
    systemctl enable --now jasper-input.service 2>/dev/null || true
}

# "$@" is the profile's core units.
_start_core_graph_units() {
    systemctl enable "$@"
    # Without --now an accessory refresh before the next boot is lost.
    systemctl enable --now jasper-accessory-reconcile.path
    # A client that still holds an endpoint makes the DAC or Camilla open fail
    # with "device busy".
    park_audio_clients_for_core_graph_restart
    remove_stale_jts_ring_data_files
    install_run_bounded 55 -- /usr/local/sbin/jasper-audio-hardware-reconcile --reason install || {
        echo "  WARN: audio hardware reconcile failed. Check logs with: journalctl -u jasper-audio-hardware-reconcile -e"
        JASPER_CORE_GRAPH_TAIL_DEGRADED=1
    }
    systemctl restart jasper-fanin.service 2>/dev/null || true
    # Loud but not fatal: the web page, the certificates and the doctor are how a
    # person recovers, and a loaded 1 GB Pi can miss the 3 s STATUS probe.
    require_outputd_ready || {
        echo "  WARN: jasper-outputd is not ready (see the STATUS-probe error above). Voice TTS may be silent until outputd recovers; check http://${JASPER_HOSTNAME:-jts.local}/system/ and 'journalctl -u jasper-outputd'. Continuing install so the web UI and doctor remain available."
        JASPER_CORE_GRAPH_TAIL_DEGRADED=1
    }
    ensure_outputd_camilla_statefile
    reconcile_sound_dsp_state
    restart_core_camilla_after_dsp_reconcile
    release_fanin_coupling_fence
}

reconcile_aec_state() {
    ensure_state_dir
    # Off until the household chooses on /wake: USB Audio Input alone must not
    # export room audio.
    jasper_env_file_seed_absent "${STATE_DIR}/usb_mic.env" 0644 0770 \
        JASPER_USB_MIC=disabled JASPER_USB_MIC_LEG=primary
    local aec_bridge_marker="/run/jasper-aec-reconcile/aec-bridge-ready"
    systemctl enable jasper-aec-reconcile.service
    if ! install_run_bounded 215 -- /usr/local/sbin/jasper-aec-reconcile --reason install; then
        echo "  WARN: AEC/mic reconcile failed. Check logs with: journalctl -u jasper-aec-reconcile -e"
        JASPER_CORE_GRAPH_TAIL_DEGRADED=1
        if [[ -e "$aec_bridge_marker" ]]; then
            echo "  WARN: AEC bridge marker still present ($aec_bridge_marker) from a prior pass"
        else
            echo "  WARN: AEC bridge marker absent ($aec_bridge_marker); echo cancellation is off until the next reconcile"
        fi
    fi
}

reconcile_grouping_state() {
    # Enables the reconciler, not grouping. A speaker that never paired skips the
    # pass by the unit's condition.
    systemctl enable jasper-grouping-reconcile.service
    systemctl restart jasper-grouping-reconcile.service || {
        echo "  WARN: grouping reconcile failed. Check logs with: journalctl -u jasper-grouping-reconcile -e"
        JASPER_CORE_GRAPH_TAIL_DEGRADED=1
    }
}

resolve_fanin_coupling_default() {
    _load_reconcile_pass_bounds || return 1
    systemctl enable jasper-fanin-coupling-auto.service
    install_run_bounded "${FANIN_COUPLING_PASS_BOUND_SEC}" -- /opt/jasper/.venv/bin/jasper-fanin-coupling-reconcile --auto --reason install || {
        echo "  WARN: fan-in coupling default resolution failed. Check logs with: journalctl -u jasper-fanin-coupling-auto -e"
        JASPER_CORE_GRAPH_TAIL_DEGRADED=1
    }
}

# The rest of the runtime tail, once the core graph is back. "$1" is the
# install profile; only `full` reconciles AEC.
_converge_runtime_units() {
    local profile="$1" unit input_invocation
    # Mux is core arbitration infrastructure, not a selectable source: start it
    # on every install. A bonded follower lacks the allowed/shared marker that
    # its ConditionPathExists= needs.
    systemctl enable --now jasper-mux.service
    systemctl try-restart "${JASPER_LOCAL_SOURCE_REFRESH_UNITS[@]}" \
        2>/dev/null || true
    reapply_source_intent
    # A running wizard is on the old code; its .socket starts the new one.
    for unit in "${WIZARD_UNITS[@]}"; do
        systemctl stop "${unit}.service" 2>/dev/null || true
    done
    # Before the grouping and coupling passes, which use its restart broker.
    restart_jasper_control_and_input
    # Before the AEC reconcile and before the park record is forgotten: with no
    # wake detection this reconciler owns jasper-voice (ADR-0217). Its restart of
    # jasper-input follows the order of ADR-0372.
    input_invocation="$(systemctl show -p InvocationID --value jasper-input.service 2>/dev/null || true)"
    install_run_bounded 65 -- /opt/jasper/.venv/bin/jasper-accessory-reconcile --reason install --restart-hosts || {
        echo "  WARN: accessory reconcile failed; optional remote mics may stay inactive until next boot"
        JASPER_CORE_GRAPH_TAIL_DEGRADED=1
    }
    # A pass that ended before its restart left the old code running.
    if [[ "$(systemctl show -p InvocationID --value jasper-input.service 2>/dev/null)" == "${input_invocation}" ]]; then
        echo "  WARN: the accessory pass did not restart jasper-input; restarting it"
        systemctl restart jasper-input.service 2>/dev/null || true
    fi
    if [[ "${profile}" == full ]]; then
        # An absent Array parks voice instead of leaving it on an unfed UDP socket.
        reconcile_aec_state
    fi
    reconcile_grouping_state
    # After grouping, so the pass sees the settled active-leader state.
    resolve_fanin_coupling_default
    # Last step that can leave a core-graph unit deliberately stopped.
    forget_core_graph_park_record
    systemctl enable jasper-wifi-guardian.service
    systemctl enable --now jasper-wifi-recover.timer
    systemctl enable --now jasper-recover.timer
    # Disarms StartLimitAction=reboot through runtime drop-ins only while boots loop.
    systemctl enable jasper-bootloop-guard.service
    enable_usb_hcd_recover
    # A bare enable leaves the timer inactive until the next boot; the start
    # refreshes identity before its first tick.
    systemctl enable --now jasper-identity-reconcile.timer
    systemctl start jasper-identity-reconcile.service || \
        echo "  (identity reconcile failed — non-fatal; doctor will flag)"
}

start_streambox_runtime_units() {
    _start_core_graph_units jasper-camilla.service jasper-fanin.service \
        jasper-outputd.service jasper-audio-hardware-reconcile.service \
        jasper-control.service jasper-source-intent-reconcile.service \
        jasper-accessory-reconcile.service jasper-input.service

    enable_usbgadget
    systemctl enable jasper-fanin-coupling-auto.service
    _converge_runtime_units streambox
}

mask_distro_background_units() {
    # On a 415 MB board an apt-daily or man-db run evicts the page cache of the
    # audio path, and cloud-init costs 6.9 s of boot. Undo by hand with
    # `systemctl unmask --now <unit>`: a mask outlives the installer.
    local unit
    for unit in apt-daily.timer apt-daily-upgrade.timer man-db.timer \
                dpkg-db-backup.timer e2scrub_all.timer; do
        if systemctl list-unit-files "${unit}" 2>/dev/null \
                | grep -q "^${unit}"; then
            systemctl mask --now "${unit}" >/dev/null 2>&1 || true
            # The mask of an active timer leaves it `failed`.
            systemctl reset-failed "${unit}" >/dev/null 2>&1 || true
        fi
    done
    local cloud_dir="${JTS_CLOUD_INIT_DIR:-/etc/cloud}"
    if [[ -d "${cloud_dir}" ]]; then
        touch "${cloud_dir}/cloud-init.disabled" \
            || echo "  WARN: could not write ${cloud_dir}/cloud-init.disabled"
    fi
}

install_streambox_systemd_units() {
    _with_unit_install_transaction _stage_unit_files streambox
    activate_staged_unit_files
    park_streambox_brain_units
    mask_distro_background_units
    systemctl enable --now jts-audio.slice >/dev/null 2>&1 || true
    enable_wizard_sockets
    start_streambox_runtime_units
    echo "Streambox units enabled. Local sources, DSP, /sound/, /system/, and grouping reconcile are live; voice/AEC remain parked."
}

install_systemd_units() {
    _with_unit_install_transaction _stage_unit_files full
    activate_staged_unit_files
    systemctl enable --now jts-audio.slice jts-mic.slice

    mask_distro_background_units
    enable_usbmic_relay
    enable_usbgadget
    enable_wizard_sockets
    _start_core_graph_units jasper-camilla.service jasper-fanin.service \
        jasper-outputd.service \
        jasper-audio-hardware-reconcile.service \
        jasper-source-intent-reconcile.service \
        jasper-accessory-reconcile.service \
        jasper-voice.service \
        jasper-control.service \
        jasper-input.service
    _converge_runtime_units full
    echo
    echo "Units enabled. Start with: systemctl start jasper-fanin jasper-camilla jasper-outputd jasper-voice"
}
