# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path

from jasper.camilla.client import MAIN_VOLUME_RAMP_SETTLE_S

# CamillaDSP 4.1.3 README, `volume_ramp_time`: "If left out or set to `null`,
# it defaults to 400 ms."
CAMILLA_DEFAULT_VOLUME_RAMP_MS = 400.0

_REPO = Path(__file__).resolve().parent.parent


def test_settle_budget_covers_camilladsp_default_ramp() -> None:
    assert MAIN_VOLUME_RAMP_SETTLE_S * 1000.0 >= CAMILLA_DEFAULT_VOLUME_RAMP_MS


def test_no_camilla_config_generator_emits_volume_ramp_time() -> None:
    """See ADR-0206."""
    # Match the key as an emitter would write it — a quoted dict key or a
    # line of YAML template text — so prose mentioning it does not trip.
    written = ('"volume_ramp_time"', "'volume_ramp_time'", "volume_ramp_time:")
    scanned = [
        *(_REPO / "jasper").rglob("*.py"),
        *(p for p in (_REPO / "deploy" / "bin").iterdir() if p.is_file()),
    ]
    # Tolerant decode: deploy/bin holds only scripts today, but the scan must
    # not become a hard error the day something binary lands beside them. A
    # byte that will not decode cannot spell the key anyway.
    offenders = sorted(
        str(path.relative_to(_REPO))
        for path in scanned
        if any(
            token in path.read_text(encoding="utf-8", errors="replace")
            for token in written
        )
    )
    assert offenders == [], (
        f"{offenders} now emit volume_ramp_time; re-check "
        "MAIN_VOLUME_RAMP_SETTLE_S against the value they write"
    )
