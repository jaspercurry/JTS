# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0


from __future__ import annotations

import ast
import pathlib
from collections.abc import Callable
from importlib import import_module

import pytest

import jasper
from jasper.active_speaker.tune import candidate as tune_candidate
from jasper.active_speaker.run import wizard_client
from jasper.active_speaker.takes.evidence_store import CommissioningEvidenceStoreErrorCode
from jasper.active_speaker.tune import section_rules
from jasper.active_speaker.crossover import corner_admissibility
from jasper.active_speaker.drivers import branch_fit
from jasper.active_speaker import refusals
from jasper.identity.reader import CROSSOVER_PAGE_PATH
from jasper.active_speaker.diagnosis import take_reading
from jasper.active_speaker.rounds.evidence import document as evidence_packet_document
from jasper.active_speaker.room.views import incumbent_room
from jasper.active_speaker.plan.programs import DRIVER_NOT_OFFERED, LAYOUT_NOT_OFFERED, POSES_NAME_A_LAYOUT
from jasper.audio_measurement import evidence_reasons
from jasper.bass_extension.dynamic import DYNAMIC_BASS_REFUSAL_REASONS
from jasper.cli import _refusal, mic_calibration
from jasper.cli import tune_run
from jasper.cli.round_views._common import refused_by_name
from jasper.active_speaker.run.capture_source import refusal_envelope


@pytest.mark.parametrize("code", [
    refusals.REASON_WALK_MOVER_MISMATCH, refusals.REASON_WALK_OVER_MOVER_ENVELOPE,
    refusals.REASON_WALK_LEVEL_POLICY_INVALID, refusals.REASON_MEASURE_SPL_CALIBRATION_REQUIRED,
    refusals.REASON_WALK_COMMISSIONING_STOP_UNSET, refusals.REASON_WALK_STIMULUS_NOT_ACCEPTED,
    refusals.REASON_WALK_OVER_CAPTURE_CAPACITY,
    "measurement_candidate_required", "measurement_candidate_invalid",
    "measurement_scope_invalid", "measurement_filters_invalid", "measurement_branch_channels",
    "retries_spent", "retry_gain_missing", "take_stopped", "cancelled",
    "measurement_door_session_live", "measurement_door_no_volume_owner", "measurement_door_volume_not_open",
    "wired_capture_failed", "program_not_composed",
])
def test_graph_and_walk_refusals_have_household_copy_and_retry_policy(code):
    spec = refusals.REASON_REGISTRY[code]
    assert spec.code == code
    assert isinstance(spec.message, str) and spec.message.strip()
    assert spec.template in (refusals.TEMPLATE_HARD_STOP, refusals.TEMPLATE_SESSION_RESTART)


@pytest.mark.parametrize("code", ["measurement_candidate_required", "measurement_unregistered"])
def test_refusal_copy_lookup_returns_fallback_copy_and_an_independent_action(code):
    message, action = refusals.refusal_copy_for(code)
    spec = refusals.REASON_REGISTRY.get(code, refusals.REASON_REGISTRY[refusals.REASON_INTERNAL_ERROR])
    assert message is spec.message
    assert action == spec.own_action
    if action is not None:
        action["id"] = "changed"
        assert refusals.refusal_copy_for(code)[1]["id"] == spec.own_action["id"]


@pytest.mark.parametrize("code", sorted(refusals.REASON_REGISTRY))
def test_the_web_envelope_carries_a_rows_own_action_and_never_its_templates(code):
    """A template's action is what a CLI prints; each web screen picks its button from the template itself."""
    spec = refusals.REASON_REGISTRY[code]
    assert refusal_envelope(code=code) == {
        "ok": False, "code": code, "error": refusals.reason_message(code, spec),
        "next_action": dict(spec.own_action) if spec.own_action else None,
    }


def test_no_two_rows_state_one_code():
    assert [spec.code for spec in refusals._REASONS] == list(refusals.REASON_REGISTRY)


def test_every_registry_row_offers_a_next_action_except_a_silent_auto_retry():
    """``jts-tune`` prints a run's fault under any registry code, so a row with no action of its own
    needs its template's. A silent auto-retry retries by itself, and no CLI prints it."""
    assert {code for code, spec in refusals.REASON_REGISTRY.items()
            if not spec.next_action and spec.template != refusals.TEMPLATE_SILENT_AUTO_RETRY} == set()


