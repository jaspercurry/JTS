#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Python runtime install steps. They assume install.sh's globals and
# `set -euo pipefail`.

seed_speaker_name_env() {
    # The /speaker wizard owns this file after the first install: an existing
    # path stays byte for byte. It runs before install_renderers, which renders
    # the name into AirPlay and BlueZ.
    local state_file="${STATE_DIR}/speaker_name.env"
    if [[ -e "${state_file}" || -L "${state_file}" ]]; then
        echo "  speaker name: preserving ${state_file}"
        return 0
    fi

    ensure_state_dir
    local system_hostname
    system_hostname="$(hostname 2>/dev/null || true)"
    local env_line
    env_line="$(
        PYTHONPATH="${REPO_DIR}" "${JASPER_SYSTEM_PYTHON:-python3}" - \
            "${ENV_DIR}/jasper.env" "${system_hostname}" <<'PY'
import os
import sys

from jasper.platform.env_load import parse_env_file
from jasper.identity.speaker_name import initial_name_from_hostname, quote_env_value

env_path, system_hostname = sys.argv[1:]
configured = os.environ.get("JASPER_HOSTNAME", "").strip()
if not configured:
    configured = parse_env_file(env_path).get("JASPER_HOSTNAME", "").strip()
hostname = configured or system_hostname
name = initial_name_from_hostname(hostname)
print(f"JASPER_SPEAKER_NAME={quote_env_value(name)}")
PY
    )"

    # link(2) creates the complete file or refuses an existing one, so a wizard
    # save that lands meanwhile wins. Not `ln -T`: macOS has no -T.
    local tmp
    tmp="$(mktemp "${STATE_DIR}/.speaker_name.env.seed.XXXXXX")"
    if ! printf '%s\n' "${env_line}" > "${tmp}"; then
        rm -f -- "${tmp}"
        echo "  ERROR: could not write fresh speaker name" >&2
        return 1
    fi
    if ! chmod 0644 "${tmp}"; then
        rm -f -- "${tmp}"
        echo "  ERROR: could not set fresh speaker-name permissions" >&2
        return 1
    fi
    if link "${tmp}" "${state_file}" 2>/dev/null; then
        rm -f -- "${tmp}"
        echo "  speaker name: ${env_line#JASPER_SPEAKER_NAME=}"
        return 0
    fi
    rm -f -- "${tmp}"
    if [[ -e "${state_file}" || -L "${state_file}" ]]; then
        echo "  speaker name: preserving ${state_file}"
        return 0
    fi
    echo "  ERROR: could not publish fresh speaker name" >&2
    return 1
}

# Renames each staged top-level entry into place, one at a time. See ADR-0252.
publish_staged_install_tree() {
    local staging="${INSTALL_DIR}/.staging" staged name
    for staged in "${staging}"/*; do
        [[ -e "${staged}" ]] || continue
        name="${staged##*/}"
        if [[ -e "${INSTALL_DIR}/${name}" || -L "${INSTALL_DIR}/${name}" ]]; then
            mv "${INSTALL_DIR}/${name}" "${staged}.prev" || return 1
        fi
        mv "${staged}" "${INSTALL_DIR}/${name}" || return 1
    done
    # Renamed out of the *.prev namespace first: the rollback globs it, so a
    # delete cut off partway here cannot leave a truncated .prev it would take
    # for a complete old copy.
    mv "${staging}" "${staging}.done" || return 1
    rm -rf -- "${staging}.done"
}

stage_install_tree() {
    remove_staged_install_tree
    install -d -m 0755 "${INSTALL_DIR}/.staging"
}

# --prune-empty-dirs: a deleted package's directory can stay in the checkout
# with only an excluded __pycache__, and an empty directory still imports.
copy_install_sources() {
    rsync -a --prune-empty-dirs --link-dest="${INSTALL_DIR}" \
        --exclude='.venv' --exclude='__pycache__' --exclude='.git' \
        --exclude='tests' --exclude='deploy' \
        --exclude='build' --exclude='*.egg-info' \
        "${REPO_DIR}/jasper" \
        "${REPO_DIR}/pyproject.toml" \
        "${INSTALL_DIR}/.staging/"
    # The daemons' own users cannot write __pycache__ here, so without this
    # they compile their whole import at every start.
    python3 -m compileall -q "${INSTALL_DIR}/.staging/jasper"
}

# The EXIT trap calls this through _call_if_defined, which disarms errexit: the
# explicit return is what stops a failed restore from reaching the rm below and
# deleting a live entry's only copy.
remove_staged_install_tree() {
    local staging="${INSTALL_DIR}/.staging" prev name restored failed=0
    rm -rf -- "${staging}.done"
    for prev in "${staging}"/*.prev; do
        [[ -e "${prev}" ]] || continue
        name="${prev##*/}"
        name="${name%.prev}"
        restored=no
        if [[ ! -e "${INSTALL_DIR}/${name}" && ! -L "${INSTALL_DIR}/${name}" ]] \
           || mv "${INSTALL_DIR}/${name}" "${staging}/${name}"; then
            if mv "${prev}" "${INSTALL_DIR}/${name}"; then
                restored=yes
            fi
        fi
        jasper_install_log \
            "event=install.staging_rollback entry=${name} restored=${restored}"
        [[ "${restored}" == yes ]] || failed=1
    done
    (( failed == 0 )) || return 1
    rm -rf -- "${staging}"
}

