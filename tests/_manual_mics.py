# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The shared fake push-to-talk remote every WakeLoop/PushToTalk test wants.
"""
from __future__ import annotations

import pytest

from jasper.accessories import status as accessory_status
from jasper.voice.push_to_talk import ManualMicRuntime


def publish_remote_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """jasper-input's status reports the `wiim_remote_2` adapter connected
    and subscribed, which a named hold needs before it opens a turn."""
    monkeypatch.setattr(
        accessory_status, "snapshot",
        lambda *_args: {"published": True, "bridges": {"wiim_remote_2": {
            "restarts": 0, "last_error": None,
            "link": {"connected": True, "subscribed": True},
        }}},
    )


def remote_mic(mic: object | None = None) -> ManualMicRuntime:
    """A `ManualMicRuntime` for the shared fake `wiim_remote_2` source.
    """
    return ManualMicRuntime(
        "wiim_remote_2", object() if mic is None else mic,
    )
