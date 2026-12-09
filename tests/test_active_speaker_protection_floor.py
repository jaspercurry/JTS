# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Contract pins for the declared tweeter protection floor (issue #2491).

A crossover candidate below the tweeter's own declared protective high-pass
floor used to pass unseen. Three layers now hold it:

* the clamp: the derived defense-in-depth high-pass (``2.0 x fc``) is raised
  to the declared floor, so it never follows a low corner DOWN;
* the crossover preview discloses a below-floor candidate at confirm time;
* the apply-time gate,
  ``camilla_yaml.gates._assert_tweeter_crossover_honours_declared_floor``
  (section (g)), refuses a below-floor corner at the baseline emitter and
  invents no floor where the operator declared none.

The two real-box fixtures in ``tests/fixtures/active_speaker_protection_floor_20260814/``
are design drafts captured from jts.local's first sanctioned composite arm
(issue #2491's closing comment), their stored declarations moved to the
current shape (#2902): the 2000 Hz draft that produced the 4000 Hz protective
high-pass, and the honestly re-issued 5000 Hz draft that did arm.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from jasper.active_speaker.camilla_yaml import (
    emit_active_speaker_baseline_config,
    emit_active_speaker_commissioning_config,
    emit_active_speaker_startup_config,
)
from jasper.active_speaker.camilla_yaml.gates import (
    EMIT_GATE_TWEETER_CROSSOVER_BELOW_DECLARED_FLOOR,
    _assert_tweeter_crossover_honours_declared_floor,
)
from jasper.active_speaker.crossover_preview import build_crossover_preview
from jasper.active_speaker.design_draft import DRIVER_RESEARCH_KIND
from jasper.active_speaker.driver_protection import (
    declared_protection_highpass_floor_hz,
    protection_highpass_floor_satisfied,
)
from jasper.active_speaker.profile import ActiveSpeakerConfigError
from jasper.active_speaker.preset_binding import compile_preset_from_crossover_preview
from jasper.active_speaker.staging import stage_protected_startup_config
from jasper.active_speaker.test_signal_plan import (
    PROTECTIVE_TWEETER_HP_MULTIPLIER,
    protective_tweeter_highpass_frequency_hz,
    strictest_crossover_highpass_hz,
)
from jasper.audio_routes.output_topology import OutputTopology
from tests._log_events import event_fields
from tests.active_speaker_fixtures import (
    mono_output_topology,
    research_design_draft,
    valid_camilla_config as _valid_config,
)

REAL_BOX_FIXTURES = Path(__file__).parent / "fixtures" / (
    "active_speaker_protection_floor_20260814"
)
BELOW_FLOOR_DRAFT = REAL_BOX_FIXTURES / "design-draft-2000hz-below-floor.json"
AT_FLOOR_DRAFT = REAL_BOX_FIXTURES / "design-draft-5000hz-at-floor.json"


def _highpass_filters(cutoff_hz: float) -> list[dict[str, Any]]:
    return [{
        "kind": "highpass",
        "cutoff_hz": cutoff_hz,
        "minimum_slope_db_per_octave": 24.0,
        "family_or_equivalent": "equivalent_or_steeper",
    }]


def _driver_research(
    *,
    fc_hz: float,
    tweeter_floor_hz: float | None = None,
    woofer_floor_hz: float | None = None,
) -> dict[str, Any]:
    # #2603: the declared floor has ONE owner now. This fixture used to state
    # it twice -- a recommended_highpass_hz of 1500 alongside a separately
    # typed required_protection_filters cutoff -- which is the exact shape the
    # 2026-08-17 ruling collapsed. The floor is now declared once, as the
    # driver's minimum recommended crossover, and the protective high-pass
    # DERIVES from it. "Undeclared" means the owner is genuinely absent, which
    # is what keeps the never-nanny cases below honest.
    tweeter: dict[str, Any] = {
        "role": "tweeter",
        "manufacturer": "Eminence",
        "model": "F110M-8",
        "sources": ["https://example.test/tweeter"],
    }
    if tweeter_floor_hz is not None:
        tweeter["recommended_highpass_hz"] = tweeter_floor_hz
    woofer: dict[str, Any] = {
        "role": "woofer",
        "manufacturer": "Dayton Audio",
        "model": "Epique E150HE-44",
        "usable_frequency_range_hz": [45, 8000],
        "recommended_lowpass_hz": fc_hz,
        "sources": ["https://example.test/woofer"],
    }
    if woofer_floor_hz is not None:
        woofer["recommended_highpass_hz"] = woofer_floor_hz
    return {
        "kind": DRIVER_RESEARCH_KIND,
        "drivers": [woofer, tweeter],
        "crossover_candidates": [{
            "between_roles": ["woofer", "tweeter"],
            "frequency_hz": fc_hz,
            "filter_type": "Linkwitz-Riley",
            "slope_db_per_octave": 24,
            "confidence": "medium",
        }],
    }


def _preview(
    topology: OutputTopology,
    *,
    fc_hz: float,
    tweeter_floor_hz: float | None = None,
    woofer_floor_hz: float | None = None,
) -> dict[str, Any]:
    return build_crossover_preview(
        research_design_draft(
            topology,
            _driver_research(
                fc_hz=fc_hz,
                tweeter_floor_hz=tweeter_floor_hz,
                woofer_floor_hz=woofer_floor_hz,
            ),
            created_at="2026-08-14T12:00:00Z",
        ),
    )


def _preset(topology: OutputTopology, preview: dict[str, Any]):
    preset, issues, _gates = compile_preset_from_crossover_preview(topology, preview)
    assert issues == [], issues
    assert preset is not None
    return preset


def _stage(tmp_path: Path, topology: OutputTopology, preview: dict[str, Any]) -> dict:
    return stage_protected_startup_config(
        topology,
        crossover_preview=preview,
        config_path=tmp_path / "active_staged.yml",
        metadata_path=tmp_path / "active_staged.json",
        validate=_valid_config,
        created_at="2026-08-14T13:00:00Z",
    )


# --- (a) the clamp: a below-floor candidate is raised TO the floor -----------


def test_below_floor_candidate_clamps_protective_highpass_to_the_declared_floor(
    tmp_path: Path,
) -> None:
    topology = mono_output_topology()
    preview = _preview(topology, fc_hz=2000, tweeter_floor_hz=5000)
    preset = _preset(topology, preview)

    assert preset.drivers["tweeter"].protection_highpass_floor_hz == 5000.0
    # The pre-fix derivation was 2000 * 2.0 = 4000 -- below the floor.
    assert protective_tweeter_highpass_frequency_hz(preset, "tweeter") == 5000.0

    staged = _stage(tmp_path, topology, preview)
    text = (tmp_path / "active_staged.yml").read_text(encoding="utf-8")

    assert staged["config"]["tweeter_protective_highpass_hz"] == 5000.0
    assert "freq: 5000.0000" in text
    assert "freq: 4000.0000" not in text


# --- (b) no regression to clamp-always --------------------------------------


def test_at_or_above_floor_candidate_keeps_the_derived_multiple() -> None:
    topology = mono_output_topology()

    at_floor = _preset(topology, _preview(topology, fc_hz=5000, tweeter_floor_hz=5000))
    above = _preset(topology, _preview(topology, fc_hz=6000, tweeter_floor_hz=5000))

    # ``>=`` boundary: crossing exactly AT the floor honours it, and the derived
    # multiple (10000) wins over the floor (5000) because it is stricter.
    assert protective_tweeter_highpass_frequency_hz(at_floor, "tweeter") == (
        5000 * PROTECTIVE_TWEETER_HP_MULTIPLIER
    )
    assert protective_tweeter_highpass_frequency_hz(above, "tweeter") == (
        6000 * PROTECTIVE_TWEETER_HP_MULTIPLIER
    )


# --- (f) no declared floor -> current behaviour, unchanged ------------------


def test_undeclared_floor_keeps_the_unclamped_multiple(tmp_path: Path) -> None:
    topology = mono_output_topology()
    preview = _preview(topology, fc_hz=2000, tweeter_floor_hz=None)
    preset = _preset(topology, preview)

    assert preset.drivers["tweeter"].protection_highpass_floor_hz is None
    # The clamp must not invent a floor where the operator declared none: the
    # class-default code policy (5000 Hz for an undeclared HF style) is NOT
    # substituted here.
    assert protective_tweeter_highpass_frequency_hz(preset, "tweeter") == 4000.0

    staged = _stage(tmp_path, topology, preview)
    assert staged["config"]["tweeter_protective_highpass_hz"] == 4000.0


# --- (g) never-nanny boundary: nothing grows where protection is not owed ----


def test_a_non_tweeter_declared_floor_grows_no_clamp_and_no_refusal(
    tmp_path: Path,
) -> None:
    topology = mono_output_topology()
    woofer_channel = next(
        channel
        for group in topology.speaker_groups
        for channel in group.channels
        if channel.role == "woofer"
    )
    assert woofer_channel.protection_required is False

    preview = _preview(
        topology,
        fc_hz=2000,
        tweeter_floor_hz=None,
        woofer_floor_hz=5000,
    )
    preset = _preset(topology, preview)
    staged = _stage(tmp_path, topology, preview)

    assert preset.drivers["woofer"].protection_highpass_floor_hz == 5000.0
    assert protective_tweeter_highpass_frequency_hz(preset, "woofer") is None
    assert protective_tweeter_highpass_frequency_hz(preset, "tweeter") == 4000.0
    assert staged["config"]["tweeter_protective_highpass_hz"] == 4000.0


# --- (d) preview disclosure -------------------------------------------------


def test_preview_discloses_a_below_floor_candidate_without_blocking() -> None:
    topology = mono_output_topology()
    preview = _preview(topology, fc_hz=2000, tweeter_floor_hz=5000)
    crossover = preview["groups"][0]["crossovers"][0]

    disclosures = [
        issue
        for issue in crossover["issues"]
        if issue["code"] == "crossover_below_declared_protection_floor"
    ]
    assert len(disclosures) == 1
    assert disclosures[0]["severity"] == "warning"
    assert "5000 Hz" in disclosures[0]["message"]
    assert "2000 Hz" in disclosures[0]["message"]
    assert "refuse" in disclosures[0]["message"]
    assert crossover["declared_protection_floor_hz"] == 5000.0
    # Preview stays advisory: the hard refusal is the load gate's, so the
    # candidate still compiles and the household still sees its own design.
    assert crossover["proposed_frequency_hz"] == 2000.0
    assert preview["status"] == "ready_for_protected_staging"


def test_preview_is_silent_when_the_candidate_honours_the_floor() -> None:
    topology = mono_output_topology()
    preview = _preview(topology, fc_hz=5000, tweeter_floor_hz=5000)
    crossover = preview["groups"][0]["crossovers"][0]

    assert [
        issue
        for issue in crossover["issues"]
        if issue["code"] == "crossover_below_declared_protection_floor"
    ] == []
    assert crossover["declared_protection_floor_hz"] == 5000.0


# --- (e) the clamp ------------------------------------------------------------


def test_clamp_is_pure_preset_arithmetic() -> None:

    topology = mono_output_topology()
    preset = _preset(topology, _preview(topology, fc_hz=2000, tweeter_floor_hz=5000))

    assert protective_tweeter_highpass_frequency_hz(preset, "tweeter") == 5000.0


# --- the shared floor reader and comparison rule -----------------------------


def test_declared_floor_reader_takes_the_strictest_highpass_and_nothing_else() -> None:
    assert declared_protection_highpass_floor_hz({
        "required_protection_filters": [
            {"kind": "lowpass", "cutoff_hz": 9000.0},
            {"kind": "highpass", "cutoff_hz": 3000.0},
            {"kind": "highpass", "cutoff_hz": 5000.0},
        ]
    }) == 5000.0
    assert declared_protection_highpass_floor_hz({
        "required_protection_filters": [{"kind": "lowpass", "cutoff_hz": 9000.0}]
    }) is None
    assert declared_protection_highpass_floor_hz({}) is None
    assert declared_protection_highpass_floor_hz(None) is None
    assert declared_protection_highpass_floor_hz({
        "required_protection_filters": [{"kind": "highpass", "cutoff_hz": "nope"}]
    }) is None


def test_the_crossover_corner_reader_takes_the_highest_because_highpasses_compound(
) -> None:
    """``max``, not ``min``: cascaded high-passes compound.

    The preset-side half of the reader pair. The test above pins the
    DECLARATION's strictest high-pass; this pins the strictest crossover corner
    that high-passes a role, which is the other number the emit gate compares.
    A role high-passed at both 800 Hz and 2500 Hz is protected to 2500, so
    taking the lowest would refuse a fully-protected branch on account of a
    section that is not the one doing the protecting.

    Ported here by the PR that deleted the offline crossover search. This rule's
    only direct exercise used to be a candidate-vs-preset corpus that lived
    beside the search's own candidate-side twin (``candidate_space``'s
    ``strictest_highpass_hz``), and it went with them; the rule it was covering
    is on the shipped apply path and stays.
    """

    topology = mono_output_topology()
    base = _below_floor_preset(topology)
    region = base.crossover_regions[0]
    cascaded = dataclasses.replace(base, crossover_regions=(
        dataclasses.replace(region, id="lo", fc_hz=800.0, upper_driver="tweeter"),
        dataclasses.replace(region, id="hi", fc_hz=2500.0, upper_driver="tweeter"),
    ))

    assert strictest_crossover_highpass_hz(cascaded, "tweeter") == 2500.0
    # A region whose UPPER driver is someone else high-passes nobody here — the
    # two-way woofer #2760 is about, which the chain protects outside the split.
    assert strictest_crossover_highpass_hz(cascaded, "woofer") is None
    assert strictest_crossover_highpass_hz(
        dataclasses.replace(base, crossover_regions=()), "tweeter"
    ) is None


def test_floor_comparison_rule_is_greater_or_equal_and_absent_floor_passes() -> None:
    assert protection_highpass_floor_satisfied(highpass_hz=5000, floor_hz=5000) is True
    assert protection_highpass_floor_satisfied(highpass_hz=5001, floor_hz=5000) is True
    assert protection_highpass_floor_satisfied(highpass_hz=4999, floor_hz=5000) is False
    assert protection_highpass_floor_satisfied(highpass_hz=1, floor_hz=None) is True
    assert protection_highpass_floor_satisfied(highpass_hz=None, floor_hz=None) is True
    assert protection_highpass_floor_satisfied(highpass_hz=None, floor_hz=5000) is False


# --- real-box regression: jts.local first composite arm, 2026-08-14 ----------


def test_real_box_below_floor_arm_is_now_clamped_and_disclosed(tmp_path: Path) -> None:
    draft = json.loads(BELOW_FLOOR_DRAFT.read_text(encoding="utf-8"))
    topology = OutputTopology.from_mapping(draft["topology"])
    preview = build_crossover_preview(draft)
    preset = _preset(topology, preview)
    staged = _stage(tmp_path, topology, preview)

    # What the box actually declared and actually crossed at.
    assert preset.drivers["tweeter"].protection_highpass_floor_hz == 5000.0
    assert staged["config"]["tweeter_crossover_highpass_hz"] == 2000.0
    # The box emitted freq: 4000.0000 for as_tweeter_protective_hp.
    assert staged["config"]["tweeter_protective_highpass_hz"] == 5000.0
    assert "freq: 4000.0000" not in (tmp_path / "active_staged.yml").read_text(
        encoding="utf-8"
    )
    # Every side of the stereo pair discloses at confirm time.
    assert len(preview["groups"]) == 2
    for group in preview["groups"]:
        assert any(
            issue["code"] == "crossover_below_declared_protection_floor"
            for issue in group["crossovers"][0]["issues"]
        )


def test_real_box_honest_redraft_at_the_floor_still_arms(tmp_path: Path) -> None:
    draft = json.loads(AT_FLOOR_DRAFT.read_text(encoding="utf-8"))
    topology = OutputTopology.from_mapping(draft["topology"])
    preview = build_crossover_preview(draft)
    staged = _stage(tmp_path, topology, preview)

    assert staged["config"]["tweeter_crossover_highpass_hz"] == 5000.0
    # Matches the protective high-pass the box actually armed with.
    assert staged["config"]["tweeter_protective_highpass_hz"] == 10000.0
    for group in preview["groups"]:
        assert not any(
            issue["code"] == "crossover_below_declared_protection_floor"
            for issue in group["crossovers"][0]["issues"]
        )



ACTIVE_PCM = "hw:CARD=DAC8x,DEV=0"


def _below_floor_preset(topology: OutputTopology):
    """A 2000 Hz crossover under a 5000 Hz declared tweeter floor (the #2491 shape)."""

    return _preset(topology, _preview(topology, fc_hz=2000, tweeter_floor_hz=5000))


def test_baseline_emit_refuses_a_below_floor_crossover_by_name(caplog) -> None:
    topology = mono_output_topology()
    preset = _below_floor_preset(topology)
    caplog.set_level(logging.ERROR, logger="jasper.active_speaker.camilla_yaml")

    with pytest.raises(ActiveSpeakerConfigError) as excinfo:
        emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)

    # The operator sentence names BOTH numbers and the remedy -- the same three
    # things the startup-load gate's refusal names, because a household that
    # hits one should not get a worse message than one that hits the other.
    message = str(excinfo.value)
    assert "2000 Hz" in message
    assert "5000 Hz" in message
    assert "required_protection_filters" in message

    # ...and the refusal is never silent. The slug is the machine-readable half:
    # the sentence above may be reworded, this may not.
    fields = event_fields(caplog, "active_speaker.emit_gate")
    assert fields["result"] == EMIT_GATE_TWEETER_CROSSOVER_BELOW_DECLARED_FLOOR
    assert fields["tweeter_crossover_highpass_hz"] == "2000.0"
    assert fields["tweeter_protection_floor_hz"] == "5000.0"


def test_baseline_emit_accepts_a_crossover_exactly_at_the_declared_floor() -> None:
    """The boundary, matched to the startup gate's rather than chosen afresh.

    ``>=``: a driver rated to cross at 5000 Hz may cross at 5000 Hz (owner
    ruling 2026-08-17). Both layers reach that answer through the SAME shared
    predicate, which is what makes the pin below meaningful -- were the emit
    gate to grow its own comparison, an apply could refuse a graph the startup
    load accepts, or worse, accept one it refuses.
    """

    topology = mono_output_topology()
    preset = _preset(topology, _preview(topology, fc_hz=5000, tweeter_floor_hz=5000))

    text = emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)

    # Positive control: the emit really happened and really carries the corner
    # under test, so this test cannot pass by emitting nothing at all.
    assert "freq: 5000.0000" in text
    assert "as_tweeter_woofer_tweeter_5000hz_hp" in text
    # The rule both layers share, asserted directly at the boundary value.
    assert protection_highpass_floor_satisfied(highpass_hz=5000, floor_hz=5000) is True


