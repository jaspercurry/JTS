# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pin the CamillaDSP readback double against real CamillaDSP output."""

from __future__ import annotations

from pathlib import Path

from jasper.active_speaker.graph.proof.dynamic_bass import _normalized_graph_fingerprint
from tests._camilla_readback_double import camilla_default_filled

_FIXTURES = Path(__file__).parents[2] / "fixtures" / "camilla_readback"
_EMITTED = _FIXTURES / "jts_emitted_active_baseline.yml"
_READBACK = _FIXTURES / "camilladsp_4.1.3_getconfig.yml"


def test_double_reproduces_real_camilladsp_readback() -> None:
    """The double default-fills exactly what CamillaDSP 4.1.3 filled in."""

    emitted = _EMITTED.read_text(encoding="utf-8")
    real_readback = _READBACK.read_text(encoding="utf-8")

    assert _normalized_graph_fingerprint(
        camilla_default_filled(emitted)
    ) == _normalized_graph_fingerprint(real_readback)


def test_raw_emitted_config_never_matches_the_readback() -> None:
    """The asymmetry the double exists to model is real, not theoretical."""

    emitted = _EMITTED.read_text(encoding="utf-8")
    real_readback = _READBACK.read_text(encoding="utf-8")

    assert _normalized_graph_fingerprint(emitted) != _normalized_graph_fingerprint(
        real_readback
    )
