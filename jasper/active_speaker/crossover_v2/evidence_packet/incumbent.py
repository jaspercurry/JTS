# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path
from typing import Any

from jasper.active_speaker.baseline_profile import (
    load_applied_baseline_profile_state,
    profile_blend_correction,
    profile_driver_corrections,
    profile_linearization,
)
from jasper.platform.json_fields import as_mapping, finite_float

from .offline_reads import FIELD_MALFORMED, SOURCE_UNREADABLE, absence, read_json


def read_applied_profile(path: Path | None) -> tuple[dict[str, Any] | None, str, str]:
    """The applied-profile SSOT, or the code for why there is none and the sentence behind it.

    One owner for "what is this speaker playing":
    :func:`~jasper.active_speaker.baseline_profile.load_applied_baseline_profile_state`,
    which collapses every failure into ``None``, so the REASON is read
    separately. A file that parsed but the loader rejected has three causes;
    the sentence ECHOES the document's own three self-describing fields rather
    than re-deriving that verdict.
    """

    if path is None:
        return None, "source_absent", "no applied baseline profile was supplied"
    profile = load_applied_baseline_profile_state(path)
    if profile is not None:
        return profile, "", ""
    raw, reason, detail = read_json(path)
    if reason:
        return None, reason, detail
    document = as_mapping(raw)
    return None, SOURCE_UNREADABLE, (
        "the file is not an applied baseline profile this install can read "
        f"(kind={document.get('kind')!r}, "
        f"artifact_schema_version={document.get('artifact_schema_version')!r}, "
        f"status={document.get('status')!r})"
    )


def applied_profile_source(path: Path | None) -> tuple[dict[str, Any] | None, str]:
    """The applied-profile SSOT, and why there is none when there is none, in words."""
    profile, reason, detail = read_applied_profile(path)
    return profile, detail or reason


def _incumbent_block(
    profile: dict[str, Any] | None,
    profile_reason: str,
    profile_detail: str,
) -> dict[str, Any]:
    """What the speaker is PLAYING: the applied profile's ``blend_correction``
    (what the graph carried).

    ``linearization`` is the same question for the other prescription class,
    read through
    :func:`~jasper.active_speaker.baseline_profile.profile_linearization`,
    which owns WHICH copy of that field is authoritative.

    The applied-profile SSOT answers both halves; the flow state records no
    applied graph and is arbitrarily behind after an apply through a door that
    never touches v2 state. That is load-bearing: a per-driver prescription is a
    TOTAL for every role it names, so a role's incumbent filters are DELETED by
    any document that names the role and does not repeat them.

    ``identity`` says WHICH profile the answer describes (``config.sha256``
    names the graph; the packet excludes absolute paths). Its
    ``applied_profile_displacement`` is unknown: the packet reads no CamillaDSP
    statefile.

    ``trim`` answers LEVEL rather than shape: see :func:`_incumbent_trim_block`.
    """

    # ``profile_blend_correction`` owns the same snapshot-first authority rule
    # as ``profile_linearization``, and keeps ``None`` (no readable profile)
    # apart from ``()`` (a profile that applied none).
    from_profile = profile_blend_correction(profile)
    linearization = profile_linearization(profile)
    trim = _incumbent_trim_block(profile)
    return {
        "from_applied_profile": (
            list(from_profile)
            if from_profile is not None
            # ``()`` means a profile applied no blend, so ``None`` beside a
            # READABLE profile is a malformed record, which ``absence``'s bare
            # ``field_null`` would spell like a missing one.
            else absence(
                profile_reason or FIELD_MALFORMED,
                False,
                "applied_baseline_profile.blend_correction",
                profile_detail if profile_reason
                else "the profile is readable but its blend_correction is not a list",
            )
        ),
        "identity": (
            {
                "candidate_fingerprint": profile.get("candidate_fingerprint"),
                "applied_at": profile.get("applied_at"),
                "config_sha256": as_mapping(profile.get("config")).get("sha256"),
                "applied_profile_displacement": absence(
                    "source_absent", False, "camilla_statefile", "no CamillaDSP statefile was supplied",
                ),
                "note": (
                    "which applied profile the filters below describe. A "
                    "packet built from a bank names the profile that was live "
                    "when the bank was pulled, not the one live now"
                ),
            }
            if profile
            else absence(profile_reason, False, "applied_baseline_profile", profile_detail)
        ),
        "note": (
            "a prescription is a TOTAL, not a delta: prescribe the whole "
            "correction the next round should apply, incumbent included"
        ),
        "linearization": {
            # Keyed on the PROFILE, not on what it holds: only a missing
            # profile leaves the question unanswered. Filters are copied
            # VERBATIM (`{biquad_type, freq, q, gain}`); rounding would cost a
            # reader the ability to reproduce the cascade.
            "from_applied_profile": (
                {
                    str(role): list(filters)
                    for role, filters in sorted(linearization.items())
                    if isinstance(role, str) and role.strip()
                }
                if profile
                else absence(
                    profile_reason, False, "applied_baseline_profile.linearization", profile_detail
                )
            ),
            "source": (
                "applied_baseline_profile.recomposition_snapshot.linearization, "
                "falling back to applied_baseline_profile.linearization"
            ),
            "note": (
                "the per-driver correction each branch is already carrying. A "
                "driver prescription is a TOTAL for every role it names: every "
                "filter listed here for a role you name and do not repeat is "
                "DELETED from the graph. A document may carry any filter listed "
                "here, shelves included, so repeat what you mean to keep. A "
                "shelf must LEAD its role's chain (or, a Highshelf taper, end "
                "it after a Lowshelf lead); the door refuses any other "
                "placement by name"
            ),
        },
        "trim": trim,
    }


def _incumbent_trim_block(profile: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Per role: what is APPLIED now, from the applied-profile SSOT's ``corrections``.

    The packet reads no flow state, so this round's own solve is ``None``, never a substituted 0.0.
    """

    out: dict[str, dict[str, Any]] = {}
    for role, correction in sorted(profile_driver_corrections(profile).items()):
        out[role] = {
            "applied_db": finite_float(as_mapping(correction).get("gain_db")),
            "round_resolved_db": None,
            "delta_db": None,
            "pinned_this_round": False,
        }
    return out
