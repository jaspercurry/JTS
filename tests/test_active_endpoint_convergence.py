# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The ACTIVE-endpoint convergence step (#2285 P7)."""

from __future__ import annotations

from pathlib import Path

import pytest

from jasper.control import fanin_converge as converge

#: The REAL re-emit, captured before any fixture replaces the attribute.
#: ``_Box`` stubs ``converge._reemit_graph_at_ring``, so a test that wants the
#: genuine article back cannot read it off the module — by then it is the stub.
_REAL_REEMIT = converge._reemit_graph_at_ring


class _Box:
    """A roleful box, admitted by every gate, graph not yet at the ring."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        self.reemits: list[str] = []
        self.kicks: list[str] = []
        self.reemit_ok = True
        self.converged = False
        self.applied: dict | None = None
        self.displacement = ""
        self.roleful = True
        self.gates: tuple = ()

        cr = "jasper.route.ring_readiness"
        monkeypatch.setattr(converge, "_ring_gates", lambda: self.gates)
        monkeypatch.setattr(
            converge, "load_output_topology_strict", lambda *a, **k: object()
        )
        monkeypatch.setattr(
            converge,
            "active_ring_channels_for_topology",
            lambda _t: 4 if self.roleful else None,
        )
        monkeypatch.setattr(
            "jasper.active_speaker.baseline_profile."
            "load_applied_baseline_profile_state",
            lambda *a, **k: self.applied,
        )
        monkeypatch.setattr(
            "jasper.active_speaker.baseline_profile.applied_profile_displacement",
            lambda *a, **k: self.displacement,
        )
        monkeypatch.setattr(f"{cr}.read_loaded_camilla_graph", lambda *a, **k: _graph())
        monkeypatch.setattr(
            f"{cr}.graph_at_active_ring_endpoint",
            lambda _g: (self.converged, "endpoint detail"),
        )
        monkeypatch.setattr(
            converge,
            "start_audio_hardware_reconcile",
            lambda **k: (self.kicks.append("kick"), (True, ""))[1],
        )
        monkeypatch.setattr(
            converge,
            "_reemit_graph_at_ring",
            lambda: (
                self.reemits.append("reemit"),
                (self.reemit_ok, "" if self.reemit_ok else "refused"),
            )[1],
        )

    def run(self) -> str:
        return converge.converge_active_endpoint(reason="test")

    def touched_anything(self) -> bool:
        return bool(self.reemits or self.kicks)


def _graph():
    class _G:
        note = ""
        path = "/var/lib/camilladsp/configs/before.yml"
        devices: dict = {}

    return _G()


@pytest.fixture()
def box(tmp_path, monkeypatch):
    return _Box(tmp_path, monkeypatch)


def test_a_plugged_in_roleful_box_converges_itself(box):
    """THE HEADLINE: no operator command anywhere in this path."""
    assert box.run() == "graph_reemitted"
    assert box.reemits == ["reemit"] and box.kicks == ["kick"]


def test_a_flat_box_is_a_no_op(box):
    box.roleful = False

    assert box.run() == "noop_not_roleful"
    assert not box.touched_anything()


def test_an_unreadable_topology_refuses_rather_than_moving(box, monkeypatch):
    monkeypatch.setattr(
        converge,
        "load_output_topology_strict",
        lambda *a, **k: (_ for _ in ()).throw(OSError("boom")),
    )

    assert box.run() == "preflight_refused"
    assert not box.touched_anything()


def test_it_is_a_no_op_once_the_graph_is_at_the_ring(box):
    """IDEMPOTENCE. This runs at every boot, deploy and DAC hotplug, so a
    converged box doing any work here is a cost paid forever."""
    box.converged = True

    assert box.run() == "already_converged"
    assert not box.touched_anything()


def test_a_commissioned_box_can_report_converged(box, monkeypatch):
    """THE ENDPOINT PREDICATE, NOT THE ANCHOR ONE."""
    from jasper.route import coupling as cr

    box.applied = {"config": {"path": "/x.yml"}}
    box.converged = True
    asked: list[str] = []
    monkeypatch.setattr(
        cr,
        "ring_endpoint_anchor_converged",
        lambda **k: asked.append("asked") or (False, "not the anchor"),
    )

    assert box.run() == "already_converged"
    assert asked == []


def test_a_refused_gate_stops_the_move(box):
    """PROVE, THEN MOVE — a refusal leaves zero evidence behind."""
    box.gates = (("ring_assets", lambda: (False, "the ioplug is not installed")),)

    assert box.run() == "preflight_refused"
    assert not box.touched_anything()


def test_graph_move_gate_order():
    from jasper.route import ring_readiness as rr

    gates = dict(converge._ring_gates())

    assert list(gates) == [
        "ring_roleful_unattended",
        "ring_assets",
        "ring_wire_caps",
        "ring_edge_width",
    ]
    assert gates["ring_edge_width"] is rr.ring_edge_width_ready


def test_the_width_gate_does_not_refuse_the_graph_it_has_not_moved_yet():
    """THE OTHER GATE THAT READS THE LOADED GRAPH, and why it needs no skip."""
    from jasper.route.ring_readiness import (
        LoadedCamillaGraph,
        ring_edge_width_ready,
    )

    unmoved = LoadedCamillaGraph(
        path="/x.yml",
        devices={
            "capture_device": "jasper_capture",
            "playback_device": "outputd_content",
        },
    )

    ok, detail = ring_edge_width_ready(outputd_text="", graph=unmoved)

    assert ok is True, detail
    assert "names no ring PCM" in detail


def test_a_raising_gate_is_a_refusal(box):
    box.gates = (("ring_assets", lambda: (_ for _ in ()).throw(ValueError("bad"))),)

    assert box.run() == "preflight_refused"
    assert not box.touched_anything()


def test_an_authoritative_applied_record_converges_freely(box):
    """#2558's closing contract, polarity one: "" converges."""
    box.applied = {"config": {"path": "/x.yml"}}
    box.displacement = ""

    assert box.run() == "graph_reemitted"


