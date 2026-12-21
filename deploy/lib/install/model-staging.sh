#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Model asset staging helpers for deploy/install.sh.
#
# install_jasper calls these after the venv + editable install exist.
# The Python module owns the shared exists/hash/download/failure-count
# logic so pytest can exercise it without sourcing the root installer.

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
    # Wake-event telemetry: wake-events.sqlite3 + per-event WAVs, written by
    # jasper-voice (User=jasper-voice, Group=jasper, UMask=0007 -> 0660) and
    # read by the other jasper-group daemons. 0770 group `jasper` is the mode
    # heal_shared_state_modes asserts here; the two must not disagree.
    install -d -m 0770 -o root -g jasper /var/lib/jasper/wake-events
    if ! "${INSTALL_DIR}/.venv/bin/python" -m jasper.cli.model_downloads \
            stage --registry wake --optional \
            --optional-timeout 30 --optional-retries 2; then
        echo "  warning: one or more wake-word model downloads failed"
        echo "  affected registry rows may remain unavailable"
        echo "  re-run install.sh once you're online to retry the downloads"
    fi
}

seed_default_wake_model_env() {
    # Fails the install when a fresh speaker has no default wake model file.
    "${INSTALL_DIR}/.venv/bin/python" -m jasper.cli.model_downloads seed-wake-default
}
