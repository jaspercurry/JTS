# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The stable identity of one driver output target."""

from __future__ import annotations

from typing import Any


def _nonnegative_int(value: Any) -> int | None:
    try:
        out = int(value)
    except (TypeError, ValueError):
        return None
    return out if out >= 0 else None


def playback_target_signature(target: Any) -> dict[str, Any] | None:
    """Return the stable identity of a driver output target."""

    if not isinstance(target, dict):
        return None
    group_id = str(target.get("speaker_group_id") or "").strip() or None
    role = str(target.get("driver_role") or target.get("role") or "").strip().lower()
    output_index = _nonnegative_int(target.get("output_index"))
    if output_index is None:
        output_index = _nonnegative_int(target.get("physical_output_index"))
    if not (group_id or role or output_index is not None):
        return None
    return {
        "speaker_group_id": group_id,
        "role": role or None,
        "output_index": output_index,
        **({"output_variant": target["output_variant"]} if target.get("output_variant", "primary") != "primary" else {}),
    }
