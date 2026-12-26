# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""ADR-0178: the named parks of the one-audio-transport rule."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from jasper.active_speaker.output_contract import RING_STEREO_PROGRAM_CHANNELS, ring_channels_for_topology
from jasper.cli.doctor import audio_runtime_ring as doctor
from jasper.control import transport_eligibility
from jasper.control.audio_signal_path import SIGNAL_PATH_CODES, transport_park_signal
from jasper.control.audio_state_issues import state_issues
from jasper.control.transport_eligibility import PARK_MONO_FULL_RANGE, PARK_ROLEFUL_ACTIVE_ENDPOINT_UNCONVERGED
from jasper.fanin.coupling import DAC_CONTENT_LANE_ENV, OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR
from jasper.grouping.snapfifo import SNAPFIFO
from jasper.output import topology_store
from jasper.output.classify import OutputHardwareState, write_state
from jasper.platform import env_load
from jasper.route import ring_readiness
from jasper.route.ring_wire import resolve_ring_wire
from tests.active_speaker_fixtures import (
    _active_topology,
    _full_range_mono,
    _full_range_stereo,
    _subwoofer_topology,
    _topology,
)
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_topology

# A renamed key must fail here: outputd reads this one.
LANE_ENV = "JASPER_OUTPUTD_DAC_CONTENT_LANE"
ARMED = {OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR: "1"}
CANNED = SIGNAL_PATH_CODES["transport_unservable"]
# Both steps: the first moves the graph, and only the reconciler writes the
# marker that the park reads.
REEMIT = ("sudo /opt/jasper/.venv/bin/jasper-active-speaker baseline-reemit "
          "--endpoint ring && sudo systemctl start jasper-audio-hardware-reconcile")

DAC8 = saved_hardware(card_id="DAC8")
ACTIVE = _active_topology("stereo", "active_2_way")
STEREO = _full_range_stereo()
# Roleful, but with no crossover, so there is no baseline to emit again.
WITH_SUB = saved_topology(saved_group("left"), saved_group("right", first=1), saved_group("subwoofer", first=2),
                          hardware=DAC8)
MONO_NO_OUTPUT = saved_topology(saved_group("mono", physical_output_index=None), hardware=DAC8)
HALF_SAVED = saved_topology(saved_group("left"), hardware=DAC8)
APPLE_ACTIVE = saved_topology(saved_group("mono", "active_2_way"), hardware=saved_hardware("apple_usb_c_dongle", card_id="A"))

UNPROVEN = "unproven_endpoint"
ARMED_NO_MODE = "endpoint_armed_without_active_modes"

BOXES = {
    "stereo": (STEREO, {}, "ok", None),
    "stereo-armed": (STEREO, ARMED, "ok", None),
    "mono": (_full_range_mono(), {}, "ok", None),
    # A bonded member with outputd's own lane plays, and one without it too.
    **{f"lane-{value!r}": (STEREO, {LANE_ENV: value}, "ok", None) for value in ("1", "on", "", "0")},
    # Setup itself holds a box with no layout silent (#2135).
    "no-layout": (_topology([]), {}, "ok", None),
    "active-armed": (ACTIVE, ARMED, "ok", None),
    "active-mono-armed": (_active_topology("mono", "active_2_way"), ARMED, "ok", None),
    # ADR-0184 and its mirror ADR-0189: operator signals, never parks.
    "sub-unarmed": (WITH_SUB, {}, "ok", UNPROVEN),
    "sub-armed": (WITH_SUB, ARMED, "ok", ARMED_NO_MODE),
    # No ring and no class with a name: nobody may call it servable.
    "half-saved": (HALF_SAVED, {}, "unclassified", None),
    "sub-only": (_subwoofer_topology(), {}, "unclassified", None),
    "mono-no-output": (MONO_NO_OUTPUT, {}, "parked", None),
    "active-unarmed": (ACTIVE, {}, "parked", None),
}
PARKS = {
    "mono-no-output": (PARK_MONO_FULL_RANGE, "#3117", None),
    "active-unarmed": (PARK_ROLEFUL_ACTIVE_ENDPOINT_UNCONVERGED, None, REEMIT),
}
DOCTOR = {"ok": "ok", "parked": "fail", "unclassified": "warn", "unavailable": "skipped"}
SIGNAL_REASONS = {
    None: "", UNPROVEN: doctor.REASON_TRANSPORT_ENDPOINT_UNPROVEN,
    ARMED_NO_MODE: doctor.REASON_TRANSPORT_ENDPOINT_ARMED_WITHOUT_ACTIVE_MODE,
}