def test_baseline_emit_accepts_a_crossover_above_the_declared_floor() -> None:
    topology = mono_output_topology()
    preset = _preset(topology, _preview(topology, fc_hz=6000, tweeter_floor_hz=5000))

    text = emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)

    assert "freq: 6000.0000" in text


def test_baseline_emit_invents_no_floor_where_the_operator_declared_none() -> None:
    """The never-nanny direction, and the one place this gate could over-block.

    An undeclared floor is ``None``, and the shared predicate honours it. That
    is NOT a hole: it is the same present-and-``None`` case the startup-load
    gate calls "the honest undeclared case", and substituting the class-default
    code policy here would invent a bound the operator never declared (the
    2026-08-14 never-nanny ruling). A 2000 Hz crossover with no declared floor
    is exactly what it was before this gate existed.
    """

    topology = mono_output_topology()
    preset = _preset(topology, _preview(topology, fc_hz=2000, tweeter_floor_hz=None))

    assert preset.drivers["tweeter"].protection_highpass_floor_hz is None

    text = emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)

    assert "freq: 2000.0000" in text


def test_baseline_emitter_uses_the_declared_floor_gate() -> None:
    topology = mono_output_topology()
    preset = _below_floor_preset(topology)

    with pytest.raises(ActiveSpeakerConfigError):
        emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)


