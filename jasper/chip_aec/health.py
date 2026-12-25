# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One judge for whether this box's chip-AEC alignment is healthy.

Turns one alignment pass into the verdict (status, reason, action) that
`jasper.aec.reconcile.runtime` publishes as the
`JASPER_AEC_CHIP_AEC_ALIGNMENT_*` record.

Match on `status` and `action` (against `ACTION_RECOMMISSION`); never on
`reason`, which is operator text. Pure: no device, filesystem, service or env
access.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

from jasper.platform.shell_env import render_shell_assignments as _render_shell_assignments

# The identity fields that name THIS physical box rather than its hardware
# class: a divergence only here is disclosed, not refused (ADR-0101). Defined
# here so this udev-path judge does not import alignment's dependencies.
PER_UNIT_IDENTITY_FIELDS = frozenset({"xvf_serial", "output_hardware_key"})

STATUS_READY = "ready"
STATUS_DISCLOSED_STALE = "disclosed_stale"
STATUS_CHECKING = "checking"
STATUS_UNAVAILABLE = "unavailable"
STATUS_FAULT = "fault"

ACTION_RECOMMISSION = "Run sudo jasper-aec-commission"
ACTION_WAIT_FOR_OUTPUTD = "Wait for jasper-outputd to restart, then run the reconciler"
ACTION_INSPECT_ALIGNMENT = (
    "Inspect jasper-aec-init and jasper-outputd, then run the reconciler"
)
ACTION_INSPECT_OUTPUTD = "Inspect jasper-outputd, then run the reconciler"
ACTION_INSPECT_BRIDGE = "Inspect jasper-aec-bridge, then run the reconciler"
ACTION_RECONNECT_XVF = "Reconnect the managed XVF3800 microphone"
ACTION_CONNECT_SUPPORTED_XVF = "Connect a supported XVF microphone"

REASON_APPLIED = "commissioned alignment applied and verified"
REASON_NOT_COMMISSIONED = (
    "chip-AEC alignment is not commissioned for this hardware/output identity; "
    "the chip runs on the default SYS_DELAY"
)
REASON_OUTPUTD_ENV_STALE = "jasper-outputd has not loaded the current output declaration"
REASON_REAPPLY_FAILED = (
    "chip-AEC alignment reapply failed; the mic is captured directly with no echo cancel"
)
REASON_REFERENCE_PRODUCER_DOWN = (
    "final chip-reference producer failed to start; the mic is captured directly "
    "with no echo cancel"
)
REASON_BRIDGE_FAILED = (
    "chip-AEC bridge failed after alignment reapply; the mic is captured directly "
    "with no echo cancel"
)
REASON_VALIDATING = "validating commissioned alignment"
REASON_XVF_ABSENT = "managed XVF is not present"

# What one alignment pass resolved. APPLIED: the chip holds a banked K.
# COMMISSION_REQUIRED: it is armed on the default SYS_DELAY (ADR-0450).
# OUTPUTD_ENV_STALE and REAPPLY_FAILED are jasper-aec-init's exits; the rest are
# what the reconciler sees around a pass.
APPLIED = "applied"
COMMISSION_REQUIRED = "commission_required"
OUTPUTD_ENV_STALE = "outputd_env_stale"
REAPPLY_FAILED = "reapply_failed"
REFERENCE_PRODUCER_DOWN = "reference_producer_down"
BRIDGE_FAILED = "bridge_failed"
CHECKING = "checking"
XVF_ABSENT = "xvf_absent"
XVF_UNUSABLE = "xvf_unusable"
DISCLOSED = "disclosed"

# disposition -> (status, reason, action); None takes the caller's own text.
_DISPOSITIONS = {
    COMMISSION_REQUIRED: (
        STATUS_DISCLOSED_STALE, REASON_NOT_COMMISSIONED, ACTION_RECOMMISSION,
    ),
    OUTPUTD_ENV_STALE: (
        STATUS_DISCLOSED_STALE, REASON_OUTPUTD_ENV_STALE, ACTION_WAIT_FOR_OUTPUTD,
    ),
    REAPPLY_FAILED: (STATUS_FAULT, REASON_REAPPLY_FAILED, ACTION_INSPECT_ALIGNMENT),
    REFERENCE_PRODUCER_DOWN: (
        STATUS_FAULT, REASON_REFERENCE_PRODUCER_DOWN, ACTION_INSPECT_OUTPUTD,
    ),
    BRIDGE_FAILED: (STATUS_FAULT, REASON_BRIDGE_FAILED, ACTION_INSPECT_BRIDGE),
    CHECKING: (STATUS_CHECKING, REASON_VALIDATING, ""),
    XVF_ABSENT: (STATUS_UNAVAILABLE, REASON_XVF_ABSENT, ACTION_RECONNECT_XVF),
    XVF_UNUSABLE: (STATUS_UNAVAILABLE, None, ACTION_CONNECT_SUPPORTED_XVF),
    DISCLOSED: (STATUS_DISCLOSED_STALE, None, None),
}

