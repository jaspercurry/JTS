# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shipped chip-AEC alignment proofs, keyed by hardware class.

Each row banks the ``K`` and ``SYS_DELAY`` one commissioned box measured for a
hardware class, so a fresh install on recognized hardware starts from that proof
and discloses, instead of parking on an absent artifact (ADR-0101).

``jasper-aec-commission --emit-class-entry`` prints a row ready to paste. A
per-unit artifact, once commissioned, always wins over a row here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from jasper.chip_aec.alignment import (
    HARDWARE_CLASS_IDENTITY_FIELDS,
    AlignmentIdentity,
    hardware_class_identity,
    hardware_class_key,
    identity_divergence,
    validate_banked_delays,
)


@dataclass(frozen=True)
class ShippedAlignment:
    """One hardware class's alignment, as measured on a commissioned box."""

    label: str
    # Exactly HARDWARE_CLASS_IDENTITY_FIELDS: K is a property of the class, so a
    # row that carried a serial would claim a proof it cannot transfer.
    identity: Mapping[str, Any]
    k_samples: int
    sys_delay: int
    # Derived from `identity`, so out of == and repr.
    class_identity: AlignmentIdentity = field(init=False, repr=False, compare=False)
    class_key: tuple[Any, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.label.strip():
            raise ValueError("shipped alignment label is required")
        validate_banked_delays(self.k_samples, self.sys_delay)
        object.__setattr__(
            self, "class_identity", hardware_class_identity(self.identity)
        )
        object.__setattr__(
            self, "class_key", hardware_class_key(self.class_identity)
        )

    def divergence(self, identity: AlignmentIdentity) -> tuple[str, ...]:
        """The class fields this row disagrees with a live box on."""

        return identity_divergence(
            self.class_identity, identity, fields=HARDWARE_CLASS_IDENTITY_FIELDS
        )


REGISTRY: tuple[ShippedAlignment, ...] = (
    # Measured on jts.local: K reproducible ±3 frames over 4 runs.
    ShippedAlignment(
        label='xvf3800_legacy_square_6ch on apple_usb_c_dongle',
        identity={
            'xvf_firmware': 'a1f70651e992d6f0bcff655b26925d33999b9c2d',
            'fixed_profile': '9e62ab0f4589a48f9918ce08974879ea41f381903da18c48e8e9a05ea595bb9e',
            'output_id': 'apple_usb_c_dongle',
            'output_pcm': 'single_alsa:outputd_dac',
            'output_rate': 48000,
            'output_channels': 2,
            'output_period': 128,
            'output_buffer': 256,
        },
        k_samples=248,
        sys_delay=48,
    ),
)


def _refuse_duplicate_classes(entries: Sequence[ShippedAlignment]) -> None:
    """Refuse two rows for one class; the second would shadow the first."""

    if len({entry.class_key for entry in entries}) != len(entries):
        raise ValueError("two shipped alignment rows share one hardware class")


_refuse_duplicate_classes(REGISTRY)


def for_identity(identity: AlignmentIdentity) -> ShippedAlignment | None:
    """What this box's hardware class ships, or None if unrecognized."""

    key = hardware_class_key(identity)
    return next((entry for entry in REGISTRY if entry.class_key == key), None)


def render_entry(identity: AlignmentIdentity, k_samples: int, sys_delay: int) -> str:
    """One commissioned alignment as a REGISTRY entry, ready to paste.

    Dropping the per-unit and recorded-only fields is what makes the proof
    transferable to a sibling box. The label is a starting point for whoever
    pastes it.
    """

    fields = "".join(
        f"        {name!r}: {getattr(identity, name)!r},\n"
        for name in HARDWARE_CLASS_IDENTITY_FIELDS
    )
    label = f"{identity.xvf_variant} on {identity.output_id}"
    return (
        "ShippedAlignment(\n"
        f"    label={label!r},\n"
        "    identity={\n"
        f"{fields}"
        "    },\n"
        f"    k_samples={k_samples},\n"
        f"    sys_delay={sys_delay},\n"
        ")"
    )