def _check(monkeypatch, state):
    monkeypatch.setattr(transport_eligibility, "snapshot", lambda *_args, **_kwargs: state)
    return doctor.check_ring_transport_park()


def _household_rows(state) -> dict[str, str]:
    rows = state_issues({"warmup_active": True}, None, {}, {}, None, transport_park=state)
    return {row["key"]: row["detail"] for row in rows if row["key"].startswith("path.transport_park")}


@pytest.mark.parametrize(("topology", "env", "status", "signal"), BOXES.values(), ids=BOXES)
def test_a_box_is_parked_only_when_no_ring_can_serve_it(request, monkeypatch, topology, env, status, signal):
    state = transport_eligibility.snapshot(topology, env)
    assert (state["status"], state["parked"]) == (status, status == "parked")
    park = PARKS.get(request.node.callspec.id)
    assert [(found["park_class"], found["issue"], found["remedy"]) for found in state["parks"]] == ([park] if park else [])
    assert [name for name in (UNPROVEN, ARMED_NO_MODE) if state[name]] == ([signal] if signal else [])
    assert state["converge_refused"] is None

    result = _check(monkeypatch, state)
    assert result.status == DOCTOR[status]
    if status == "ok":
        assert result.reason == SIGNAL_REASONS[signal]

    # The household hears of a park, and of nothing else.
    rows, headline = _household_rows(state), transport_park_signal(state)
    if not park:
        assert (rows, headline) == ({}, None)
        return
    park_class, issue, remedy = park
    detail = rows[f"path.transport_park.{park_class}"]
    assert (headline["status"], headline["headline"], headline["detail"]) == ("issue", CANNED.headline, detail)
    assert detail != CANNED.detail
    # An issue to wait on, or a command, which is a `sudo` line and stays off the card.
    assert issue is None or issue in detail
    assert remedy is None or remedy not in detail


def test_the_ring_that_serves_a_mono_box_is_the_stereo_one():
    assert ring_channels_for_topology(_full_range_mono()) == RING_STEREO_PROGRAM_CHANNELS
    assert DAC_CONTENT_LANE_ENV == LANE_ENV


def test_each_park_class_has_words_of_its_own():
    details = {tuple(_household_rows(transport_eligibility.snapshot(*BOXES[name][:2])).values()) for name in PARKS}
    assert len(details) == len(PARKS)
    # A class that the message table does not know yet keeps the shared words.
    state = {"status": "parked", "parked": True, "parks": [
        {"park_class": "no_message", "issue": "#9999", "remedy": None, "detail": "operator evidence"}]}
    assert _household_rows(state) == {"path.transport_park.no_message": CANNED.detail}
    signal = transport_park_signal(state)
    assert (signal["headline"], signal["detail"]) == (CANNED.headline, CANNED.detail)


@pytest.mark.parametrize(("text", "status"), [("{not json at all", "unavailable"), (None, "ok")])
def test_a_layout_that_cannot_be_read_is_not_a_healthy_box(tmp_path, monkeypatch, text, status):
    """A missing file is a fresh box; a corrupt one says nothing about the box."""
    saved = tmp_path / "output_topology.json"
    if text is not None:
        saved.write_text(text)
    monkeypatch.setattr(topology_store, "topology_path", lambda _path=None: saved)
    state = transport_eligibility.snapshot(env={})
    assert (state["status"], state["parked"], state["parks"]) == (status, False, [])
    assert (state[UNPROVEN], state[ARMED_NO_MODE], state["converge_refused"]) == (False, False, None)
    assert _check(monkeypatch, state).status == DOCTOR[status]