def test_the_gate_refuses_a_declared_floor_with_no_readable_crossover_corner(
    caplog,
) -> None:
    """Fail-closed: an unreadable corner must not pass as "nothing to compare".

    Unreachable through the emitters today -- ``ActiveSpeakerPreset.validate()``
    requires a region for every adjacent driver pair, so a validated 2-way
    preset always has a tweeter-upper corner, and the emitters validate before
    they call this gate. Pinned anyway because it is the direction that fails
    DANGEROUSLY: a future preset shape that could not name its tweeter corner
    must refuse, not sail through on a ``None``. The rule lives in the shared
    predicate (absent high-pass against a real floor is not satisfied), so this
    also pins that the gate reads its answer from there rather than
    short-circuiting on a missing value.
    """

    topology = mono_output_topology()
    preset = dataclasses.replace(_below_floor_preset(topology), crossover_regions=())
    caplog.set_level(logging.ERROR, logger="jasper.active_speaker.camilla_yaml")

    with pytest.raises(ActiveSpeakerConfigError) as excinfo:
        _assert_tweeter_crossover_honours_declared_floor(preset)

    assert "no crossover corner" in str(excinfo.value)
    fields = event_fields(caplog, "active_speaker.emit_gate")
    assert fields["result"] == EMIT_GATE_TWEETER_CROSSOVER_BELOW_DECLARED_FLOOR


