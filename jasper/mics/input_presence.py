# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Voice input (microphone) presence marker: the shared reader.

The reconciler writes one negative marker (no local AND no accessory mic),
because ``ConditionPathExists`` cannot express an AND. It is a start gate only:
it cannot say which half answered (read ``JASPER_LOCAL_MIC_PRESENT`` for that)
or that voice runs. It lives in ``/var/lib/jasper``, not ``/run``, so a no-input
box is gated from the first instant of boot. See ADR-0139.
"""
from __future__ import annotations

import os
from pathlib import Path

# Keep in lockstep with jasper-voice.service's ConditionPathExists path.
DEFAULT_VOICE_INPUT_ABSENT_MARKER = "/var/lib/jasper/voice-input-absent"


def voice_input_absent_marker_path() -> str:
    """The env override is for tests."""
    return os.environ.get(
        "JASPER_VOICE_INPUT_ABSENT_MARKER",
        DEFAULT_VOICE_INPUT_ABSENT_MARKER,
    )


def voice_input_absent_marker_lines() -> list[str]:
    """Marker body lines; ``[]`` when it is missing or unreadable.

    ``jasper.voice.mic_presence`` owns what the body means; it cannot be imported
    from here (it imports this module).
    """
    try:
        return Path(voice_input_absent_marker_path()).read_text().splitlines()
    except OSError:
        return []


def voice_parked_no_mic() -> bool:
    """True when the marker says there is no usable voice input, so jasper-voice
    is intentionally parked.

    Fail-safe to False: a failed stat must never *invent* a no-mic state.
    """
    try:
        return os.path.exists(voice_input_absent_marker_path())
    except OSError:
        return False