@pytest.mark.parametrize("unreadable", ["base", "outputd", "grouping"])
def test_an_env_layer_that_cannot_be_read_is_not_a_missing_one(tmp_path, monkeypatch, unreadable):
    paths = {name: tmp_path / f"{name}.env" for name in ("base", "outputd", "grouping")}
    monkeypatch.setenv("JASPER_ENV_FILE", str(paths["base"]))
    monkeypatch.setattr(env_load, "OUTPUTD_ENV_PATH", str(paths["outputd"]))
    monkeypatch.setattr(env_load, "OUTPUTD_GROUPING_ENV_FILE", str(paths["grouping"]))
    assert transport_eligibility.snapshot(STEREO)["status"] == "ok"
    paths[unreadable].mkdir()
    state = transport_eligibility.snapshot(STEREO)
    assert (state["status"], state["parked"], state["parks"]) == ("unavailable", False, [])
    paths[unreadable].rmdir()
    paths[unreadable].write_text("")
    assert transport_eligibility.snapshot(STEREO)["status"] == "ok"


# --- the ring can serve the box, and its graph never moved ---------------------


@pytest.fixture
def loaded_graph(monkeypatch):
    """Stands in for the loaded CamillaDSP graph; returns the reads of it."""
    def install(*, note="", converged=False):
        reads: list[object] = []
        monkeypatch.setattr(ring_readiness, "read_loaded_camilla_graph",
                            lambda *args, **_kwargs: reads.append(args) or SimpleNamespace(note=note))
        monkeypatch.setattr(ring_readiness, "graph_at_active_ring_endpoint", lambda _graph: (converged, "plays hw:0,0"))
        return reads
    return install


def test_an_armed_endpoint_whose_graph_never_moved_names_itself(monkeypatch, loaded_graph):
    """The converge pass refuses such a box each time and keeps nothing. The
    graph it has still plays, so this is no park."""
    loaded_graph()
    state = transport_eligibility.snapshot(ACTIVE, ARMED)
    assert (state["status"], state["parked"], state["parks"], state[UNPROVEN]) == ("ok", False, [], False)
    assert "plays hw:0,0" in state["converge_refused"]
    assert (_household_rows(state), transport_park_signal(state)) == ({}, None)
    result = _check(monkeypatch, state)
    assert (result.status, result.reason, result.speaker_silent) == ("ok", doctor.REASON_TRANSPORT_CONVERGE_REFUSED, False)


@pytest.mark.parametrize("graph", [{"converged": True}, {"note": "no statefile"}])
def test_a_converged_or_unreadable_graph_claims_no_refusal(loaded_graph, graph):
    loaded_graph(**graph)
    assert transport_eligibility.snapshot(ACTIVE, ARMED)["converge_refused"] is None


@pytest.mark.parametrize(("topology", "env"), [(WITH_SUB, ARMED), (ACTIVE, {}), (STEREO, ARMED)],
                         ids=["no-crossover", "unarmed", "no-active-ring"])
def test_only_an_armed_active_box_pays_for_the_graph_read(loaded_graph, topology, env):
    reads = loaded_graph()
    assert transport_eligibility.snapshot(topology, env)["converge_refused"] is None
    assert reads == []


@pytest.mark.parametrize("route", ["ungrouped", "follower", "leader"])
@pytest.mark.parametrize("fault", [
    None, "missing", "pipe",
    *(f"{lane}_{field}" for lane in ("capture", "playback") for field in ("device", "format", "channels"))])