# The readers own most of these codes outside evidence_reasons, so the module scan below cannot see them.
@pytest.mark.parametrize("code, action", [
    (take_reading.REFUSE_TAKE_BAND_TOO_NARROW, "choose_window"),
    (take_reading.REFUSE_COMPARE_NO_COMMON_BAND, "name_comparand"),
    (take_reading.REFUSE_COMPARE_RATES_DIFFER, "name_comparand"),
    (take_reading.REFUSE_PREVIEW_UNREADABLE, "name_comparand"),
    (take_reading.REFUSE_COMPARE_NO_COMPARAND, "name_comparand"),
    ("measurement_captures_missing", "measure_again"),
    ("dsp_replay_window_unavailable", "choose_window"),
    ("bass_replay_manifest_predates_adr_0359", "render_again"),
    ("set_required", "name_set"),
    ("round_take_selection_required", "name_take"),
    # Measuring again cannot give a take an impulse for the role (ADR-0397 item 4).
    ("round_role_not_recorded", "name_take"),
    (evidence_reasons.REASON_COVERAGE_SHORT, "measure_common_band"),
])
def test_a_round_view_refusal_resolves_to_its_registry_action(code, action):
    spec = refusals.REASON_REGISTRY[code]
    assert (spec.code, spec.next_action and spec.next_action["id"]) == (code, action)


@pytest.mark.parametrize("code, template, action", [
    # The commissioning stop stays a stop no retry clears (non-negotiable 1); its copy names the room as a cause.
    (refusals.REASON_SPL_CEILING_EXCEEDED, refusals.TEMPLATE_HARD_STOP, "speaker_setup"),
    (refusals.REASON_LEVEL_UNSOLVED, refusals.TEMPLATE_SESSION_RESTART, "restart_session"),
    (refusals.REASON_INTERNAL_ERROR, refusals.TEMPLATE_SESSION_RESTART, "restart_session"),
    (refusals.REASON_NOT_REACHED, refusals.TEMPLATE_SESSION_RESTART, "restart_session"),
])
def test_a_stop_with_no_action_of_its_own_offers_its_templates(code, template, action):
    spec = refusals.REASON_REGISTRY[code]
    assert (spec.template, spec.own_action, spec.next_action["id"]) == (template, None, action)


#: The web failure screen shows a hard stop's action as a link, so each link names the page its label names.
@pytest.mark.parametrize("code, href", [
    ("tweeter_unprotected", "/sound/speaker/"), ("delay_graph_proof_failed", "/sound/speaker/"),
    ("key_unset", "/assistant/voice/"), ("measurement_output_muted", "/"),
    # The measure page has no tuning picker: a household copies a prompt, and its assistant makes the tuning.
    ("measurement_candidate_required", "/sound/speaker/"),
])
def test_an_action_links_to_the_page_its_label_names(code, href):
    assert refusals.REASON_REGISTRY[code].next_action["href"] == href


@pytest.mark.parametrize("module_name, prefixes", [
    ('jasper.audio_measurement.evidence_reasons', ''),
    ('jasper.active_speaker.rear.pair_evidence', 'REASON_'),
    ('jasper.audio_measurement.response.interference_nulls', 'REASON_'),
    ('jasper.active_speaker.room.limits', 'REASON_'),
    ('jasper.audio_measurement.program_analysis.timing_verification', 'REASON_'),
    ('jasper.active_speaker.rear.views', ('REASON_', 'REFUSE_')),
    ('jasper.active_speaker.diagnosis.features.classify', ('NO_ADMISSIBLE_', 'NO_FEATURES_', 'ROUND_SHAPE_')),
    ('jasper.active_speaker.rounds.verdicts', 'REASON_'),
    ('jasper.cli.round_views._common', 'REASON_'),
    ('jasper.cli.round_views.repeat', 'REASON_'),
    ('jasper.active_speaker.drivers.directivity', 'REASON_'),
])
def test_every_analysis_reason_is_one_evidence_code_with_a_next_action(module_name, prefixes):
    constants = {name: value for name, value in vars(evidence_reasons).items()
                 if name.isupper() and isinstance(value, str)}
    assert len(constants) == len(set(constants.values()))
    codes = {value for name, value in vars(import_module(module_name)).items()
             if name.isupper() and name.startswith(prefixes) and isinstance(value, str)}
    assert codes and codes <= set(constants.values())
    for code in codes:
        spec = refusals.REASON_REGISTRY[code]
        assert spec.code == code and spec.message and spec.own_action