@pytest.mark.parametrize(
    "verdict",
    [
        "applied_profile_displaced",
        "applied_profile_path_unknown",
        "running_config_path_unknown",
    ],
)
def test_any_non_empty_displacement_verdict_refuses(box, verdict):
    """Polarity two, over ALL THREE codes including the two "we could not
    check" ones: a provenance that cannot be established is not one to re-emit
    over, because the hazard is publishing a graph the speaker is not playing."""
    box.applied = {"config": {"path": "/x.yml"}}
    box.displacement = verdict

    assert box.run() == "applied_record_diverged"
    assert not box.touched_anything()


def test_an_anchor_riding_box_is_never_asked_the_divergence_question(box, monkeypatch):
    """THE GUARD IS THE RECORD'S EXISTENCE, NOT ITS VERDICT."""
    asked: list[str] = []
    monkeypatch.setattr(
        "jasper.active_speaker.baseline_profile.applied_profile_displacement",
        lambda *a, **k: asked.append("asked") or "applied_profile_path_unknown",
    )
    box.applied = None

    assert box.run() == "graph_reemitted"
    assert asked == []


def test_a_refused_reemit_does_not_kick(box):
    box.reemit_ok = False

    assert box.run() == "reemit_refused"
    assert box.kicks == []


def test_convergence_reemits_through_the_operator_verb(monkeypatch):
    seen: list[list[str]] = []
    monkeypatch.setattr(
        "jasper.cli.active_speaker.main", lambda argv: seen.append(list(argv)) or 0
    )

    assert _REAL_REEMIT() == (True, "")
    (argv,) = seen
    assert argv[:3] == ["baseline-reemit", "--endpoint", "ring"]


