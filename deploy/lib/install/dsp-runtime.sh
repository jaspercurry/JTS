#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# CamillaDSP and the outputd runtime graph, for deploy/install.sh.

_restart_outputd_for_readiness() {
    # An uncleared start counter can reach StartLimitAction=reboot (#5267).
    if ! systemctl reset-failed jasper-outputd.service 2>/dev/null; then
        echo "  ERROR: could not clear jasper-outputd's start-rate state; refusing the readiness restart" >&2
        return 1
    fi
    systemctl restart jasper-outputd.service
}

require_outputd_ready() {
    if [[ ! -x /opt/jasper/bin/jasper-outputd ]]; then
        echo "  ERROR: /opt/jasper/bin/jasper-outputd is missing or not executable" >&2
        return 1
    fi
    _restart_outputd_for_readiness || return 1
    systemctl is-active --quiet jasper-outputd.service || {
        echo "  ERROR: jasper-outputd.service did not become active" >&2
        journalctl -u jasper-outputd.service -n 40 --no-pager >&2 || true
        return 1
    }
    python3 - <<'PY'
import json
import socket
import sys
import time

path = "/run/jasper-outputd/control.sock"
deadline = time.monotonic() + 3.0
last_error = None
while time.monotonic() < deadline:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            sock.connect(path)
            sock.sendall(b"STATUS\n")
            body = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                body += chunk
        data = json.loads(body.decode("utf-8", errors="replace"))
        if data.get("backend") != "alsa":
            raise RuntimeError(f"backend={data.get('backend')!r}, expected 'alsa'")
        expected_dac = "outputd_dac"
        if data.get("dac", {}).get("pcm") != expected_dac:
            raise RuntimeError(
                f"dac.pcm={data.get('dac', {}).get('pcm')!r}, expected {expected_dac!r}"
            )
        sys.exit(0)
    except Exception as e:
        last_error = e
        time.sleep(0.1)
print(f"jasper-outputd STATUS probe failed: {last_error}", file=sys.stderr)
sys.exit(1)
PY
}

install_camilladsp() {
    install -d -m 0755 "${CAMILLA_DIR}" "${CAMILLA_CONF}"
    install -d -m 0755 /var/lib/camilladsp
    # jasper-web and the correction web write here as group `jasper`, so the mode
    # is right from the first creation.
    install -d -m 2775 -g jasper /var/lib/camilladsp/configs
    ensure_state_dir
    # The active_speaker* paths must equal the allowlist of
    # heal_shared_state_modes (state-and-secrets.sh).
    install -d -m 2770 -g jasper \
        /var/lib/jasper/correction \
        /var/lib/jasper/correction/calibration_mics \
        /var/lib/jasper/correction/tones \
        /var/lib/jasper/active_speaker \
        /var/lib/jasper/active_speaker/campaigns \
        /var/lib/jasper/active_speaker/sessions \
        /var/lib/jasper/active_speaker_captures \
        /var/lib/jasper/active_speaker_sweeps \
        /var/lib/jasper/active_speaker_stimuli

    if ! pinned_binary_current "${CAMILLA_DIR}/camilladsp" "${CAMILLA_SHA256}" \
            "${CAMILLA_VERSION#v}" --version; then
        local tmpdir
        tmpdir="$(mktemp -d)"
        echo "Fetching CamillaDSP ${CAMILLA_VERSION}..."
        curl -fsSL --retry 3 --retry-connrefused --max-time 300 \
            -o "${tmpdir}/${CAMILLA_TARBALL}" "${CAMILLA_URL}"
        echo "${CAMILLA_SHA256}  ${tmpdir}/${CAMILLA_TARBALL}" | sha256sum -c -
        tar -xzf "${tmpdir}/${CAMILLA_TARBALL}" -C "${tmpdir}" camilladsp
        install_file_atomic -m 0755 "${tmpdir}/camilladsp" "${CAMILLA_DIR}/camilladsp"
        stamp_pinned_binary "${CAMILLA_DIR}/camilladsp" "${CAMILLA_SHA256}"
        rm -rf "${tmpdir}"
        echo "Installed CamillaDSP to ${CAMILLA_DIR}/camilladsp"
    fi

    # A template: render_outputd_cutover_config writes the real one when the
    # Python package and the output hardware state are there.
    install -m 0644 \
        "${REPO_DIR}/deploy/camilladsp/outputd-cutover.yml" \
        "${CAMILLA_CONF}/outputd-cutover.yml"
}