def test_a_setup_step_links_to_a_page_that_has_the_setup():
    links = {spec.own_action["href"] for spec in refusals.REASON_REGISTRY.values()
             if spec.own_action and spec.own_action["id"] == "speaker_setup"}
    assert links and CROSSOVER_PAGE_PATH not in links


_BASE_SET = {"set_id": "a", "base": True, "capture_basis": {}}

#: Codes a gap or a refusal forwards through a variable: no raise site names them, so the scan below cannot see them.
_FORWARDED_CODES = {
    evidence_packet_document.NO_CANDIDATE_TAKES,
    evidence_reasons.FIELD_MALFORMED, evidence_reasons.SOURCE_UNREADABLE, branch_fit.NonFiniteTrimError.refusal_reason,
    # A run with no base set, and one with two.
    *(incumbent_room(None, {"sets": sets})[1] for sets in ([], [_BASE_SET, {**_BASE_SET, "set_id": "b"}])),
    # The evidence store's codes reach ``RoundViewsError`` as ``exc.code.value``, the bass descriptor's reach
    # ``refuse`` as ``exc.reason``, and a pinned corner's floor reaches the topology refusal as ``reason``.
    *(code.value for code in CommissioningEvidenceStoreErrorCode), *DYNAMIC_BASS_REFUSAL_REASONS,
    corner_admissibility.FC_REJECT_BELOW_DECLARED_FLOOR,
    # The three plan refusals carry their code as a class attribute, and the wizard client
    # answers with each ``REASON_*`` it names.
    LAYOUT_NOT_OFFERED, POSES_NAME_A_LAYOUT, DRIVER_NOT_OFFERED,
    *(value for name, value in vars(wizard_client).items() if name.startswith("REASON_")),
    # The candidate refuses each of its mapping-shaped optional fields as ``<name>_invalid``, in a loop.
    *(f"{name}_invalid" for name, kind in tune_candidate._OPTIONAL_FIELD_TYPES.items() if kind is dict),
}
#: Each helper that names a code in a gap or a refusal: the position of the argument that carries it, and the keywords
#: that do. ``refuse`` is what each judge's ``*PrescriptionRefused`` aliases raise, and ``_refuse`` what the candidate's
#: field checks raise; ``failed`` and ``refused`` are every CLI's refusal record, and ``speaker_refused``
#: (through ``jts-tune``'s ``_refused``) theirs for the speaker's refusal when the wizard named no code. An exception class needs no row here:
#: :func:`_classes_a_cli_catches` finds it by its constructor.
_CODE_ARGUMENTS: dict[Callable[..., object], tuple[int | None, tuple[str, ...]]] = {
    **dict.fromkeys((
        evidence_reasons.unavailable, refused_by_name, section_rules.refuse, tune_candidate._refuse,
    ), (0, ())),
    refusals.CrossoverV2Refused: (None, ("code",)),
    _refusal.failed: (1, ("reason", "code")), _refusal.refused: (0, ("reason", "code")),
    _refusal.speaker_refused: (1, ()), tune_run._refused: (1, ()),
}


