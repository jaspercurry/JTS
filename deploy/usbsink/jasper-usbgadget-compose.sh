#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Sourced, never executed; the shebang only tells the static linter "bash".
#
# The one truth table for the composite USB gadget, shared by
# jasper-usbgadget-wanted, -up (the only ConfigFS writer) and -converge.
# jasper-usbsink-name-patch sources it for the speaker name only.
#
#   jasper_usbgadget_desired  -> DESIRED composition, from live intent
#   jasper_usbgadget_live     -> LIVE composition, read back from ConfigFS
#
# Both give one `<network>/<audio>/<usb_mic>` token, so "already converged" is a
# string equality. The token covers the function set only. Descriptor STRINGS
# (the speaker name) are not in it: jasper/web/speaker_setup.py restarts the
# gadget unit itself after a rename.
#
# The gadget unit strips the env overrides below from its environment, except
# the systemctl one, which only the converge uses.

CONFIGFS="${JASPER_CONFIGFS_ROOT:-/sys/kernel/config}"
UDC_CLASS_DIR="${JASPER_UDC_CLASS_DIR:-/sys/class/udc}"
GADGET_NAME=jts-usb-audio
GADGET_DIR="${CONFIGFS}/usb_gadget/${GADGET_NAME}"
JASPER_ENV_FILE="${JASPER_USBGADGET_ENV_FILE:-/etc/jasper/jasper.env}"

SYSTEMCTL="${JASPER_USBGADGET_SYSTEMCTL:-systemctl}"

# A marker file that the source coordinator publishes (ADR-0221): present =
# allowed, absent (also the whole directory) = blocked.
AUDIO_ALLOWED_CMD="${JASPER_USBGADGET_AUDIO_ALLOWED_CMD:-/usr/bin/test -e /run/jasper-source-intent/allowed/usbsink}"
# jasper-audio-hardware-reconcile's copy of the answer of the resolver below
# (ADR-0226). ABSENT is not "unavailable": it falls back to the resolver, because
# a withdrawn management network strands a deploy over ncm.usb0.
MANAGEMENT_TRANSPORT_MARKER="${JASPER_USBGADGET_MANAGEMENT_TRANSPORT_MARKER:-/run/jasper-output-hardware/management-transport.ok}"
HARDWARE_ALLOWED_CMD="${JASPER_USBGADGET_HARDWARE_ALLOWED_CMD:-/opt/jasper/.venv/bin/python -m jasper.cli.usb_port_role --require-management-transport}"
# Read here, not through their Python readers: this is an ExecCondition and
# ExecStartPre path (ADR-0226).
SPEAKER_NAME_FILE="${JASPER_SPEAKER_NAME_FILE:-/var/lib/jasper/speaker_name.env}"
USB_MIC_INTENT_FILE="${JASPER_USB_MIC_INTENT_FILE:-/var/lib/jasper/usb_mic.env}"

emit() {
    # `$1` is the suffix of `event=usb_gadget.`, `$2` the k=v tail.
    if [[ -n "${2:-}" ]]; then
        printf 'event=usb_gadget.%s %s\n' "$1" "$2" >&2
    else
        printf 'event=usb_gadget.%s\n' "$1" >&2
    fi
}

