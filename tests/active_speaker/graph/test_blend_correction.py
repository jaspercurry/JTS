# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Decision 10's blend-region correction: the emitter's clamps and the
persisted-incumbent reader.
"""

from __future__ import annotations


import pytest

from jasper.active_speaker.tune.applied import profile_blend_correction
from jasper.active_speaker.graph.emit.baseline import emit_active_speaker_baseline_config
from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError

from tests.measurement_session_fixtures import _preset

# --------------------------------------------------------------------------- #
# 6-10. the clamps
# --------------------------------------------------------------------------- #


def test_the_emitter_refuses_a_boost_rather_than_clamping_it():
    """The SECOND, independent place cuts-only is enforced."""

    with pytest.raises(ActiveSpeakerConfigError, match="must not exceed"):
        emit_active_speaker_baseline_config(
            _preset(),
            playback_device="hw:CARD=X,DEV=0",
            blend_correction=[
                {"biquad_type": "Peaking", "freq": 1900.0, "q": 2.0, "gain": 0.1},
            ],
        )


@pytest.mark.parametrize(
    ("entry", "match"),
    [
        ({"biquad_type": "Highshelf", "freq": 1.9e3, "q": 2.0, "gain": -1.0},
         "must be one of"),
        ({"biquad_type": "Peaking", "freq": 0.0, "q": 2.0, "gain": -1.0},
         "must be positive"),
        ({"biquad_type": "Peaking", "freq": 1.9e3, "q": -2.0, "gain": -1.0},
         "must be positive"),
        ({"biquad_type": "Peaking", "freq": float("inf"), "q": 2.0, "gain": -1.0},
         "finite"),
        ("not-a-mapping", "must be a mapping"),
    ],
    ids=["shelf", "zero-freq", "negative-q", "infinite-freq", "not-a-mapping"],
)
def test_the_emitter_gate_refuses_every_malformed_entry(entry, match):
    with pytest.raises(ActiveSpeakerConfigError, match=match):
        emit_active_speaker_baseline_config(
            _preset(), playback_device="hw:CARD=X,DEV=0", blend_correction=[entry],
        )


def _emitted(blend) -> str:
    return emit_active_speaker_baseline_config(
        _preset(), playback_device="hw:CARD=X,DEV=0", blend_correction=blend,
    )


def test_the_blend_block_is_pre_split_and_above_the_headroom_gain():
    """Placement IS the safety argument, so placement is asserted, not assumed."""

    yaml = _emitted([
        {"biquad_type": "Peaking", "freq": 1900.0, "q": 2.0, "gain": -2.5},
    ])
    pipeline = yaml.split("pipeline:", 1)[1]

    blend_at = pipeline.index("as_blend_1")
    headroom_at = pipeline.index("active_baseline_headroom")
    split_at = pipeline.index("split_active_")
    assert blend_at < headroom_at < split_at


def test_the_correction_is_common_mode_by_construction():
    """One summed fact, one filter, on both program channels and nowhere else."""

    yaml = _emitted([
        {"biquad_type": "Peaking", "freq": 1900.0, "q": 2.0, "gain": -2.5},
    ])
    pipeline = yaml.split("pipeline:", 1)[1]

    steps = [
        line.strip() for line in pipeline.splitlines()
        if "as_blend_1" in line
    ]
    assert len(steps) == 1, f"the blend filter is wired {len(steps)} times"
    lines = pipeline.splitlines()
    index = next(i for i, line in enumerate(lines) if "as_blend_1" in line)
    assert "channels: [0, 1]" in lines[index - 1]
    after_split = pipeline.split("split_active_", 1)[1]
    assert "as_blend" not in after_split


def test_a_candidate_with_no_blend_correction_emits_the_same_graph_as_before():
    """Absent means absent: no filter definition, no pipeline step, no
    difference from a graph written before this stage existed."""

    assert _emitted(None) == _emitted([]) == _emitted(())
    assert "as_blend" not in _emitted(None)


def _headroom_gain(yaml: str) -> str:
    block = yaml.split("active_baseline_headroom:", 1)[1]
    return block.split("gain:", 1)[1].splitlines()[0].strip()


def test_the_blend_stage_charges_no_headroom():
    """The graph's gain staging is byte-identical with and without the stage."""

    plain = _emitted(None)
    with_blend = _emitted([
        {"biquad_type": "Peaking", "freq": 1900.0, "q": 2.0, "gain": -3.0},
    ])
    assert _headroom_gain(plain) == _headroom_gain(with_blend)


# --------------------------------------------------------------------------- #
# 11-14. the iteration
# --------------------------------------------------------------------------- #


_CORRUPT_PROFILE_SHAPES = [
    [{"biquad_type": "Peaking", "freq": "1900", "q": 2.0, "gain": -1.0}],
    [{"biquad_type": "Peaking", "freq": 1900.0, "q": 2.0, "gain": -1.0}, "not-a-mapping"],
    ["not-a-mapping"],
]


@pytest.mark.parametrize("raw,expected", [
    *[(corrupt, tuple(corrupt)) for corrupt in _CORRUPT_PROFILE_SHAPES],
    (None, ()), ("text", None), (7, None), ({"a": 1}, None),
])
def test_the_profile_reader_keeps_every_entry_and_tells_unknown_from_empty(raw, expected):
    """A corrupt list is kept whole for the emitter to refuse, never truncated."""
    assert profile_blend_correction({"recomposition_snapshot": {"blend_correction": raw}}) == expected