def test_active_endpoint_checks_the_complete_route(tmp_path, monkeypatch, route, fault):
    monkeypatch.setattr(ring_readiness, "load_topology_for_wire", lambda: ACTIVE)
    wire = resolve_ring_wire(ACTIVE)
    ring_a = {"type": "Alsa", "device": "jts_ring_capture", "format": wire.sample_format, "channels": wire.ring_a_channels}
    from_the_bond = {"type": "Alsa", "device": "jts_ring_grouping", "format": "S16_LE", "channels": 2}
    endpoint = {
        "capture": dict(ring_a) if route == "ungrouped" else from_the_bond,
        "playback": {"type": "Alsa", "device": "jts_ring_active_playback",
                     "format": wire.sample_format, "channels": wire.ring_active_channels}}
    if fault not in (None, "missing", "pipe"):
        lane, field = fault.split("_")
        endpoint[lane][field] = 99 if field == "channels" else "wrong"

    def graph(name, devices, variable):
        config, state = tmp_path / f"{name}.yml", tmp_path / f"{name}-state.yml"
        config.write_text(yaml.safe_dump({"devices": devices}))
        state.write_text(yaml.safe_dump({"config_path": str(config)}))
        monkeypatch.setenv(variable, str(state))
        return config

    crossover = graph("crossover", endpoint, "JASPER_CAMILLA2_STATEFILE")
    if route == "leader":
        graph("primary", {"capture": ring_a, "playback": {
            "type": "File", "filename": "/dev/null" if fault == "pipe" else SNAPFIFO, "format": "S16_LE", "channels": 2}},
            "JASPER_CAMILLA_STATEFILE")
    else:
        monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(tmp_path / "crossover-state.yml"))
    if fault == "missing":
        crossover.unlink()

    state = transport_eligibility.snapshot(ACTIVE, ARMED)
    # With no primary graph nothing is known; a leader with no second stage is broken.
    refused = fault is not None and not (route != "leader" and fault in ("missing", "pipe"))
    assert bool(state["converge_refused"]) is refused
    assert state["parked"] is False


# --- the remedy has to work on the DAC that is there ---------------------------


@pytest.mark.parametrize(("observed", "status", "topology", "expected"), [
    # Recognized is enough: a DAC that is not ready yet keeps the remedy.
    ("hifiberry_dac8x", "ready", ACTIVE, {"ACTIVE_ENDPOINT_REMEDY"}),
    ("hifiberry_dac8x", "blocked", ACTIVE, {"ACTIVE_ENDPOINT_REMEDY"}),
    ("hifiberry_dac8x_studio", "ready", ACTIVE, {"ACTIVE_ENDPOINT_REMEDY"}),
    # ADR-0508: the layout belongs to another DAC.
    ("apple_usb_c_dongle", "ready", ACTIVE, {"SAVED_DAC_NOT_ATTACHED_REMEDY"}),
    # #2575: no step can work with no DAC at all.
    ("unknown", "unknown", ACTIVE, {"NO_RECOGNIZED_DAC_REMEDY", "I2S_DAC_OVERLAY_CHECK_NAME"}),
    ("unknown", "unknown", APPLE_ACTIVE, {"NO_RECOGNIZED_DAC_REMEDY"}),
], ids=["ready", "not-ready", "same-family", "another-dac", "none-saved-i2s", "none-saved-usb"])
def test_the_active_endpoint_remedy_can_clear_the_park_on_the_attached_dac(
        monkeypatch, tmp_path, observed, status, topology, expected):
    monkeypatch.setenv("JASPER_OUTPUT_HARDWARE_STATE_PATH", str(tmp_path / "output_hardware.json"))
    write_state(OutputHardwareState(profile_id=observed, profile_label=observed, status=status, physical_output_count=8))
    [park] = transport_eligibility.snapshot(topology, {})["parks"]
    assert park["park_class"] == PARK_ROLEFUL_ACTIVE_ENDPOINT_UNCONVERGED
    assert {name for name in ("ACTIVE_ENDPOINT_REMEDY", "SAVED_DAC_NOT_ATTACHED_REMEDY", "NO_RECOGNIZED_DAC_REMEDY",
                              "I2S_DAC_OVERLAY_CHECK_NAME")
            if getattr(transport_eligibility, name) in park["remedy"]} == expected