# scripts/deploy-to-pi.sh exports this from uv.lock with a sha256 for every
# package. There is no open-range fallback.
python_requirements_file() {
    printf '%s\n' "${REPO_DIR}/deploy/.requirements-$1.txt"
}

require_python_requirements() {
    local requirements
    requirements="$(python_requirements_file "$1")"
    [[ -f "${requirements}" ]] && return 0
    echo "install.sh: ${requirements} is missing. Deploy with scripts/deploy-to-pi.sh, which exports it from uv.lock." >&2
    return 1
}

# See ADR-0252. This IS the dependency install — the editable install after
# the publish takes --no-deps.
install_staged_dependencies() {
    local requirements key venv="${INSTALL_DIR}/.venv"
    requirements="$(python_requirements_file "$1")"
    key="$(sha256sum <"${requirements}" | cut -d' ' -f1)"
    artifact_is_current "${venv}/pyvenv.cfg" "${key}" || park_units_before_build
    "${venv}/bin/pip" install --require-hashes --no-deps -r "${requirements}"
    stamp_artifact "${venv}/pyvenv.cfg" "${key}"
}

install_jasper() {
    install -d -m 0755 "${INSTALL_DIR}"
    ensure_state_dir
    install -d -m 0755 "${ENV_DIR}"

    # Main re-narrows both compartments after the last step that writes them.
    ensure_secrets_dir
    ensure_intsecrets_dir

    local extra=full
    stage_install_tree
    copy_install_sources

    if [[ ! -d "${INSTALL_DIR}/.venv" ]]; then
        python3 -m venv "${INSTALL_DIR}/.venv"
    fi
    "${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip==26.1.2 wheel==0.47.0

    # Not in uv.lock: openwakeword requires tflite-runtime, which has no Python
    # 3.13 wheel. The lock's openwakeword-onnx group has the deps it does use.
    "${INSTALL_DIR}/.venv/bin/pip" install --no-deps openwakeword==0.6.0

    install_staged_dependencies "${extra}"
    publish_staged_install_tree
    "${INSTALL_DIR}/.venv/bin/pip" install --no-deps -e "${INSTALL_DIR}[${extra}]"

    stage_openwakeword_assets
    stage_wake_models
    seed_default_wake_model_env

    if [[ ! -f "${ENV_DIR}/jasper.env" ]]; then
        # A PortAudio device-name substring, not an ALSA pcm. The square mic's
        # card is "Array", the Flex linear one is "L16K6Ch".
        local mic_card
        mic_card=$(detect_card arecord 'xvf3800|respeaker.*(array|flex)|L16K6Ch' 'Array')
        echo "  ReSpeaker mic: ${mic_card}"
        # A wrong name here is what Spotify and AirPlay setup URLs advertise.
        local hostname_value="${JASPER_HOSTNAME:-$(hostname).local}"
        echo "  hostname: ${hostname_value}"
        sed \
            -e "s|JASPER_MIC_DEVICE=Array|JASPER_MIC_DEVICE=${mic_card}|" \
            -e "s|JASPER_AEC_MIC_DEVICE=Array|JASPER_AEC_MIC_DEVICE=${mic_card}|" \
            -e "s|^JASPER_HOSTNAME=.*|JASPER_HOSTNAME=${hostname_value}|" \
            "${REPO_DIR}/.env.example" > "${ENV_DIR}/jasper.env"
        chmod 0640 "${ENV_DIR}/jasper.env"
        echo
        echo "Created ${ENV_DIR}/jasper.env from template."
        echo "Pick a voice provider at http://${hostname_value}/assistant/voice/ before"
        echo "starting jasper-voice — there is no default."
        echo
    fi
    if [[ -n "${OUTPUT_DAC_ID:-}" ]]; then
        jasper_env_file_set "${ENV_DIR}/jasper.env" \
            JASPER_AUDIO_DAC_ID "${OUTPUT_DAC_ID}" 0640 0750
        echo "  audio DAC id: ${OUTPUT_DAC_ID}"
    fi
    render_voice_provider_ids_manifest
}

install_streambox_jasper() {
    install -d -m 0755 "${INSTALL_DIR}"
    ensure_state_dir
    install -d -m 0755 "${ENV_DIR}"

    local extra=streambox
    stage_install_tree
    copy_install_sources

    if [[ ! -d "${INSTALL_DIR}/.venv" ]]; then
        python3 -m venv "${INSTALL_DIR}/.venv"
    fi
    "${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip==26.1.2 wheel==0.47.0
    install_staged_dependencies "${extra}"
    publish_staged_install_tree
    "${INSTALL_DIR}/.venv/bin/pip" install --no-deps -e "${INSTALL_DIR}[${extra}]"

    local hostname_value="${JASPER_HOSTNAME:-$(hostname).local}"
    if [[ ! -f "${ENV_DIR}/jasper.env" ]]; then
        cat > "${ENV_DIR}/jasper.env" <<EOF
JASPER_HOSTNAME=${hostname_value}
JASPER_INSTALL_PROFILE=streambox
EOF
        chmod 0640 "${ENV_DIR}/jasper.env"
        echo "  streambox env: created ${ENV_DIR}/jasper.env"
    else
        jasper_env_file_set "${ENV_DIR}/jasper.env" \
            JASPER_INSTALL_PROFILE streambox 0640 0750
        echo "  streambox env: refreshed streambox defaults"
    fi
}
