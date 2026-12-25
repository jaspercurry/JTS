# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The single reader of *is usable voice input present?*, for every mic type.

Presence comes only from the reconciler-owned gate marker, never from an XVF
probe (that would call a working non-XVF mic absent). Accessory sources come
from their owner's file, never BlueZ or ``os.environ``. This record cannot tell
"no local mic" from "local mic" when a remote is paired; the doctor owns the
local half. XVF fields are enrichment only. See ADR-0139 and ADR-0233.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from jasper.accessories.mic_env import read_accessory_mic_sources
from jasper.platform.atomic_io import read_json_mapping
from jasper.platform.env_file import parse_env_mapping
from jasper.mics.input_presence import (
    voice_input_absent_marker_lines,
    voice_parked_no_mic,
)

# Keep in lockstep with the reconciler's default (jasper/aec/reconcile/runtime.py).
# JASPER_MIC_PROFILE_STATE_PATH overrides both.
DEFAULT_MIC_PROFILE_STATE_PATH = "/run/jasper-mic-profile/xvf3800.json"


def mic_profile_state_path() -> str:
    return os.environ.get(
        "JASPER_MIC_PROFILE_STATE_PATH", DEFAULT_MIC_PROFILE_STATE_PATH
    )


# The gate marker's ``reason=`` vocabulary. ``jasper-aec-reconcile``'s
# ``mark_absent`` is its only writer and may write nothing outside this set;
# anything else read back (an older build, a hand-edited marker) is
# ``MIC_ABSENT_UNKNOWN``.
MIC_ABSENT_NO_LOCAL_OR_ACCESSORY = "no_local_or_accessory_mic"
MIC_ABSENT_ACCESSORY_UNKNOWN = "accessory_mic_unknown"
MIC_ABSENT_XVF_CAPTURE_ABSENT = "xvf_capture_absent"
MIC_ABSENT_CHIP_AEC_VALIDATING = "chip_aec_validating"
MIC_ABSENT_UNKNOWN = "unknown"

MIC_ABSENT_REASONS: frozenset[str] = frozenset(
    {
        MIC_ABSENT_NO_LOCAL_OR_ACCESSORY,
        MIC_ABSENT_ACCESSORY_UNKNOWN,
        MIC_ABSENT_XVF_CAPTURE_ABSENT,
        MIC_ABSENT_CHIP_AEC_VALIDATING,
        MIC_ABSENT_UNKNOWN,
    }
)

#: ``summary``'s fallback when a park carries no ``detail=`` prose. Never the
#: ``reason`` code itself — that is a machine token, not a headline.
MIC_ABSENT_GENERIC_DETAIL = "no usable microphone detected"


@dataclass(frozen=True)
class MicPresence:
    """``present`` is the generic verdict (any input). The ``is_xvf`` block is
    populated only when the present local mic is a detected XVF3800."""

    present: bool
    #: Why absent, as a MIC_ABSENT_REASONS code; "" when present.
    reason: str = ""
    #: Operator prose for that code. Display only: switch on ``reason``.
    detail: str = ""
    # Push-to-talk source ids from jasper-accessory-reconcile. Non-empty means a
    # paired accessory mic satisfies the gate on its own; it does NOT imply
    # anything about the local mic.
    accessory_sources: tuple[str, ...] = ()
    is_xvf: bool = False  # present mic is a detected XVF3800 -> enrichment below
    alsa_card: str = ""
    variant: str = ""
    display_name: str = ""
    capture_channels: int | None = None
    chip_aec_supported: bool = False

    @property
    def parked(self) -> bool:
        """jasper-voice is parked for no usable input."""
        return not self.present

    @property
    def absent_confirmed(self) -> bool:
        """No usable voice input of any kind: status surfaces render it as one
        expected line, never a red failure."""
        return not self.present

    @property
    def accessory_present(self) -> bool:
        """*Paired*, not in use: nothing here observes the daemon."""
        return bool(self.accessory_sources)

    @property
    def accessory_summary(self) -> str:
        """Says *paired*, not *running*: neither source file says whether
        jasper-voice is up."""
        if not self.accessory_sources:
            return ""
        return "push-to-talk accessory paired: " + ", ".join(
            self.accessory_sources
        )

    @property
    def summary(self) -> str:
        if not self.present:
            why = self.detail or MIC_ABSENT_GENERIC_DETAIL
            return (
                f"input unavailable — {why}; jasper-voice is parked and "
                "reconciles automatically when the condition is resolved"
            )
        if self.is_xvf:
            bits = [self.alsa_card or "XVF3800"]
            if self.capture_channels:
                bits.append(f"{self.capture_channels}ch")
            bits.append(
                "chip-AEC capable" if self.chip_aec_supported else "no echo cancel"
            )
            local = f"present ({', '.join(bits)})"
            return f"{local}; {self.accessory_summary}" if (
                self.accessory_sources
            ) else local
        if self.accessory_sources:
            # Two shapes land here and this record cannot tell them apart: a
            # box with NO local mic and a paired remote, and one with a healthy
            # non-XVF local mic that also has a remote. So don't say "present",
            # and don't say that voice is *running*: the marker reports the
            # start gate only.
            return (
                f"voice-input gate open — {self.accessory_summary}; "
                "this record cannot see the local mic — the doctor's "
                "`mic ALSA card` / `mic capture` checks own that half"
            )
        return "present"


def _marker_fields() -> tuple[str, str]:
    """``(reason code, detail prose)`` from the marker body.

    An unrecognised ``reason=`` is ``MIC_ABSENT_UNKNOWN``, never the raw token.
    Without a ``detail=`` of its own, that token becomes the detail, so an
    older build's free-form reason still displays.
    """
    fields = parse_env_mapping("\n".join(voice_input_absent_marker_lines()))
    code = fields.get("reason", "")
    detail = fields.get("detail", "")
    if code and code not in MIC_ABSENT_REASONS and not detail:
        detail = code
    return (
        code if code in MIC_ABSENT_REASONS else MIC_ABSENT_UNKNOWN,
        detail,
    )


def read_mic_presence(state_path: str | None = None) -> MicPresence:
    """Never raises: a missing/corrupt enrichment JSON means "present, no XVF
    detail", and an unreadable accessory file means "no accessory".
    """
    # read_accessory_mic_sources deliberately propagates an unreadable file
    # (OSError/UnicodeDecodeError) and an unparsable one (ManualMicSourcesError,
    # a ValueError subclass); the gate writer must tell them apart.
    try:
        accessory_sources = read_accessory_mic_sources()
    except (OSError, UnicodeDecodeError, ValueError):
        accessory_sources = ()
    if voice_parked_no_mic():
        # accessory_sources is carried through rather than assumed empty: if
        # the marker is older than the accessory file, the record shows both
        # facts.
        reason, detail = _marker_fields()
        return MicPresence(
            present=False,
            reason=reason,
            detail=detail,
            accessory_sources=accessory_sources,
        )
    # A present non-XVF mic has no XVF JSON and is reported simply as present.
    payload = read_json_mapping(Path(state_path or mic_profile_state_path()))
    if payload and payload.get("present"):
        chan = payload.get("capture_channels")
        return MicPresence(
            present=True,
            accessory_sources=accessory_sources,
            is_xvf=True,
            alsa_card=str(payload.get("alsa_card_name") or ""),
            variant=str(payload.get("variant_id") or ""),
            display_name=str(payload.get("display_name") or ""),
            capture_channels=chan if isinstance(chan, int) else None,
            chip_aec_supported=bool(payload.get("chip_aec_supported")),
        )
    return MicPresence(present=True, accessory_sources=accessory_sources)