def _module_name(path: pathlib.Path) -> str:
    parts = path.relative_to(pathlib.Path(jasper.__file__).parent.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _resolved(node: ast.expr, namespace: dict[str, object]) -> object:
    """What ``node`` names in a module: a literal, a module constant or an attribute chain of
    them. ``None`` for a local or any other expression."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return namespace.get(node.id)
    if isinstance(node, ast.Attribute):
        return getattr(_resolved(node.value, namespace), node.attr, None)
    return None


def _named_codes(node: ast.expr, namespace: dict[str, object]) -> set[str]:
    if isinstance(node, ast.IfExp):
        return _named_codes(node.body, namespace) | _named_codes(node.orelse, namespace)
    code = _resolved(node, namespace)
    return {code} if isinstance(code, str) else set()


def _code_arguments(call: ast.Call, position: int | None, keywords: tuple[str, ...]) -> list[ast.expr]:
    positional = [] if position is None else call.args[position:position + 1]
    return [*positional, *(each.value for each in call.keywords if each.arg in keywords)]


def _classes_a_cli_catches(
    trees: dict[pathlib.Path, ast.Module], aliases: dict[str, str],
) -> dict[Callable[..., object], tuple[int | None, tuple[str, ...]]]:
    """Each exception class whose constructor takes its code first, as ``reason`` or ``code``, and that a
    ``jasper/cli`` module names in an ``except``: the codes it carries reach a CLI's refusal record."""
    cli = pathlib.Path(jasper.__file__).parent / "cli"
    caught = {getattr(name, "id", getattr(name, "attr", None))
              for path, tree in trees.items() if path.is_relative_to(cli) for handler in ast.walk(tree)
              if isinstance(handler, ast.ExceptHandler) and handler.type is not None
              for name in (handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type])}
    found: dict[Callable[..., object], tuple[int | None, tuple[str, ...]]] = {}
    for path, tree in trees.items():
        for node in (each for each in ast.walk(tree) if isinstance(each, ast.ClassDef)):
            init = next((each for each in node.body if isinstance(each, ast.FunctionDef) and each.name == "__init__"), None)
            first = init.args.args[1].arg if init and len(init.args.args) > 1 else None
            if first in ("reason", "code") and {node.name, *(alias for alias, name in aliases.items() if name == node.name)} & caught:
                found[getattr(import_module(_module_name(path)), node.name)] = (0, (first,))
    return found


def _codes_raised_by_name() -> dict[str, str]:
    """Each code that a raise site or a gap names outright, and the first place it does."""
    root = pathlib.Path(jasper.__file__).parent
    trees = {path: ast.parse(path.read_text(encoding="utf-8")) for path in sorted(root.rglob("*.py"))}
    # ``AlignmentPrescriptionRefused = BlendPrescriptionRefused``: an alias raises the same codes.
    aliases = {target.id: node.value.id for tree in trees.values() for node in tree.body
               if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name)
               for target in node.targets if isinstance(target, ast.Name)}
    arguments = {**_CODE_ARGUMENTS, **_classes_a_cli_catches(trees, aliases)}
    names = {entry.__name__ for entry in arguments}
    names |= {alias for alias, name in aliases.items() if name in names}
    raised: dict[str, str] = {}
    for path, tree in trees.items():
        calls = [call for call in ast.walk(tree) if isinstance(call, ast.Call)
                 and getattr(call.func, "id", getattr(call.func, "attr", None)) in names]
        if not calls:
            continue
        module = _module_name(path)
        namespace = vars(import_module(module))
        for call in calls:
            entry = next((each for each in arguments if _resolved(call.func, namespace) is each), None)
            found = [] if entry is None else _code_arguments(call, *arguments[entry])
            for code in {code for argument in found for code in _named_codes(argument, namespace)}:
                raised.setdefault(code, f"{module}:{call.lineno}")
    return raised


def test_every_code_a_gap_or_refusal_names_has_registry_copy_and_a_next_action():
    """Guards a recurrence: the scan behind #5928 found dozens of codes raised through the gap
    shape, the evidence exception, the prescription refusals, the round bank or a CLI's
    ``failed()`` and ``refused()`` with no registry row, so a reader got a code with neither
    copy nor a next action."""
    raised = _codes_raised_by_name()
    assert {"gate_sweep_mixed_graphs", evidence_reasons.TAKE_CURVES_NOT_BANKED, "alignment_no_crossover_region",
            "driver_filter_malformed", "prescription_polarity_invalid",
            "already_banked", "baseline_config_validation_failed", "not_root",
            mic_calibration.REFUSE_NONE_REGISTERED,
            # Each class found by its constructor, and the wizard client's fallbacks.
            "authored_status_required", "candidate_malformed", "key_unset",
            "not_downloaded", "round_set_unknown", "run_refused",
            # The candidate's field checks: a literal, a module constant, and a gate.
            "delay_us_invalid", "room_correction_invalid", "tweeter_unprotected",
            } <= set(raised), "the scan no longer reads a literal, a name, an attribute, an alias, a keyword and a class"
    lacking = {code: raised.get(code, "forwarded") for code in raised.keys() | _FORWARDED_CODES
               if not ((spec := refusals.REASON_REGISTRY.get(code)) and spec.message and spec.own_action)}
    assert not lacking
