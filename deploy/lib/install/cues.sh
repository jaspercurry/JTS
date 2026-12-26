#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Audio cue regeneration for deploy/install.sh.

regenerate_audio_cues() {
    # So that the failure cues exist before the daemon needs them. Without a voice provider
    # jasper-cues makes a chime (AGENTS.md non-negotiable 6, #4814). Not fatal: the daemon
    # tries again at each start.
    if [[ ! -x /opt/jasper/.venv/bin/jasper-cues ]]; then
        echo "  (jasper-cues not on PATH yet — will run on first daemon boot)"
        return 0
    fi
    echo "  Regenerating audio cues..."
    # Do NOT source jasper.env before this: load_env_files keeps what is already in the
    # environment, so voice_provider.env could then not override it.
    if ! install_run_bounded 300 -- /opt/jasper/.venv/bin/jasper-cues regenerate; then
        echo "  WARNING: cue regenerate failed unexpectedly. " \
             "Daemon will retry at startup. To force a refresh later: " \
             "sudo systemctl restart jasper-voice"
    fi
}