_jasper_usbgadget_env_value() {
    # `$1` file, `$2` key, `$3` byte cap -> the value, or empty for every failure.
    # Never source or eval the file: this runs as root. The parse mirrors
    # jasper.platform.env_file.parse_env_mapping.
    #
    # The cap counts bytes: the trailing X keeps the newlines, NUL becomes a
    # newline, and LC_ALL=C makes ${#text} a byte count. Shell has no
    # O_NOFOLLOW|O_NONBLOCK, so a symlink or FIFO that arrives after the type
    # check is still followed; `timeout` bounds that, because the converge from
    # install.sh has no unit budget. Only a dev box has no /usr/bin/timeout.
    local LC_ALL=C
    local file="$1" key="$2" max_bytes="$3"
    local pattern="^[[:space:]]*${key}[[:space:]]*=" bound="" text line value
    if [[ -x /usr/bin/timeout ]]; then bound="/usr/bin/timeout 1"; fi
    if [[ -L "${file}" ]]; then return 0; fi
    if [[ ! -f "${file}" || ! -r "${file}" ]]; then return 0; fi
    text=$({ ${bound} head -c "$((max_bytes + 1))" "${file}" 2>/dev/null \
        || true; } | tr '\0' '\n'; printf X)
    text="${text%X}"
    if [[ "${#text}" -gt "${max_bytes}" ]]; then return 0; fi
    line=$(printf '%s\n' "${text}" | grep -a -E "${pattern}" | tail -n1 || true)
    if [[ -z "${line}" ]]; then return 0; fi
    value="${line#*=}"
    # No extglob: the tests also run on bash 3.2.
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    if [[ "${#value}" -ge 2 ]]; then
        case "${value}" in
            \"*\"|\'*\') value="${value:1:${#value}-2}" ;;
        esac
    fi
    printf '%s' "${value}"
}

_jasper_usbgadget_env_usb_network() {
    # The gadget unit gets this key from its EnvironmentFile=, but the converge
    # from install.sh and jasper-usbmic-apply does not load jasper.env. Without
    # this read a kill-switched box would want network=1 here and compose
    # network=0 in the unit, so each deploy and each mic toggle would rebuild.
    # Empty means `enabled`, the fail-safe direction.
    _jasper_usbgadget_env_value "${JASPER_ENV_FILE}" JASPER_USB_NETWORK 65536
}

jasper_usbgadget_usb_mic_enabled() {
    # On only for an explicit `enabled`; missing or corrupt is Off, which keeps
    # p_chmask=0. 4096 is _MAX_ENV_BYTES of jasper.usbsink.usb_mic, whose
    # read_intent gives the same answer except for an UNBALANCED quote
    # (`="enabled`): Off here, and the doctor's usbsink check reports it.
    # jasper-usbmic.service's inline ExecCondition reads this key too.
    local raw
    raw="$(_jasper_usbgadget_env_value "${USB_MIC_INTENT_FILE}" JASPER_USB_MIC 4096)"
    [[ "${raw}" == "enabled" ]]
}

jasper_usbgadget_speaker_name() {
    # Ports jasper.identity.speaker_name.validate_name; JTS on any rejection.
    # LC_ALL=C, so that the ranges cannot admit an accented character that
    # Python's isascii() rejects.
    local LC_ALL=C
    local max_chars=32
    local allowed="^[A-Za-z0-9]([A-Za-z0-9 .,'&()+_#-]*[A-Za-z0-9])?$"
    local name
    name="$(_jasper_usbgadget_env_value "${SPEAKER_NAME_FILE}" JASPER_SPEAKER_NAME 65536)"
    name="${name//$'\t'/ }"
    while [[ "${name}" == *"  "* ]]; do
        name="${name//  / }"
    done
    name="${name# }"
    name="${name% }"
    if [[ "${#name}" -gt "${max_chars}" ]] || ! [[ "${name}" =~ $allowed ]]; then
        name=JTS
    fi
    printf '%s' "${name}"
}

# SC2034 (appears unused) — every name below is read by the sourcing script.
# shellcheck disable=SC2034
jasper_usbgadget_desired() {
    # WANTED is 1 when a bound descriptor is the desired end state, 0 when no
    # descriptor is. A probe that fails reads as "not authorized".
    #
    # No `[[ ... ]] && x=1` in this file: jasper-usbgadget-up sources it under
    # `set -e`, where a false short-circuit is a failing command.
    HARDWARE_OK=0
    GADGET_UDC=""
    WANT_NETWORK=0
    WANT_AUDIO=0
    WANT_USB_MIC=0
    NET_INTENT=""
    AUDIO_REASON="hardware_unavailable"
    WANTED=0
    WANTED_REASON=""
    COMPOSITION="0/0/0"

    # The marker answers first, so only a box that the reconciler has not spoken
    # for pays for an interpreter.
    if [[ ! -e "${MANAGEMENT_TRANSPORT_MARKER}" ]] && ! ${HARDWARE_ALLOWED_CMD}; then
        WANTED_REASON="hardware_unavailable"
        return 0
    fi
    HARDWARE_OK=1

    # One OTG controller on the BCM2712 (dwc2). A fresh install has no UDC before
    # its first reboot.
    GADGET_UDC=$(ls "${UDC_CLASS_DIR}" 2>/dev/null | head -n1 || true)
    if [[ -z "${GADGET_UDC}" ]]; then
        AUDIO_REASON="no_udc"
        WANTED_REASON="no_udc"
        return 0
    fi

    # On unless the value is the literal `disabled` in any case. tr, because
    # ${var,,} needs bash 4 and the tests also run on macOS bash 3.2.
    #
    # An inherited value wins over the file, as it does for the gadget unit and
    # for jasper.platform.env_load.
    local net_raw
    if [[ -n "${JASPER_USB_NETWORK+x}" ]]; then
        net_raw="${JASPER_USB_NETWORK:-enabled}"
    else
        net_raw="$(_jasper_usbgadget_env_usb_network)"
        net_raw="${net_raw:-enabled}"
    fi
    NET_INTENT="$(printf '%s' "${net_raw}" | tr '[:upper:]' '[:lower:]')"
    WANT_NETWORK=1
    if [[ "${NET_INTENT}" == "disabled" ]]; then
        WANT_NETWORK=0
    fi

    # Intent and role decide. Derived state (the jasper-usbsink unit, fan-in's
    # DIRECT consumer) is a result, never a condition: a UAC2 that nobody reads
    # is a silent device that the household can see, and a withdrawn one is an
    # invisible failure. See ADR-0191.
    AUDIO_REASON="intent_disabled_or_parked"
    if ${AUDIO_ALLOWED_CMD} >/dev/null 2>&1; then
        WANT_AUDIO=1
        AUDIO_REASON="enabled"
    fi

    # The microphone refines the UAC2 source; it is never a function of its own.
    if [[ "${WANT_AUDIO}" == "1" ]] && jasper_usbgadget_usb_mic_enabled; then
        WANT_USB_MIC=1
    fi

    COMPOSITION="${WANT_NETWORK}/${WANT_AUDIO}/${WANT_USB_MIC}"
    if [[ "${WANT_NETWORK}" == "0" && "${WANT_AUDIO}" == "0" ]]; then
        WANTED_REASON="no_function_wanted"
        return 0
    fi
    WANTED=1
    return 0
}

# SC2034 (appears unused) — every name below is read by the sourcing script.
# shellcheck disable=SC2034
jasper_usbgadget_live() {
    # The composition that the kernel carries now. LIVE_PRESENT is separate from
    # LIVE_BOUND, because an UNBOUND leftover descriptor is still a difference
    # from "no descriptor".
    #
    # -L, not -e: the stored target of a function link resolves only inside real
    # ConfigFS, so -e would answer differently on a Pi and in a temp tree.
    #
    # The link shows that c.1 carries the function. jasper-usbsink.service and
    # the doctor's check_usbgadget_composition test the function DIRECTORY, which
    # gadget-up creates first, so the two disagree during a partial build.
    LIVE_PRESENT=0
    LIVE_BOUND=0
    LIVE_UDC=""
    LIVE_NETWORK=0
    LIVE_AUDIO=0
    LIVE_USB_MIC=0
    local chmask=""
    if [[ -d "${GADGET_DIR}" ]]; then
        LIVE_PRESENT=1
        LIVE_UDC=$(cat "${GADGET_DIR}/UDC" 2>/dev/null || true)
        if [[ -n "${LIVE_UDC}" ]]; then
            LIVE_BOUND=1
        fi
        if [[ -L "${GADGET_DIR}/configs/c.1/ncm.usb0" ]]; then
            LIVE_NETWORK=1
        fi
        if [[ -L "${GADGET_DIR}/configs/c.1/uac2.usb0" ]]; then
            LIVE_AUDIO=1
            # The Pi-to-host direction: 0 is off, 1 is the mono microphone.
            chmask=$(cat "${GADGET_DIR}/functions/uac2.usb0/p_chmask" 2>/dev/null || true)
            if [[ "${chmask}" == "1" ]]; then
                LIVE_USB_MIC=1
            fi
        fi
    fi
    LIVE_COMPOSITION="${LIVE_NETWORK}/${LIVE_AUDIO}/${LIVE_USB_MIC}"
}

# jasper_usbgadget_refresh_consumers <timeout_sec>
#
# A rebuild destroys and creates the UAC2Gadget ALSA card, and every handle on it
# goes stale. jasper-fanin is not PartOf= the gadget (it is the core mixer), and
# the ExecCondition of jasper-usbmic can leave it inactive after a PartOf= stop.
# So both are refreshed here, in data-path order: fan-in, then usbmic.
#
# Call this ONLY after a rebuild that is verified. A failed try-restart is
# reported in REFRESH_*_RESULT and does not stop the other one.
# SC2034 (appears unused) -- both REFRESH_* names are read by the caller.
# shellcheck disable=SC2034
jasper_usbgadget_refresh_consumers() {
    local timeout_sec="$1"
    REFRESH_FANIN_RESULT=ok
    REFRESH_USBMIC_RESULT=ok
    /usr/bin/timeout "${timeout_sec}s" ${SYSTEMCTL} try-restart jasper-fanin.service \
        >/dev/null 2>&1 || REFRESH_FANIN_RESULT=failed
    /usr/bin/timeout "${timeout_sec}s" ${SYSTEMCTL} try-restart jasper-usbmic.service \
        >/dev/null 2>&1 || REFRESH_USBMIC_RESULT=failed
}