run_captured_command() {
    # <output-variable> <command...>: print the combined output, keep it in the
    # variable and return the command's status.
    local output_variable="$1"
    shift
    local command_output
    if ! command_output="$("$@" 2>&1)"; then
        printf -v "${output_variable}" '%s' "${command_output}"
        printf '%s\n' "${command_output}"
        return 1
    fi
    printf -v "${output_variable}" '%s' "${command_output}"
    printf '%s\n' "${command_output}"
}

ensure_output_hardware_state() {
    # Before the startup graph: without this file its generator uses the global
    # 1024/2048 default.
    local output
    echo "  Writing output hardware state before Camilla statefile seed"
    if ! run_captured_command output env \
        JASPER_OUTPUT_HARDWARE_STATE_PATH=/run/jasper-output-hardware/output_hardware.json \
        JASPER_APLAY="${JASPER_APLAY:-aplay}" \
        /opt/jasper/.venv/bin/python -m jasper.cli.output_hardware --write; then
        return 1
    fi
}

render_outputd_cutover_config() {
    # The reconciler and jasper-output-topology-reset call this same command, so
    # one writer owns the graph that a box boots.
    local output
    echo "  Rendering outputd flat startup config (ring geometry)"
    if ! run_captured_command output \
        /opt/jasper/.venv/bin/jasper-sound render-flat-cutover; then
        return 1
    fi
}

ensure_outputd_camilla_statefile() {
    # The flat graph sends full range to the DAC. The active-speaker contract
    # picks it only for a declared passive mono or stereo layout; anything else
    # parks.
    local output
    echo "  Checking outputd Camilla statefile against active-speaker runtime contract"
    if ! run_captured_command output install_run_bounded 60 -- \
        /opt/jasper/.venv/bin/jasper-active-speaker runtime-safe-graph \
        --statefile /var/lib/camilladsp/outputd-statefile.yml \
        --flat-config "${CAMILLA_CONF}/outputd-cutover.yml" \
        --write-statefile; then
        return 1
    fi
    if [[ "${JASPER_RESTART_CAMILLA_ON_STATEFILE_REPAIR:-0}" == "1" ]] \
       && [[ "${output}" == *"statefile written: yes"* ]]; then
        echo "  Restarting jasper-camilla.service after statefile repair"
        systemctl restart jasper-camilla.service 2>/dev/null || \
            echo "  WARN: jasper-camilla restart failed after statefile repair. Check logs with: journalctl -u jasper-camilla -e"
    fi
}

reconcile_sound_dsp_state() {
    # The generated graph is a cache of the saved sound intent. Fails open: the
    # statefile step already made the current graph legal.
    local output
    if [[ ! -x /opt/jasper/.venv/bin/jasper-sound ]]; then
        echo "  WARN: jasper-sound CLI missing; skipping sound DSP reconcile"
        return 0
    fi
    echo "  Reconciling current sound DSP graph"
    local status
    set +e
    output="$(install_run_bounded 30 -- /opt/jasper/.venv/bin/jasper-sound reconcile-current-dsp --fail-open 2>&1)"
    status=$?
    set -e
    if (( status != 0 )); then
        printf '%s\n' "${output}"
        if (( status == 124 || status == 137 )); then
            echo "  WARN: sound DSP reconcile timed out after 30s; leaving current legal graph in place"
        else
            echo "  WARN: sound DSP reconcile command failed; leaving current legal graph in place"
        fi
        return 0
    fi
    printf '%s\n' "${output}"
}

ensure_crossover_camilla_statefile() {
    # The same contract as above, so a box with a tweeter gets a driver-domain or
    # a parked (silent) graph and never the flat one. Nothing starts camilla#2
    # here: the grouping reconciler repoints this file before it does.
    local output
    echo "  Seeding camilla#2 crossover statefile via active-speaker runtime contract"
    if ! run_captured_command output install_run_bounded 60 -- \
        /opt/jasper/.venv/bin/jasper-active-speaker runtime-safe-graph \
        --statefile /var/lib/camilladsp/crossover-statefile.yml \
        --flat-config "${CAMILLA_CONF}/outputd-cutover.yml" \
        --write-statefile; then
        return 1
    fi
}