def test_the_explicit_operator_arm_is_untouched(monkeypatch):
    """SCOPE PIN. Convergence rides the UNATTENDED pass only: an operator
    already typing the CLI sees no change in behaviour and no change in ladder.
    """
    import types

    from jasper.control import fanin_converge as cv
    from jasper.cli import fanin_coupling_reconcile

    monkeypatch.setattr("jasper.platform.env_load.load_env_files", lambda *a, **k: None)
    converged: list[str] = []
    monkeypatch.setattr(
        cv,
        "converge_active_endpoint",
        lambda **k: converged.append(k.get("reason", "")) or "converged",
    )
    monkeypatch.setattr(
        fanin_coupling_reconcile,
        "reconcile_auto",
        lambda **k: types.SimpleNamespace(
            gadget_present=False,
            usb_intent_enabled=False,
            combo_armed=False,
            usb_combo_changed=False,
            restarted_fanin_for_combo=False,
            ok=True,
            reason="",
            detail="",
        ),
    )
    monkeypatch.setattr(
        fanin_coupling_reconcile,
        "reconcile_coupling",
        lambda **k: types.SimpleNamespace(
            ok=True,
            changed=False,
            restarted_outputd=False,
            restarted_fanin=False,
            reconciled_camilla=False,
            detail="",
        ),
    )
    args = types.SimpleNamespace(auto=False, coupling=None, reason="test")

    fanin_coupling_reconcile._run_entry_verb(args)

    assert converged == []


def test_a_convergence_that_raises_costs_the_box_its_convergence_not_its_reconcile(
    monkeypatch, caplog
):
    """THE STEP RUNS AHEAD OF EVERYTHING THE PASS HAS ALWAYS DONE."""
    import logging
    import types

    from jasper.cli import fanin_coupling_reconcile

    monkeypatch.setattr("jasper.platform.env_load.load_env_files", lambda *a, **k: None)
    converged: list[str] = []

    def _raise_after_recording(**kwargs):
        converged.append(kwargs["reason"])
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")

    monkeypatch.setattr(
        "jasper.control.fanin_converge.converge_active_endpoint", _raise_after_recording
    )
    reached: list[str] = []
    monkeypatch.setattr(
        fanin_coupling_reconcile,
        "reconcile_auto",
        lambda **k: reached.append("pass ran")
        or types.SimpleNamespace(
            gadget_present=False,
            usb_intent_enabled=False,
            combo_armed=False,
            usb_combo_changed=False,
            restarted_fanin_for_combo=False,
            ok=True,
            reason="",
            detail="",
        ),
    )
    args = types.SimpleNamespace(
        auto=True, no_apply=False, coupling=None, reason="test"
    )

    with caplog.at_level(logging.ERROR, logger="jasper.route.coupling"):
        rc = fanin_coupling_reconcile._run_entry_verb(args)

    assert rc == 0
    assert converged == ["test"], "the pass's own reason must reach the step"
    assert reached == ["pass ran"], "the reconcile must still run"
    assert any("converge_raised" in r.getMessage() for r in caplog.records)


def test_a_non_derived_raise_inside_the_cli_costs_only_the_convergence(
    box, monkeypatch
):
    """THE AVAILABILITY WRAP, and why it is broad where its neighbours are narrow."""
    import types

    from jasper.control import fanin_converge as cv
    from jasper.cli import fanin_coupling_reconcile

    def _boom(*a, **k):
        raise TypeError("a type-confused applied record")

    monkeypatch.setattr("jasper.cli.active_speaker._cmd_baseline_reemit", _boom)

    # 1. The step itself: refuses, typed, and moves nothing.
    ok, detail = _REAL_REEMIT()
    assert ok is False
    assert "baseline-reemit raised: TypeError" in detail
    assert "type-confused" in detail

    # 2. The step in context: the REAL re-emit runs under the real convergence,
    #    which refuses rather than raising.
    monkeypatch.setattr(cv, "_reemit_graph_at_ring", _REAL_REEMIT)
    assert box.run() == "reemit_refused"
    assert box.kicks == [], "a refused re-emit must not kick the reconciler"

    # 3. The whole pass: its non-convergence duties still run.
    monkeypatch.setattr("jasper.platform.env_load.load_env_files", lambda *a, **k: None)
    reached: list[str] = []
    monkeypatch.setattr(
        fanin_coupling_reconcile,
        "reconcile_auto",
        lambda **k: reached.append("pass ran")
        or types.SimpleNamespace(
            gadget_present=False,
            usb_intent_enabled=False, combo_armed=False, usb_combo_changed=False,
            restarted_fanin_for_combo=False, ok=True, reason="", detail="",
        ),
    )
    args = types.SimpleNamespace(
        auto=True, no_apply=False, coupling=None, reason="test"
    )

    assert fanin_coupling_reconcile._run_entry_verb(args) == 0
    assert reached == ["pass ran"], "the reconcile must still run"
