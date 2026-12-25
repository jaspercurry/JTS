# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Grouping member-config policy: what a bonded member's local CamillaDSP needs.

Only the leader needs a transform (the snapserver pipe sink plus leader-owned
L/R delays); members pick their channel in outputd, so every other shape keeps
the solo config. Every apply path uses this one policy, so a ``/sound`` save
while bonded keeps the leader on the pipe. Active followers use
``follower_config``. ``enable_rate_adjust`` is not member policy (ADR-0218).
"""
from __future__ import annotations

from typing import Any

from jasper.platform.env_load import GROUPING_ENV_FILE
from . import config
from .config import GroupingConfig
from .snapfifo import SNAPFIFO

# Resolve `load_config` / `is_active_leader` through the `config` module at call time. A
# from-import binds a private reference: imported while a test has monkeypatched
# ``jasper.grouping.config.load_config``, it sticks to the stub past the monkeypatch
# teardown (#1270).


def member_camilla_kwargs(
    cfg: GroupingConfig | None = None, *, path: str = GROUPING_ENV_FILE,
) -> dict[str, Any]:
    """The ``emit_sound_config(**kwargs)`` a member's config needs: the pipe sink plus any
    L/R delays for an ACTIVE LEADER, ``{}`` for every other shape."""
    if cfg is None:
        cfg = config.load_config(path)
    if not config.is_active_leader(cfg):
        return {}

    out: dict[str, Any] = {"playback_pipe_path": SNAPFIFO}
    if cfg.left_delay_ms > 0.0 or cfg.right_delay_ms > 0.0:
        # Per-channel delay requires distinct L/R room chains. The right one is explicitly
        # flat, never an accidental duplicate of the leader's.
        out["room_peqs_right"] = []
        out["channel_delays_ms"] = (cfg.left_delay_ms, cfg.right_delay_ms)
    return out
