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

# `load_config` / `is_active_leader` are resolved through the `config` module
# at call time (``config.load_config`` / ``config.is_active_leader``), NOT
# captured via ``from .config import ...``: a from-import binds a private
# reference at import time, so if this module is imported while a test has
# monkeypatched ``jasper.multiroom.config.load_config`` (the grouping-doctor
# tests do), the reference sticks to the stub past the monkeypatch teardown
# (#1270). Call-time resolution honours both the patch and its teardown.


def member_camilla_kwargs(
    cfg: GroupingConfig | None = None, *, path: str = GROUPING_ENV_FILE,
) -> dict[str, Any]:
    """The ``emit_sound_config(**kwargs)`` a member's config needs, derived from
    grouping state.

    ACTIVE LEADER: ``playback_pipe_path`` (the bonded-leader pipe sink), plus
    the leader's L/R delays when it carries any. Every other shape: ``{}`` —
    the emitter's own solo defaults, byte-for-byte unchanged.

    ``cfg`` defaults to a fresh read of ``grouping.env`` (the wizard
    apply paths); the reconciler passes its already-resolved ``cfg``.
    """
    if cfg is None:
        cfg = config.load_config(path)
    if not config.is_active_leader(cfg):
        return {}

    out: dict[str, Any] = {"playback_pipe_path": SNAPFIFO}
    if cfg.left_delay_ms > 0.0 or cfg.right_delay_ms > 0.0:
        # Non-zero per-channel delay requires distinct L/R room chains. If a
        # follower room PEQ has not been measured yet, the right room segment is
        # explicitly flat rather than an accidental duplicate of the leader's
        # room PEQ chain.
        out["room_peqs_right"] = []
        out["channel_delays_ms"] = (cfg.left_delay_ms, cfg.right_delay_ms)
    return out