def test_the_commissioning_flow_still_stages_a_below_floor_graph_on_purpose(
    tmp_path: Path,
) -> None:
    """The scope boundary, pinned so a later widening has to argue with a test.

    The gate deliberately does NOT run on the startup / commissioning
    emitters. Staging a below-floor graph is how the layer above it produces its
    actionable refusal: staging emits, publishes both facts onto the metadata,
    and the load gate refuses BY NAME with a remedy. Gating the emitter would
    replace that with a bare exception thrown from under the commissioning flow
    -- and would leave the load gate untestable against the one artifact it
    exists to catch, which is what sections (c)-(e) above depend on.

    Exercised through ``_stage``, which really runs an ungated emitter
    (``emit_active_speaker_commissioning_config`` — staging's emitter, NOT the
    startup one, despite the artifact's name). The companion test below covers
    both by calling them directly, because asserting a preset field
    here would pass just as happily on a build that HAD widened the gate,
    making this documentation rather than a pin.
    """

    topology = mono_output_topology()
    preview = _preview(topology, fc_hz=2000, tweeter_floor_hz=5000)
    preset = _preset(topology, preview)
    assert preset.drivers["tweeter"].protection_highpass_floor_hz == 5000.0

    staged = _stage(tmp_path, topology, preview)

    assert (tmp_path / "active_staged.yml").exists()
    # ...and it published both facts, which is what makes the load gate's
    # refusal possible at all.
    assert staged["config"]["tweeter_crossover_highpass_hz"] == 2000.0
    assert staged["config"]["tweeter_protection_floor_hz"] == 5000.0


@pytest.mark.parametrize("emitter", ["startup", "commissioning"])
def test_the_ungated_emitters_still_emit_a_below_floor_graph(emitter: str) -> None:
    """The other half of the scope boundary — one case per ungated emitter.

    The test above reaches only the emitter STAGING happens to call. Widening
    the gate to the other one would leave it green, so each is called here
    directly with the same below-floor preset. Both must emit: the startup-load
    gate owns the refusal for these graphs, and it can only judge an artifact
    that was allowed to exist.
    """

    topology = mono_output_topology()
    preset = _below_floor_preset(topology)

    if emitter == "startup":
        text = emit_active_speaker_startup_config(
            preset, playback_device=ACTIVE_PCM,
        )
    else:
        text = emit_active_speaker_commissioning_config(
            preset, playback_device=ACTIVE_PCM,
        )

    # Emitted, not refused -- and carrying the below-floor corner, so this
    # cannot pass by emitting some other graph.
    assert "freq: 2000.0000" in text
