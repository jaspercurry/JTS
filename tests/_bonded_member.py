# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared shape for "a bonded DUMB member this box can actually serve"."""

from __future__ import annotations

from typing import Any


def bonded_grouping_env(cfg: Any, **kw: Any) -> dict[str, str]:
    """`outputd_grouping_env` for a box whose saved topology permits a flat
    DAC output.
    """
    from jasper.multiroom.grouping_env import outputd_grouping_env

    kw.setdefault("flat_output_allowed", True)
    return outputd_grouping_env(cfg, **kw)
