#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# ALSA card detection, audio-hardware roles and the /etc/asound.conf install for deploy/install.sh.

# `-L` prints each PCM name (with its CARD=) on the line above the description
# the regex is matched against.
detect_card() {
    local tool="$1" regex="$2" fallback="$3" card
    card="$("${tool}" -L 2>/dev/null | grep -B1 -iE "${regex}" \
        | grep -oE 'CARD=[^,]+' | head -1 | sed 's/CARD=//' || true)"
    printf '%s\n' "${card:-${fallback}}"
}

select_audio_hardware_roles() {
    # One owner of detection for install, boot and udev.
    eval "$(bash "${REPO_DIR}/deploy/bin/jasper-audio-hardware-reconcile" --print-env)"
    if [[ "${APPLE_DONGLE_PRESENT}" == "1" ]]; then
        echo "  Apple dongle: CARD=${DONGLE_CARD}"
    else
        echo "  Apple dongle: not detected"
    fi
    echo "  Output DAC: CARD=${OUTPUT_DAC_CARD}"
    echo "  Output DAC id: ${OUTPUT_DAC_ID}"
    export DONGLE_CARD APPLE_DONGLE_PRESENT
    export OUTPUT_DAC_CARD OUTPUT_DAC_ID OUTPUT_DAC_RECOGNIZED
}

# snd-aloop reads its options at load, and the running jasper-fanin holds it: the
# unload is EBUSY (#4027) and changed options wait for the next boot. A 415 MB
# board has fan-in parked here, so the reload works.
install_snd_aloop_options() {
    local shipped="${REPO_DIR}/deploy/modprobe.d/snd-aloop.conf"
    local installed=/etc/modprobe.d/snd-aloop.conf
    local changed=0 module_busy=0 sysfs="$1"
    # A changed comment needs no reboot.
    cmp -s <(grep -v '^#' "${shipped}") <(grep -v '^#' "${installed}" 2>/dev/null) || changed=1
    install_file_atomic -m 0644 "${shipped}" "${installed}"
    if [[ -d "${sysfs}" ]] && ! rmmod snd_aloop 2>/dev/null; then
        module_busy=1
    fi
    modprobe snd-aloop
    if (( ! module_busy )); then
        _set_reboot_required_reason snd_aloop ""
    elif (( changed )); then
        echo "  snd-aloop: options changed but module busy; deferred to reboot"
        _set_reboot_required_reason snd_aloop \
            "snd-aloop options changed, module busy — reboot to apply"
    fi
}

install_alsa() {
    local rendered
    install -d -m 0755 /etc/modules-load.d /etc/alsa/conf.d /etc/modprobe.d
    install_file_atomic -m 0644 \
        "${REPO_DIR}/deploy/modules-load.d/snd-aloop.conf" \
        /etc/modules-load.d/snd-aloop.conf
    install_snd_aloop_options /sys/module/snd_aloop

    select_audio_hardware_roles

    # Our own content or our symlink is never backed up. Each file here must stay
    # world-readable: the renderers are non-root users.
    if [[ -f /etc/asound.conf && ! -L /etc/asound.conf ]] \
            && ! grep -q "shairport_substream" /etc/asound.conf 2>/dev/null; then
        cp /etc/asound.conf "/etc/asound.conf.pre-jasper.$(date +%s)"
        echo "  Backed up pre-existing /etc/asound.conf (.pre-jasper.*)."
    fi
    install -d -m 0755 "${ENV_DIR}"
    install -d -m 0755 -o root -g root /var/lib/jasper-asound
    install_file_atomic -m 0644 \
        "${REPO_DIR}/deploy/alsa/asoundrc.jasper" \
        "${ENV_DIR}/asoundrc.jasper.source"
    rendered="$(mktemp)"
    jasper_asound_render_template "${ENV_DIR}/asoundrc.jasper.source" "${rendered}"
    install_file_atomic -m 0644 "${rendered}" /var/lib/jasper-asound/asound.conf
    rm -f -- "${rendered}"
    ln -sfn /var/lib/jasper-asound/asound.conf /etc/asound.conf
    echo "  Wrote /etc/asound.conf with fan-in and outputd lanes"
}