def render_shell_assignments(values: Mapping[str, str]) -> str:
    """One `KEY=quoted-value` line per pair; whitespace collapsed onto one line."""

    return _render_shell_assignments(
        {key: " ".join(value.split()) for key, value in values.items()}
    )


STATUS_KEY = "JASPER_AEC_CHIP_AEC_ALIGNMENT_STATUS"
REASON_KEY = "JASPER_AEC_CHIP_AEC_ALIGNMENT_REASON"
ACTION_KEY = "JASPER_AEC_CHIP_AEC_ALIGNMENT_ACTION"
ENV_KEYS = (STATUS_KEY, REASON_KEY, ACTION_KEY)


@dataclass(frozen=True)
class AlignmentHealth:
    status: str
    reason: str = ""
    action: str = ""

    @property
    def echo_cancelling(self) -> bool:
        """The chip is cancelling echo on the wake path.

        `disclosed_stale` counts only when it asks for a commission: the chip is
        then armed on a K not proven for this box (ADR-0101, ADR-0450). Every
        other disclosure leaves the chip bypassed or the mic direct.
        """

        return self.status == STATUS_READY or (
            self.status == STATUS_DISCLOSED_STALE
            and self.action == ACTION_RECOMMISSION
        )

    def to_env(self) -> dict[str, str]:
        return {
            STATUS_KEY: self.status,
            REASON_KEY: self.reason,
            ACTION_KEY: self.action,
        }

    def to_shell(self) -> str:
        """The record as `KEY=quoted-value` lines. The reconciler parses them as
        data and never executes them."""

        return render_shell_assignments(self.to_env())

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> AlignmentHealth:
        """Read a published record back, leniently: an unknown status travels
        rather than raising, and an absent record reads as an empty status."""

        return cls(
            status=env.get(STATUS_KEY, ""),
            reason=env.get(REASON_KEY, ""),
            action=env.get(ACTION_KEY, ""),
        )


def alignment_health(
    disposition: str,
    *,
    reason: str = "",
    action: str = "",
    shipped_label: str = "",
    identity_diff: Sequence[str] = (),
) -> AlignmentHealth:
    """Judge one chip-AEC alignment pass.

    A proof that stopped describing this box is applied and disclosed, not
    parked (ADR-0101): `shipped_label` (a sibling's proof) or `identity_diff`
    (the compared identity fields that moved) turns APPLIED into
    `disclosed_stale` while the chip keeps its alignment. They are mutually
    exclusive.

    `reason`/`action` are read only where the disposition declares None.
    """

    fixed = _DISPOSITIONS.get(disposition)
    if fixed is not None:
        status, fixed_reason, fixed_action = fixed
        return AlignmentHealth(
            status,
            reason if fixed_reason is None else fixed_reason,
            action if fixed_action is None else fixed_action,
        )
    if disposition != APPLIED:
        raise ValueError(f"unknown alignment disposition: {disposition!r}")

    if shipped_label:
        disclosure = (
            f"running on the shipped class alignment for {shipped_label}; "
            "run sudo jasper-aec-commission to personalize it to this unit"
        )
    elif identity_diff:
        disclosure = (
            (
                "commissioned alignment was measured on a different unit"
                if set(identity_diff) <= PER_UNIT_IDENTITY_FIELDS
                else "commissioned alignment no longer matches this hardware class"
            )
            + f" ({', '.join(identity_diff)})"
        )
    else:
        disclosure = ""
    return AlignmentHealth(
        status=STATUS_DISCLOSED_STALE if disclosure else STATUS_READY,
        reason=disclosure or REASON_APPLIED,
        action=ACTION_RECOMMISSION if disclosure else "",
    )
