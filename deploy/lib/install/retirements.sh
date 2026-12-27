#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Files and directories of earlier installs that nothing reads. Remove a row when every
# box has taken one install with it.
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
    "/etc/systemd/system/jasper-journal-review.service"
    "/etc/systemd/system/jasper-journal-review.timer"
    "/etc/systemd/system/timers.target.wants/jasper-journal-review.timer"
    "/usr/local/sbin/jasper-journal-review"
    "/var/lib/jasper/journal-review.state.json"
    "/usr/local/lib/jasper/install"
    "/usr/local/sbin/jasper-contained-build"
    "/root/.cache/pip"
    "/opt/jasper/jasper_aec3"
    "/opt/jasper/.cache/jasper_aec3.installed.fingerprint"
    "/var/lib/jasper/dtln"
    "/var/lib/jasper/aec3_sweep_variants.json"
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
    "/var/lib/jasper/wifi_guardian.env"
    "/var/lib/jasper/voice_provider_ids"
    "/var/lib/jasper/active_speaker_path_safety.json"
    "/var/lib/jasper/active_speaker_startup_load.json"
    "/var/lib/jasper/active_speaker_staged_config.json"
    "/var/lib/camilladsp/configs/active_speaker_staged_startup.yml"
    "/var/lib/camilladsp/configs/active_speaker_staged_startup.yml.lock"
    "/var/lib/jasper/active_speaker_calibration_level.json"
    "/var/lib/jasper/rate-storms"
    "/var/lib/jasper/aec_mode.env"
    "/var/lib/jasper/.aec_mode.env.lock"
    /var/lib/jasper/{,outputd_}assistant_volume_reference.json
    "/var/lib/jasper/audio_quality.env"
    "/var/lib/jasper/.audio_quality.env.lock"
    "/usr/local/sbin/jasper-render-asound-conf"
    "/etc/jasper/asoundrc.jasper.template"
    "/etc/systemd/system/camillagui.socket"
    "/etc/systemd/system/camillagui.service"
    "/etc/systemd/system/camillagui-proxy.service"
    "/etc/systemd/system/sockets.target.wants/camillagui.socket"
    "/opt/camillagui"
    "/etc/camillagui"
    "/var/lib/camillagui"
    "/var/log/camillagui.log"
    "/etc/systemd/system/jasper-camilla-recover.service"
    "/usr/local/sbin/jasper-camilla-recover"
    "/etc/systemd/system/jasper-system-web.service"
    "/etc/systemd/system/jasper-system-web.socket"
    "/etc/systemd/system/sockets.target.wants/jasper-system-web.socket"
    "/etc/systemd/system/jasper-chat-web.service"
    "/etc/systemd/system/jasper-chat-web.socket"
    "/etc/systemd/system/sockets.target.wants/jasper-chat-web.socket"
    "/etc/systemd/system/jasper-bluetooth-web.service"
    "/etc/systemd/system/jasper-bluetooth-web.socket"
    "/etc/systemd/system/sockets.target.wants/jasper-bluetooth-web.socket"
    "/etc/systemd/system/jasper-grouping-reconcile-trailing.service"
    "/usr/local/sbin/jasper-grouping-reconcile-trailing"
    "/usr/local/sbin/jasper-camilla-crossover-guard"
    "/etc/systemd/system/jasper-usbsink-volume.service"
    "/etc/systemd/system/multi-user.target.wants/jasper-usbsink-volume.service"
    "/etc/nginx/snippets/jts-proxy-headers.conf"
)

# Names in site-packages that earlier locks installed: pip deletes nothing that left the
# lock. Same removal condition.
JASPER_RETIRED_PYTHON_PACKAGES=(
    "jasper_aec3"
    "jasper_aec3-*.dist-info"
    "apiclient"
    "googleapiclient"
    "google_api_python_client-*.dist-info"
    "sklearn"
    "scikit_learn-*.dist-info"
    "scikit_learn.libs"
    "joblib"
    "joblib-*.dist-info"
    "narwhals"
    "narwhals-*.dist-info"
    "cloudpickle"
    "cloudpickle-*.dist-info"
    "threadpoolctl.py"
    "threadpoolctl-*.dist-info"
)

# Units of earlier installs: stopped and disabled before the file goes, so that none stays
# running or failed. Remove a row when every box has taken one install with it.
JASPER_RETIRED_UNITS=(
    "jasper-dongle-recover.service"
    "jasper-headphone-monitor.service"
    "jasper-usbgadget-forensics.path"
    "jasper-usbgadget-forensics.service"
    "jasper-enhanced-aec-reconcile.path"
    "jasper-enhanced-aec-install.service"
    "jasper-journal-review.timer"
    "jasper-journal-review.service"
    "camillagui.socket"
    "camillagui-proxy.service"
    "camillagui.service"
    "jasper-camilla-recover.service"
    "jasper-grouping-reconcile-trailing.service"
    # Folded into jasper-web; each socket must release its port before
    # install_systemd_units restarts jasper-web.socket.
    "jasper-system-web.socket"
    "jasper-system-web.service"
    "jasper-chat-web.socket"
    "jasper-chat-web.service"
    "jasper-bluetooth-web.socket"
    "jasper-bluetooth-web.service"
    "jasper-usbsink-volume.service"
)

# Lines of outputd.env that the daemon does not read. Same removal condition.
JASPER_RETIRED_OUTPUTD_KEYS=(
    "JASPER_OUTPUTD_SINK"
    "JASPER_OUTPUTD_CONTENT_BRIDGE"
    "JASPER_OUTPUTD_CONTENT_FORMAT"
    "JASPER_OUTPUTD_DAC_PCM"
    "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT"
    "JASPER_OUTPUTD_SHM_RING_PATH"
)

retire_python_packages() {
    local name
    for name in "${JASPER_RETIRED_PYTHON_PACKAGES[@]}"; do
        # shellcheck disable=SC2086  # a name can be a glob
        rm -rf -- "${INSTALL_DIR}"/.venv/lib/python3*/site-packages/${name} || true
    done
}

retire_leftovers() {
    local unit
    for unit in "${JASPER_RETIRED_UNITS[@]}"; do
        systemctl disable --now "${unit}" >/dev/null 2>&1 || true
        systemctl reset-failed "${unit}" 2>/dev/null || true
    done
    rm -rf -- "${JASPER_RETIRED_FILES[@]}" || true
    # Only here, after the `outputd` step: an older outputd reads an unset
    # content format as S16_LE, which cannot attach to the ring (ADR-0518), and
    # exits 78 on an active lane without its marker and ring path (ADR-0529).
    local key
    for key in "${JASPER_RETIRED_OUTPUTD_KEYS[@]}"; do
        jasper_env_file_unset "${JASPER_OUTPUTD_ENV_FILE:-/var/lib/jasper/outputd.env}" "${key}" 0640 || true
    done
}
