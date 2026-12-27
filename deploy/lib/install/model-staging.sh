#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Wake-word model files, for deploy/install.sh. Needs the venv.

stage_openwakeword_assets() {
    local openwakeword_models_dir
    openwakeword_models_dir="$(
        "${INSTALL_DIR}/.venv/bin/python" -c 'import importlib.util, pathlib; spec = importlib.util.find_spec("openwakeword");
if spec is None or spec.origin is None:
    raise SystemExit("openwakeword package not installed")
print(pathlib.Path(spec.origin).resolve().parent / "resources" / "models")'
    )"
    install -d -m 0755 -o root -g root "${openwakeword_models_dir}"
    OPENWAKEWORD_MODELS_DIR="${openwakeword_models_dir}" \
        "${INSTALL_DIR}/.venv/bin/python" -m jasper.cli.model_downloads \
            stage --registry openwakeword --required
}

stage_wake_models() {
    ensure_state_dir
    install -d -m 0755 -o root -g root /var/lib/jasper/wake
    # wake-events.sqlite3 and one WAV per event. Must equal the mode that
    # heal_shared_state_modes sets.
    install -d -m 0770 -o root -g jasper /var/lib/jasper/wake-events
    if ! "${INSTALL_DIR}/.venv/bin/python" -m jasper.cli.model_downloads \
            stage --registry wake --optional \
            --optional-timeout 30 --optional-retries 2; then
        echo "  warning: one or more wake-word model downloads failed"
        echo "  affected registry rows may remain unavailable"
        echo "  redeploy (bash scripts/deploy-to-pi.sh) once the speaker is online to retry the downloads"
    fi
}

seed_default_wake_model_env() {
    # Fails the install when a fresh speaker has no default wake model file.
    "${INSTALL_DIR}/.venv/bin/python" -m jasper.cli.model_downloads seed-wake-default
}
