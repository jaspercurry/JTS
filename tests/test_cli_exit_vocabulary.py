# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Contract: the tuning CLIs speak ONE exit vocabulary, ``jasper/cli/_refusal.py``'s."""
from __future__ import annotations

import ast
import asyncio
import errno
import importlib
import importlib.util
import json
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, NamedTuple
from unittest.mock import Mock

import numpy as np
import pytest

from jasper.active_speaker import baseline_profile, bundles, candidate_bank, round_bank, round_view_builders
from jasper.active_speaker.bench.replay import DSP_REPLAY_SCHEMA
from jasper.active_speaker.commissioning_evidence_store import EVIDENCE_ROOT
from jasper.active_speaker.wizard_client import WizardClient
from jasper.active_speaker.crossover_v2 import harmonic_evidence, prescription_document, room_selection
from jasper.active_speaker.crossover_v2.refusal_copy import NEXT_CALLS, refusal_copy_for
from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.round_view_artifacts import CATALOG
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable
from jasper.cli import _refusal, _run_request, crossover_prescriber, round as round_cli, round_views, tune_document
from jasper.cli import tune
from tests.active_speaker_fixtures import deny_reading
from tests.crossover_v2_banked_round import (
    bank_executor_take,
    bank_measure_round,
    bank_seat_round,
    bank_verify_round,
    store_banked_evidence,
)
from jasper.active_speaker.tuning_calls import PRESCRIBER, TUNE, program_call
from jasper.platform import id_prefix
from jasper.platform.json_fields import sha256_file
from tests.crossover_v2_fixtures import bank_capture_round
from tests.test_take_impulses import bank_kept_impulse_take
from tests.room_median_fixture import write_room_median
from tests.run_manifest_fixture import manifest_set, write_manifest
from tests.test_crossover_v2_feature_classifier import _bundle as feature_bundle, _flat_ir as flat_ir, _resonant_ir as resonant_ir
from tests.test_crossover_v2_round_frequency_view import summed_capture_bundle  # noqa: F401
from tests.test_crossover_v2_harmonic_evidence import bank_driver_take
from tests.test_crossover_v2_nearfield_view import _take as nearfield_take
from tests.test_crossover_v2_room_prescription import _document as room_document
from tests.test_prescription_document import bank, base, bass_packet, document as prescription, evidence  # noqa: F401
from tests.test_preflight import ready_facts
from tests.test_round_views_bass_alignment import bass_round, nearfield_round, unplayed_woofer_round
from tests.test_round_views_directivity import BASELINE, _take as directivity_take
from tests.test_round_views_repeat import _mark_take as mark_take

CLI_DIR = Path(_refusal.__file__).resolve().parent

_MENU_SCRIPT = CLI_DIR.parents[1] / "scripts" / "generate-tuning-tool-menu.py"
_spec = importlib.util.spec_from_file_location("generate_tuning_tool_menu", _MENU_SCRIPT)
assert _spec is not None and _spec.loader is not None
_menu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_menu)

SHARED_RULE = tuple(
    name
    for name in _menu.TUNING_TOOL_MODULES
    if name not in _refusal.OWN_EXIT_VOCABULARY
)


#: The packages a tool's verbs live in, beside its own module.
_DISPATCHED = {"jasper.cli.tune": ("jasper.cli.round_views",)}


def _modules(module_name: str) -> tuple[str, ...]:
    return (module_name, *_DISPATCHED.get(module_name, ()))


def _sources(module_name: str) -> list[Path]:
    """This tool's own source: one module, or every module of a package, and the packages it dispatches to."""

    leaves = [CLI_DIR / name.rsplit(".", 1)[-1] for name in _modules(module_name)]
    return sorted(path for leaf in leaves
                  for path in (leaf.glob("*.py") if leaf.is_dir() else [leaf.with_suffix(".py")]))


def _declared_exit_names(module_name: str) -> set[str]:
    """The ``EXIT_*`` names this module assigns at module scope.

    Annotated assignments count too: ``EXIT_FOO: int = 4`` is the same drift.
    """

    targets = [
        target
        for path in _sources(module_name)
        for node in ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body
        for target in (
            node.targets if isinstance(node, ast.Assign)
            else [node.target] if isinstance(node, ast.AnnAssign)
            else []
        )
    ]
    return {
        target.id
        for target in targets
        if isinstance(target, ast.Name) and target.id.startswith("EXIT_")
    }


@pytest.mark.parametrize("module_name", SHARED_RULE)
def test_no_tuning_cli_numbers_its_own_exits(module_name: str) -> None:
    assert _declared_exit_names(module_name) == set()


@pytest.mark.parametrize("module_name", SHARED_RULE)
def test_every_tuning_cli_exit_name_is_the_shared_constant(module_name: str) -> None:
    """The names a tool exposes are ``_refusal``'s, with its values."""

    for module in map(importlib.import_module, _modules(module_name)):
        for name in (name for name in vars(module) if name.startswith("EXIT_")):
            assert getattr(module, name) is getattr(_refusal, name)


@pytest.mark.parametrize("module_name", sorted(_refusal.OWN_EXIT_VOCABULARY))
def test_the_exempt_modules_are_real_and_in_the_menu(module_name: str) -> None:
    """An exemption for a tool that left the menu is an exemption to delete."""

    assert module_name in _menu.TUNING_TOOL_MODULES


@pytest.mark.parametrize("fields", [
    {}, {"code": "a_code"},
    {"next_action": {"id": "apply_matching_room_layer"}},
    {"code": "measurement_candidate_speaker_mismatch",
     "next_action": {"id": "apply_matching_room_layer"}},
])
@pytest.mark.parametrize(("code", "status"), sorted(_refusal.STATUS_BY_CODE.items()))
def test_the_record_status_and_the_exit_code_always_agree(code, status, fields, capsys):
    assert _refusal.failed(code, "a_slug", {}, **fields) == code
    assert json.loads(capsys.readouterr().out) == {
        "status": status, "reason": "a_slug", "detail": {}, **fields,
    }


@pytest.mark.parametrize(("reason", "code", "action"), [
    ("round_not_found", None, "name_round"),
    ("evidence_unreadable", "round_not_found", "name_round"),
    ("evidence_unreadable", "a_code", "review_evidence"),
    ("a_slug", "a_code", None),
])
def test_a_refusal_carries_the_registry_action_of_its_code_else_its_reason(reason, code, action, capsys):
    _refusal.failed(_refusal.EXIT_REFUSED, reason, {}, code=code)
    assert (json.loads(capsys.readouterr().out).get("next_action") or {}).get("id") == action


def test_a_missing_round_refuses_with_its_registry_next_call(tmp_path, capsys):
    assert tune.main(["schema", "--round", str(tmp_path / "no-such-round")]) == _refusal.EXIT_UNREADABLE
    assert json.loads(capsys.readouterr().out)["next"][0]["call"] == program_call(*NEXT_CALLS["round_not_found"][0], installed=True)


_LIST_ROUNDS = ("jasper-round", "list")


@pytest.mark.parametrize(("argv", "reason", "facts", "next_words"), [
    (["view", "--bogus"], "usage", set(), ("jts-tune", "view", "--help")),
    (["view", "frequency", "--bogus"], "usage", set(), ("jts-tune", "view", "frequency", "--help")),
    (["view", "frequency"], "usage", set(), ("jts-tune", "view", "frequency", "--help")),
    (["bogus"], "usage", set(), ("jts-tune", "--help")),
    (["view", "frequency", "abcd"], "id_ambiguous", {"evidence"}, _LIST_ROUNDS),
    (["view", "frequency", "no-such-round"], "evidence_unreadable", {"code"}, _LIST_ROUNDS),
])
def test_a_tune_refusal_is_one_object_naming_its_facts_and_the_next_call(
    argv, reason, facts, next_words, tmp_path, monkeypatch, capsys,
):
    """ADR-0460 §6: stdout holds one small JSON object whose ``next`` is a call, never a web page."""
    real = round_bank.resolve_round

    def resolve(ref: str) -> Path:
        if ref == "abcd":
            ids = [f"abcd{n:08d}" for n in range(11)]
            raise round_bank.RoundBankError(id_prefix.ID_AMBIGUOUS, "ambiguous", evidence=id_prefix.ambiguity(ids))
        return real(ref)

    monkeypatch.setattr(round_bank, "resolve_round", resolve)
    monkeypatch.chdir(tmp_path)

    try:
        code = tune.main(argv)
    except SystemExit as usage_error:
        code = usage_error.code
    assert code == _refusal.EXIT_UNREADABLE
    out = capsys.readouterr().out
    document = json.loads(out)
    assert (document["status"], document["reason"], type(document["detail"])) == ("unreadable", reason, str)
    assert document.keys() - {"status", "reason", "detail"} == facts | {"next"}
    assert [entry["call"] for entry in document["next"]] == [program_call(*next_words, installed=True)]
    assert len(out.encode()) < 2000
    if "evidence" in facts:
        assert (document["evidence"]["match_count"], len(document["evidence"]["matches"])) == (11, 8)


@pytest.mark.parametrize(("detail", "fields", "next_words"), [
    ("a sentence", {}, (PRESCRIBER, "status")),
    ({"value": 9.0, "limit": 6.0, "unit": "dB", "band": [1, 2]},
     {"failed": {"value": 9.0, "limit": 6.0, "unit": "dB"}, "evidence": {"band": [1, 2]}}, (PRESCRIBER, "status")),
    ({"section": "room", "error": "a sentence", "evidence": {"seat": 1}},
     {"evidence": {"seat": 1}}, (TUNE, "schema", "room")),
])
def test_a_tune_refusal_lifts_its_facts_out_of_the_detail(detail, fields, next_words, capsys):
    with _refusal.tune_answers():
        _refusal.failed(_refusal.EXIT_REFUSED, "a_slug", detail)
    document = json.loads(capsys.readouterr().out)
    assert {key: document[key] for key in fields} == fields
    assert type(document["detail"]) is str and "next_action" not in document
    assert [entry["call"] for entry in document["next"]] == [program_call(*next_words, installed=True)]


def test_the_failing_codes_are_exactly_one_two_three() -> None:
    """A fourth failure word would need a fourth number, and there is none."""

    assert _refusal.EXIT_OK == 0
    assert sorted(_refusal.STATUS_BY_CODE) == [1, 2, 3]
    assert sorted(_refusal.EXIT_MEANINGS) == [0, 1, 2, 3]


def _basic_profile_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr(WizardClient, "open", lambda *a, **kw: (0, "unavailable"))
    return ["review", "--hostname", "jts.local"]


def _audition_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The one roster tool with no refusable INPUT: what it declines is the
    speaker's own state, so the state is what this sets. The refusal lands
    before the writer lock, so nothing reaches CamillaDSP."""

    from jasper.active_speaker import baseline_profile

    monkeypatch.setattr(
        baseline_profile, "load_applied_baseline_profile_state", lambda: None
    )
    return ["start"]


def _mic_calibration_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The household record is the input here, so its absence is the refusal:
    the door declines to show a mic nothing has registered."""

    monkeypatch.setenv(
        "JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(tmp_path / "absent.json")
    )
    return ["show"]


#: One invocation per tool that PASSES argparse and reaches the tool, and that
#: the tool must decline: a round, bundle or spec that is not there, a program
#: nobody ships, a coordinate off the walk's grid, an unavailable door. Argparse's own usage errors are deliberately absent -- the
#: parser exits before the tool can publish anything. None of these touches
#: hardware or the network, and none reaches a measurement door.
_REFUSING_ARGV: dict[str, Callable[[Path, pytest.MonkeyPatch], list[str]]] = {
    "jasper.cli.basic_profile": _basic_profile_argv,
    "jasper.cli.mic_calibration": _mic_calibration_argv,
    "jasper.cli.angle_capture": lambda tmp, mp: [
        "serve", "--attest-rig-clear", "--hostname", "jts.local", "--settle-s", "-1",
    ],
    # status refuses nothing but a speaker state this user cannot read.
    "jasper.cli.crossover_prescriber": lambda tmp, mp: (
        deny_reading(mp, *(resolve() for resolve in round_cli.LOCAL_STATE_PATHS)), ["status"])[1],
    "jasper.cli.round": lambda tmp, mp: [
        "run", "--poses", "not-a-layout",
    ],
    "jasper.cli.tune": lambda tmp, mp: ["view", "--round", str(tmp / "absent-round")],
    "jasper.cli.audition": _audition_argv,
}


@pytest.mark.parametrize("module_name", SHARED_RULE)
def test_every_tuning_cli_publishes_the_shared_refusal_document(
    module_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every CLI emits status, reason and detail, with optional code and next_action; jts-tune names
    evidence, the failed number and the next call in place of next_action."""

    module = importlib.import_module(module_name)

    code = module.main(_REFUSING_ARGV[module_name](tmp_path, monkeypatch))

    printed = capsys.readouterr()
    assert code in _refusal.STATUS_BY_CODE
    document = json.loads(printed.out)
    required = {"status", "reason", "detail"}
    optional = {"code", "evidence", "failed", "next"} if module_name == "jasper.cli.tune" else {"code", "next_action"}
    assert required <= document.keys() <= required | optional
    assert document["status"] == _refusal.STATUS_BY_CODE[code]
    assert printed.err.startswith(
        f"{document['status']} ({document['reason']}): "
    )


@pytest.mark.parametrize("resolve", round_cli.LOCAL_STATE_PATHS, ids=lambda resolve: resolve.__name__)
@pytest.mark.parametrize("module_name, argv", [
    ("jasper.cli.round", ["list"]),
    ("jasper.cli.round", ["wait", "--run", "run-1"]),
    ("jasper.cli.round", ["run", "--program", "speaker"]),
    ("jasper.cli.tune", ["view", "frequency", "round-a"]),
    ("jasper.cli.tune", ["view", "--round", "round-a"]),
    ("jasper.cli.crossover_prescriber", ["status"]),
    ("jasper.cli.crossover_prescriber", ["status", "round-a"]),
    ("jasper.cli.audition", ["start"]),
])
def test_a_tuning_cli_refuses_local_state_this_user_cannot_read(
    module_name: str, argv: list[str], resolve: Callable[[], Path],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The shared loaders read an unreadable file as an empty speaker, so a non-root run answered
    ``0 banked round(s)`` instead of refusing."""
    path = resolve()
    deny_reading(monkeypatch, path)
    # The round store is closed to that user too: reading a round named on the command line faults, naming its path.
    monkeypatch.setattr(
        round_bank, "resolve_round", Mock(side_effect=PermissionError(errno.EACCES, "Permission denied", str(path))),
    )

    code = importlib.import_module(module_name).main(argv)

    document = json.loads(capsys.readouterr().out)
    assert code == _refusal.EXIT_REFUSED
    if module_name == "jasper.cli.tune":
        assert (document["code"], document["evidence"], [entry["call"] for entry in document["next"]]) == (
            "local_state_unreadable", {"path": str(path)}, [program_call("jts-tune", *argv, installed=True)])
    else:
        assert (document["code"], document["detail"]["evidence"]) == ("local_state_unreadable", {"path": str(path)})
        assert document["next_action"]["id"] == "run_as_root"


@pytest.mark.parametrize("module_name, argv", [
    ("jasper.cli.tune", ["view"]),
    ("jasper.cli.audition", ["status"]),
    ("jasper.cli.audition", ["stop"]),
])
def test_a_verb_that_reads_no_local_state_runs_for_a_user_who_cannot_read_it(
    module_name: str, argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """``jasper-audition stop`` puts the applied graph back: no guard stands in front of it."""
    deny_reading(monkeypatch, *(resolve() for resolve in round_cli.LOCAL_STATE_PATHS))

    code = importlib.import_module(module_name).main(argv)

    assert code == _refusal.EXIT_OK
    assert "local_state_unreadable" not in capsys.readouterr().out


@pytest.mark.parametrize("module_name, argv, expected", [
    ("jasper.cli.round", ["reset", "--program", "rear", "--keep-timing"], (2, None)),
    ("jasper.cli.round", ["run", "--dry-run", "--base-url", "http://speaker.example"],
     (_refusal.EXIT_REFUSED, "dry_run_requires_local_host")),
    ("jasper.cli.tune", ["check", "doc.json", "--vary", "a=1"], (2, "usage")),
])
def test_an_argument_error_comes_before_the_state_refusal(
    module_name: str, argv: list[str], expected: tuple[int, str | None],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A bad flag combination is a usage error, or its own refusal, whoever runs it."""
    deny_reading(monkeypatch, *(resolve() for resolve in round_cli.LOCAL_STATE_PATHS))
    try:
        code = importlib.import_module(module_name).main(argv)
    except SystemExit as usage_error:
        code = usage_error.code
    answered = capsys.readouterr().out
    assert (code, json.loads(answered)["reason"] if answered else None) == expected


@pytest.mark.parametrize("module_name,verb", [
    ("jasper.cli.tune", "check"),
    ("jasper.cli.tune", "save"),
    ("jasper.cli.round", "reset"),
])
def test_document_failures_use_the_shared_contract(module_name, verb, tmp_path, monkeypatch, capsys):
    error = prescription_document.PrescriptionDocumentRefused(
        "bass_evidence_unavailable", "bass", "missing takes", evidence={"round_id": "round-1"})
    def refuse(*args, **kwargs):
        raise error
    monkeypatch.setattr(prescription_document, "saved_base", refuse)
    path = tmp_path / "document.json"
    path.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "base": "saved",
                                "sections": {}, "rationale": "Test a refusal."}))
    module = importlib.import_module(module_name)
    if verb != "reset":
        monkeypatch.setattr(tune_document, "saved_base", refuse)
    assert module.main([verb, *([] if verb == "reset" else [str(path)])]) == _refusal.EXIT_REFUSED
    printed = capsys.readouterr()
    answer = json.loads(printed.out)
    if verb == "reset":
        assert answer == {
            "status": "refused", "reason": error.code, "code": error.code,
            "detail": {"section": error.section, "error": error.error, "evidence": error.evidence},
            "next_action": refusal_copy_for(error.code)[1],
        }
    else:
        assert answer == {
            "status": "refused", "reason": error.code, "code": error.code, "detail": error.error,
            "evidence": {**error.evidence, "section": error.section},
            "next": [{"call": program_call(TUNE, "schema", "bass", installed=True), "why": "what the section may write"}],
        }
    assert printed.err


#: The ceiling on a numeric array an answer may carry: a curve or a grid
#: belongs in the artifact the answer names, never in the answer.
MAX_ANSWER_ARRAY = 16
#: The keys every answer shares; the rest are the fields its catalog row names.
_ENVELOPE = {"view", "schema", "subject", "parameters", "out", "bytes"}


class _FixtureRound(NamedTuple):
    """The two rounds ``tests/crossover_v2_banked_round`` banks -- stage 1's
    solos, ladder and entry baseline, stage 2's VERIFY sum -- and the bundle
    inside the first, which the bundle-taking verbs read instead of the tree."""

    measured: Path
    verified: Path
    bundle: Path
    seat: Path


def _fixture_round(root: Path) -> _FixtureRound:
    measured = bank_measure_round(root, candidates=("cand-a", "cand-b"))
    bundle, = (measured / "bundle").iterdir()
    round_ = _FixtureRound(
        measured=measured, verified=bank_verify_round(root), bundle=bundle,
        seat=bank_seat_round(root),
    )
    for tree in (round_.measured, round_.verified, round_.seat):
        store_banked_evidence(tree)
    return round_


def _room_grade_argv(round_: _FixtureRound) -> list[str]:
    write_room_median(round_.measured)
    return ["room-grade", str(round_.measured)]


def _directivity_argv(round_: _FixtureRound) -> list[str]:
    takes = [directivity_take(index, pose, level) for index, (pose, level) in enumerate(BASELINE)]
    write_manifest(round_.measured, groups=[{"set_id": "woofer", "capture_basis": {"role": "woofer"}, "takes": takes}])
    return ["directivity", str(round_.measured), "--set", "woofer"]


def _repeat_argv(round_: _FixtureRound) -> list[str]:
    for root in (round_.measured, round_.verified):
        write_manifest(root, groups=[{"set_id": root.name, "capture_basis": {"role": "woofer"},
                                      "takes": [mark_take(f"{root.name}-{i}", 0.5 * i) for i in range(2)]}])
    return ["repeat", str(round_.measured), str(round_.verified)]


def _on_fixture_round(argv: Callable[[_FixtureRound], list[str]]) -> Callable[[pytest.FixtureRequest, Path], list[str]]:
    return lambda request, root: argv(_fixture_round(root))


def _sweep_argv(request: pytest.FixtureRequest, root: Path, poses: int = 3, **takes: Any) -> list[str]:
    impulse = np.zeros(1800)
    impulse[100] = 1.0
    return ["sweep", str(bank_capture_round(root / "capture", [impulse] * poses, **takes)), "--scope", "round"]


def _kept_take_argv(view: str) -> Callable[[pytest.FixtureRequest, Path], list[str]]:
    def argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
        impulse = np.random.default_rng(0).normal(0.0, 1e-4, 36_000)
        impulse[12_150] += 1.0
        bundle, doc = bank_kept_impulse_take(root, request.getfixturevalue("monkeypatch"), impulse)
        return [view, str(bundle), "--take", doc["take_id"]]
    return argv


def _compare_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    impulse = np.random.default_rng(0).normal(0.0, 1e-4, 36_000)
    impulse[12_150] += 1.0
    monkeypatch = request.getfixturevalue("monkeypatch")
    a_bundle, a_doc = bank_kept_impulse_take(root / "a", monkeypatch, impulse)
    b_bundle, b_doc = bank_kept_impulse_take(root / "b", monkeypatch, 2 * impulse)
    return ["compare", str(a_bundle), str(b_bundle), "--a-take", a_doc["take_id"], "--b-take", b_doc["take_id"]]


def _dsp_levels_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    rate = 48000
    tone = np.sin(2 * np.pi * 60 * np.arange(rate) / rate)
    raw = root / "output.f64le"
    np.column_stack([tone, tone / 2]).astype("<f8").tofile(raw)
    manifest = root / "dsp_replay.json"
    manifest.write_text(json.dumps({
        "schema": DSP_REPLAY_SCHEMA, "render": {"output_sha256": sha256_file(raw)}, "sample_rate_hz": rate,
        "channels": 2, "graph_sha256": "graph", "stimulus_sha256": "stimulus", "main_db": -20,
    }))
    return ["dsp-levels", str(manifest), "--raw", str(raw), "--window-s", "0", "1"]


def _nearfield_argv(request: pytest.FixtureRequest, root: Path, kept: bool = True) -> list[str]:
    bundle = root / "sessions" / "nearfield"
    bundle.mkdir(parents=True)
    (bundle / "info.json").write_text(json.dumps({"session_id": bundle.name}))
    takes = [nearfield_take("w15", "woofer", 15, 90.0), nearfield_take("w30", "woofer", 30, 87.9, seed=1)] if kept else []
    write_manifest(bundle, program="nearfield/each", groups=[{"set_id": "nearfield", "capture_basis": {}, "takes": takes}])
    return ["nearfield", str(bundle)]


def _bass_argv(request: pytest.FixtureRequest, root: Path, scope: str = "candidate", **fields: Any) -> list[str]:
    bundle, _, _, bank_take = request.getfixturevalue("summed_capture_bundle")
    path = asyncio.run(bank_take("baseline", scope=scope, **fields))
    record = json.loads((bundle / EVIDENCE_ROOT / "artifacts" / path).read_text())
    write_manifest(bundle, program="bass", groups=[manifest_set([(path, record)], set_id="bass")])
    return ["bass", str(bundle), "--set", "bass"]


def _distortion_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    return ["distortion", str(bank_driver_take(root, request.getfixturevalue("monkeypatch"))[0])]


def _classify_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    bundle, _ = feature_bundle(root, resonant_ir(+3.0))
    return ["classify-features", str(bundle)]


def _applied_calibration(basis: Mapping[str, Any]) -> Any:
    calibration = basis.get("capture_calibration") or {}
    return calibration.get("calibration_id") if calibration.get("applied") else None


class _ViewRun(NamedTuple):
    """How one view is run to an answer; the parameters it declares; the ids
    its subject names, per round for a view that compares rounds; and whether
    one parameter equals the artifact's own record of it."""

    argv: Callable[[pytest.FixtureRequest, Path], list[str]]
    parameters: frozenset[str] = frozenset()
    subject: frozenset[str] = frozenset({"round_id"})
    recorded: Callable[[Mapping[str, Any], Mapping[str, Any]], bool] | None = None


_ROUND_SET_TAKES = frozenset({"round_id", "set_id", "take_ids"})

#: How each view is run to an answer -- or, for a view no fixture here can
#: feed, why not.
_VIEW_RUN: dict[str, str | _ViewRun] = {
    "repeat": _ViewRun(_on_fixture_round(_repeat_argv)),
    "candidates": _ViewRun(_on_fixture_round(lambda r: ["candidates", str(r.measured)])),
    "directivity": _ViewRun(
        _on_fixture_round(_directivity_argv),
        frozenset({"reference_pose", "ladder", "smoothing_fraction", "band_hz", "grid", "calibration_id"}),
        _ROUND_SET_TAKES, lambda p, a: p["band_hz"] == a["parameters"]["band_hz"]),
    "speaker-fit": "answer-only fit inputs are covered in test_round_views_speaker_fit",
    "sweep": _ViewRun(
        _sweep_argv, frozenset({"rungs_ms", "smoothing_fraction", "at_hz", "role"}), frozenset({"round_id", "take_ids"}),
        lambda p, a: p["rungs_ms"] == a["frame"]["rungs_ms"]),
    "impulse": _ViewRun(
        _kept_take_argv("impulse"),
        frozenset({"role", "impulse_source", "time_reference", "calibration_applied", "span_ms",
                   "onset_below_peak_db", "noise_before_onset_ms", "etc_span_fraction"}),
        frozenset({"set_id", "take_ids", "candidate_id"}),
        lambda p, a: p["span_ms"] == a["parameters"]["span_ms"]),
    "group-delay": _ViewRun(
        _kept_take_argv("group-delay"),
        frozenset({"role", "impulse_source", "time_reference", "calibration_applied", "window_ms",
                   "window_source", "lead_ms", "band_hz", "points_per_octave", "slope_span_octave"}),
        frozenset({"set_id", "take_ids", "candidate_id"}),
        lambda p, a: p["band_hz"] == a["parameters"]["band_hz"]),
    "decay": _ViewRun(
        _kept_take_argv("decay"),
        frozenset({"role", "impulse_source", "time_reference", "calibration_applied", "band_filter",
                   "figure_ranges_db", "noise_margin_db", "envelope_ms", "noise_tail_fraction"}),
        frozenset({"set_id", "take_ids", "candidate_id"}),
        lambda p, a: p["figure_ranges_db"] == a["parameters"]["figure_ranges_db"]),
    "compare": _ViewRun(
        _compare_argv,
        frozenset({"roles", "window_ms", "window_source", "lead_ms", "smoothing_fraction", "points_per_octave",
                   "band_hz", "level_removed", "calibration_applied"}),
        frozenset({"set_id", "take_ids", "candidate_id"}),
        lambda p, a: p["window_ms"] == a["parameters"]["window_ms"]),
    "frequency": _ViewRun(
        _on_fixture_round(lambda r: ["frequency", str(r.measured)]),
        frozenset({"ref_band_hz", "normalize"}),
        recorded=lambda p, a: all(curve["plot"]["ref_band_hz"] == p["ref_band_hz"]
                                  for run in a["runs"] for curve in run["series"])),
    "distortion": _ViewRun(
        _distortion_argv, frozenset({"band_hz", "calibration_id"}), frozenset({"take_ids"}),
        lambda p, a: all(block["sweep"]["read_band_hz"] in p["band_hz"][block["role"]] for block in a["roles"])),
    "bass": _ViewRun(
        _bass_argv, frozenset({"calibration_id"}), frozenset({"set_id", "candidate_id"}),
        lambda p, a: p["calibration_id"] == a["takes"][0]["calibration"]["calibration_id"]),
    "bass-alignment": _ViewRun(
        lambda request, root: ["bass-alignment", str(nearfield_round(root))], frozenset({"band_hz"}),
        frozenset({"take_ids"}), lambda p, a: p["band_hz"] == a["parameters"]["band_hz"]),
    "dsp-replay": "rendering needs the native DSP binary",
    "dsp-levels": _ViewRun(
        _dsp_levels_argv, frozenset({"window_s"}), frozenset(), lambda p, a: p["window_s"] == a["window_s"]),
    "classify-features": _ViewRun(
        _classify_argv, frozenset({"window_ms", "rungs_ms", "smoothing_fraction", "at_hz"}), frozenset(),
        lambda p, a: p["window_ms"] == a["measurement"]["gate_ms_primary"]),
    "room-grade": _ViewRun(
        _on_fixture_round(_room_grade_argv), frozenset({"calibration_id"}), frozenset({"round_id", "set_id"}),
        lambda p, a: p["calibration_id"] == _applied_calibration((a["evidence"] or {}).get("basis") or {})),
    "room": _ViewRun(
        _on_fixture_round(lambda r: ["room", str(r.seat)]), frozenset({"calibration_id"}),
        _ROUND_SET_TAKES | {"candidate_id"},
        lambda p, a: p["calibration_id"] == _applied_calibration(a["median"]["evidence"]["basis"])),
    "delay-landscape": _ViewRun(
        _on_fixture_round(lambda r: ["delay-landscape", str(r.bundle), "--fc-hz", "1800"]),
        frozenset({"fc_hz", "step_us", "path_difference_m", "inverted_role"}), frozenset({"round_id", "take_ids"}),
        lambda p, a: p["step_us"] == a["landscape"]["spec"]["step_us"]),
    "nearfield": _ViewRun(
        _nearfield_argv, frozenset({"ladder", "trusted_snr_db", "step_tolerance_db", "level_mismatch_db"}),
        frozenset({"take_ids"}),
        lambda p, a: p["step_tolerance_db"] == a["parameters"]["step_tolerance_db"]),
    "rear-fit": "the fit reads a rear/pair round and a target document; test_rear_fit pins its answer",
}


def _numeric_arrays(node: Any) -> Iterator[list[Any]]:
    """Every array carrying numbers in a document, at any depth."""

    if isinstance(node, Mapping):
        for value in node.values():
            yield from _numeric_arrays(value)
    elif isinstance(node, list):
        if any(
            isinstance(item, (int, float)) and not isinstance(item, bool)
            for item in node
        ):
            yield node
        for item in node:
            yield from _numeric_arrays(item)


class _Answered(NamedTuple):
    view: str
    code: int
    answer: dict[str, Any]
    artifact: dict[str, Any]
    artifact_bytes: int


#: Each view's one run, shared by the three tests below. It happens inside the
#: first of them to ask, under that test's own host isolation.
_ANSWERED: dict[str, _Answered] = {}

_VIEW_PARSER = tune.build_parser()._subparsers._group_actions[0].choices["view"]  # type: ignore[union-attr]


@pytest.fixture(params=_menu._subcommand_names(_VIEW_PARSER))
def view_answer(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> _Answered:
    """Each registered view run once to an answer, with the artifact it names."""

    run = _VIEW_RUN[request.param]
    if isinstance(run, str):
        pytest.skip(run)
    if request.param not in _ANSWERED:
        # A view of a LIVE session bundle lands beside the CALLER, so the
        # caller stands in the temporary directory.
        monkeypatch.chdir(tmp_path)
        code = tune.main(["view", *run.argv(request, tmp_path)])
        answer = json.loads(capsys.readouterr().out)
        written = Path(answer["out"])
        _ANSWERED[request.param] = _Answered(
            request.param, code, answer, json.loads(written.read_text()), written.stat().st_size,
        )
    return _ANSWERED[request.param]


def test_a_view_that_succeeds_prints_one_bounded_answer(view_answer: _Answered) -> None:
    """A success is an ANSWER: one document, and the artifact named rather
    than poured onto the operator's terminal."""

    assert view_answer.code == _refusal.EXIT_OK
    assert max((len(a) for a in _numeric_arrays(view_answer.answer)), default=0) <= MAX_ANSWER_ARRAY
    assert view_answer.artifact_bytes == view_answer.answer["bytes"]


def test_every_view_answers_under_one_envelope(view_answer: _Answered) -> None:
    """The answer names its view, the schema its artifact carries too, the ids
    of what it read, and exactly the parameters it declares, one of them equal
    to the artifact's own record of it."""

    run = _VIEW_RUN[view_answer.view]
    assert isinstance(run, _ViewRun)
    answer = view_answer.answer
    assert answer["view"] == view_answer.view
    assert answer["schema"] == view_answer.artifact["schema"]
    subject = answer["subject"]
    assert [set(one) for one in subject.get("rounds", [subject])] == [run.subject] * len(subject.get("rounds", [subject]))
    assert set(answer["parameters"]) == run.parameters
    assert run.recorded is None or run.recorded(answer["parameters"], view_answer.artifact)
    row = CATALOG.get(f"{round_views.PROG} {view_answer.view}") or CATALOG[
        f"{round_views.PROG} {view_answer.view} --scope {answer['scope']}"]
    assert answer.keys() - _ENVELOPE <= set(row.answer_fields)


def test_no_success_answer_or_artifact_carries_the_failure_status(view_answer: _Answered) -> None:
    """``status`` is how a failure is recognised (ADR-0237)."""

    assert "status" not in view_answer.answer
    assert "status" not in view_answer.artifact


def _prescription_argv(verb: str, *extra: str, room: bool = False) -> Callable[[pytest.FixtureRequest, Path], list[str]]:
    def argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
        banked, read = request.getfixturevalue("base"), request.getfixturevalue("evidence")
        request.getfixturevalue("monkeypatch").setattr(tune_document, "_document_evidence", lambda *args: read)
        sections = {"room": room_document(filters=[{"freq": 277, "q": 1, "gain": -3}])} if room else None
        path = root / "prescription.json"
        path.write_text(json.dumps(prescription(banked.fingerprint, sections)))
        return [*verb.split(), str(path), "--root", str(request.getfixturevalue("bank")), *extra]
    return argv


def _round_argv(argv: list[str], **wizard: Any) -> Callable[[pytest.FixtureRequest, Path], list[str]]:
    """A ``jasper-round`` verb whose preflight is ready, whose wizard answers each
    named call with 200 and its payload, and whose wait, apply and reset succeed:
    the answer is under test, not the run."""
    def argv_(request: pytest.FixtureRequest, root: Path) -> list[str]:
        monkeypatch = request.getfixturevalue("monkeypatch")
        monkeypatch.setattr(_run_request, "read_preflight_facts", ready_facts)
        for name, payload in wizard.items():
            monkeypatch.setattr(WizardClient, name, lambda *args, payload=payload, **_kwargs: (200, payload))
        for module, name, value in (
            (round_cli, "wait_for_round", lambda *args, **kwargs: {"status": "terminal", "result": "complete"}),
            (round_cli, "_round_session_dir", lambda run: str(root)),
            (round_bank, "finish_round", lambda path: (round_bank.BankedRound(root, {}), None)),
            (round_cli, "apply_by_fingerprint", lambda client, fingerprint: {
                "status": "applied", "candidate_fingerprint": fingerprint, "http": 200, "outcome": "applied"}),
            (prescription_document, "saved_base", lambda: (None, {})),
            (prescription_document, "reset_prescription_document", lambda **kwargs: {}),
            (prescription_document, "judge_prescription_document", lambda document, **kwargs: None),
            (candidate_bank, "publish_authored_candidate", lambda candidate: SimpleNamespace(fingerprint="f" * 64)),
            (baseline_profile, "load_applied_baseline_profile_state", lambda *args: None),
        ):
            monkeypatch.setattr(module, name, value)
        return argv
    return argv_


def _presets_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    """``jasper-round presets`` on a speaker ready to measure: the envelope is under test, not the catalog."""
    monkeypatch = request.getfixturevalue("monkeypatch")
    for target, value in (
        ("jasper.active_speaker.crossover_v2.conductor_context.resolve_conductor_context", lambda *args, **kwargs: None),
        ("jasper.active_speaker.setup_status.conductor_status", lambda: {}),
        ("jasper.active_speaker.preset_catalog.preset_catalog", lambda context: []),
    ):
        monkeypatch.setattr(target, value)
    return ["presets", "--json"]


#: The tools whose answers are not views, and one success per answer each
#: gives, by its ``ANSWER_SCHEMAS`` row. A room preview reads no take, so the
#: ``--take`` its rows name must not reach their subjects.
_OTHER_TOOLS = {"jasper-round": round_cli, "jasper-crossover-prescriber": crossover_prescriber,
                **dict.fromkeys(tune_document.VERBS, tune)}
_OTHER_ANSWERS: dict[str, Callable[[pytest.FixtureRequest, Path], list[str]]] = {
    "jasper-round list": lambda request, root: ["list"],
    "jasper-round show": lambda request, root: ["show", str(bank_measure_round(root))],
    "jasper-round run": _round_argv(["run", "--program", "room", "--layout", "seat_express", "--level-db", "-25",
                                     "--candidates", "base"], open_session={
        "capture": {"session_id": "run-1"},
        "staged": {"subject": {"candidate_ids": ["base"]}, "parameters": {"program": "room/seat"}, "schedule": {}}}),
    "jasper-round run --dry-run": _round_argv(["run", "--dry-run"]),
    "jasper-round placed": _round_argv(["placed", "--run", "run-1", "--pose", "2"],
                                      placed={"ok": True, "released": {"index": 1}}),
    "jasper-round stop": _round_argv(["stop", "--run", "run-1"], stop={"capture": {"session_id": "run-1"}}),
    "jasper-round status": _round_argv(["status", "--run", "run-1"], run_status={"run_id": "run-1", "status": "running"}),
    "jasper-round wait": _round_argv(["wait", "--run", "run-1", "--timeout", "0"]),
    "jasper-round apply": _round_argv(["apply", "a" * 64]),
    "jasper-round reset": _round_argv(["reset", "--program", "speaker", "--keep-timing"]),
    "jasper-round presets": _presets_argv,
    "jasper-crossover-prescriber status": lambda request, root: ["status"],
    "schema": lambda request, root: ["schema"],
    "check": _prescription_argv("check"),
    "save": _prescription_argv("save"),
    "check --preview": _prescription_argv("check --preview", "--take", "no-such-take", room=True),
    "check --preview --vary": _prescription_argv(
        "check --preview", "--take", "no-such-take", "--vary", "room.sides.mono[0].gain=-3,-6", "--out-dir", "grid",
        room=True),
}
#: The subject and parameters a receipt states, by row, for the rows whose case fixes both (ADR-0389).
_OTHER_ENVELOPES: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "jasper-round placed": ({}, {"pose": 2}),
    "jasper-round stop": ({}, {}),
    "jasper-round status": ({}, {}),
    "jasper-round apply": ({"candidate_id": "a" * 64}, {}),
    "jasper-round reset": ({"candidate_id": "f" * 64}, {"program": "speaker", "keep_timing": True}),
    "jasper-round presets": ({}, {}),
}


@pytest.mark.parametrize("row", sorted(row for row in ANSWER_SCHEMAS if row.split()[0] in _OTHER_TOOLS))
def test_every_other_tuning_answer_carries_the_view_envelope(
    row: str, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``jasper-round`` and the prescriber answer as a view does, naming only what they read (ADR-0387)."""

    prog, *words = row.split()
    tool = _OTHER_TOOLS[prog]
    verb = prog if tool is tune else words[0]
    monkeypatch.setattr(bundles, "sessions_dir", lambda: tmp_path / "sessions")
    monkeypatch.chdir(tmp_path)
    assert tool.main(_OTHER_ANSWERS[row](request, tmp_path)) == _refusal.EXIT_OK
    answer = json.loads(capsys.readouterr().out)
    assert (answer["view"], answer["schema"]) == (verb, ANSWER_SCHEMAS[row])
    assert isinstance(answer["subject"], dict) and isinstance(answer["parameters"], dict)
    assert "take_ids" not in answer["subject"]
    assert "status" not in answer
    assert row not in _OTHER_ENVELOPES or (answer["subject"], answer["parameters"]) == _OTHER_ENVELOPES[row]
    named = f"{round_views.PROG} {row}" if tool is tune else row
    assert named not in CATALOG or answer.keys() - _ENVELOPE <= set(CATALOG[named].answer_fields)


def _unanalysed_room_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    request.getfixturevalue("monkeypatch").setattr(room_selection, "analyzed_measurements", Mock(
        side_effect=EvidenceUnavailable("take_curves_not_banked", {})))
    return ["room", str(bank_seat_round(root))]


def _unbanked_frequency_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    (root / "bundle").mkdir()
    (root / "bundle" / "info.json").write_text(json.dumps({"session_id": "unbanked"}))
    return ["frequency", str(root / "bundle")]


def _disagreeing_grids_distortion_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    """A MEASURE take whose woofer repeat reads on a shifted grid, which no pooling by index may hide."""
    monkeypatch, read = request.getfixturevalue("monkeypatch"), harmonic_evidence.read_segment_distortion

    def shifted(program: Any, capture: Any, segment_id: str, *args: Any, **kwargs: Any) -> Any:
        reading = read(program, capture, segment_id, *args, **kwargs)
        return replace(reading, freqs_hz=reading.freqs_hz + 1.0) if segment_id == "sweep_w_rep" else reading

    monkeypatch.setattr(harmonic_evidence, "read_segment_distortion", shifted)
    return ["distortion", str(bank_driver_take(root, monkeypatch)[0])]


def _malformed_distortion_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    """A branch take whose banked reading is not an object."""
    record = bank_executor_take(root, request.getfixturevalue("monkeypatch"), raw_record={"graph_scope": "candidate_branches"})
    path, = root.glob("sessions/*/evidence/v1/artifacts/crossover_v2/*/positions/*.json")
    path.write_text(json.dumps({**record, "analysis": {**record["analysis"], "distortion": ["not an object"]}}))
    return ["distortion", str(next(root.glob("sessions/*")))]


def _ghost_bass_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    bundle = request.getfixturevalue("summed_capture_bundle")[0]
    write_manifest(bundle, program="bass", groups=[manifest_set([("ghost.json", {"take_id": "ghost"})], set_id="bass")])
    return ["bass", str(bundle), "--set", "bass"]


def _disjoint_seats_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    select, bands = round_view_builders.select_seat_takes, ((20.0, 100.0), (1000.0, 20000.0))

    def disjoint(*args: Any, **kwargs: Any) -> Any:
        selection = select(*args, **kwargs)
        return replace(selection, takes=tuple(replace(take, band_hz=bands[index % 2])
                                              for index, take in enumerate(selection.takes)))

    request.getfixturevalue("monkeypatch").setattr(round_view_builders, "select_seat_takes", disjoint)
    return ["room", str(bank_seat_round(root))]


def _pre_adr_0359_levels_argv(request: pytest.FixtureRequest, root: Path) -> list[str]:
    argv = _dsp_levels_argv(request, root)
    manifest = Path(argv[1])
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()),
                                    "bass_attribution": {"stages": {"volume_taper": {}}}}))
    return argv


#: Evidence a view reads and cannot grade, and the reason it names for not grading it.
_CANNOT_GRADE: dict[str, tuple[Callable[[pytest.FixtureRequest, Path], list[str]], str]] = {
    "bass": (lambda request, root: _bass_argv(request, root, scope="drivers"), "measurement_analysis_program_unsupported"),
    "bass (no captured take)": (lambda request, root: _bass_argv(request, root, measurement_status="incomplete"),
                                "measurement_captures_missing"),
    # A band above every woofer's corner cannot place it.
    "bass-alignment": (lambda request, root: ["bass-alignment", str(nearfield_round(root)), "--band-hz", "150", "300"],
                       "coverage_short"),
    # Gaps that differ refuse by the woofer's, not by the tweeter's that sorts first.
    "bass-alignment (a woofer with no raw curve)": (
        lambda request, root: ["bass-alignment", str(unplayed_woofer_round(root))], "take_curves_not_banked"),
    "candidates": (lambda request, root: ["candidates", str(bank_measure_round(root))], "candidates_no_ladder"),
    "classify-features": (lambda request, root: ["classify-features", str(feature_bundle(root, flat_ir())[0])],
                          "classification_no_features_detected"),
    "distortion": (_disagreeing_grids_distortion_argv, "sweep_grids_disagree"),
    "dsp-levels (past the render)": (lambda request, root: [*_dsp_levels_argv(request, root)[:-2], "1", "2"],
                                     "dsp_replay_window_unavailable"),
    "dsp-levels (pre-ADR-0359 bass)": (_pre_adr_0359_levels_argv, "bass_replay_manifest_predates_adr_0359"),
    "frequency": (_unbanked_frequency_argv, "take_curves_not_banked"),
    "impulse": (lambda request, root: [*_kept_take_argv("impulse")(request, root), "--role", "woofer"],
                "round_role_not_recorded"),
    "nearfield": (lambda request, root: _nearfield_argv(request, root, kept=False), "nearfield_no_kept_takes"),
    "room": (_unanalysed_room_argv, "take_curves_not_banked"),
    "room (no shared bin)": (_disjoint_seats_argv, "coverage_short"),
    "sweep": (lambda request, root: _sweep_argv(request, root, poses=1), "gate_sweep_single_pose"),
    # A MEASURE take keeps its drivers' impulses and no summed one (#5928 TB7b).
    "sweep (MEASURE takes)": (lambda request, root: _sweep_argv(request, root, kept_role="woofer"),
                              "round_role_not_recorded"),
}


@pytest.mark.parametrize("view", sorted(_CANNOT_GRADE))
def test_a_view_that_cannot_grade_what_it_read_refuses_by_its_reason(
    view: str, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv, reason = _CANNOT_GRADE[view]
    monkeypatch.chdir(tmp_path)
    assert tune.main(["view", *argv(request, tmp_path)]) == _refusal.EXIT_REFUSED
    record = json.loads(capsys.readouterr().out)
    assert (record["reason"], type(record["detail"]), len(record["next"])) == (reason, str, 1)
    assert "next_action" not in record


#: Input a view cannot read, and the code its refusal carries: a set that names
#: a take with no record, and a banked reading that is not an object.
_UNREADABLE: dict[str, tuple[Callable[[pytest.FixtureRequest, Path], list[str]], str | None]] = {
    "bass (a take with no record)": (_ghost_bass_argv, None),
    "bass-alignment (a banked curve it cannot parse)": (
        lambda request, root: ["bass-alignment", str(bass_round(root, [0.0])), "--take", "b0"], None),
    "distortion (a reading that is not an object)": (_malformed_distortion_argv, "field_not_object"),
}


@pytest.mark.parametrize("case", sorted(_UNREADABLE))
def test_what_a_view_cannot_read_is_unreadable_not_refused(
    case: str, request: pytest.FixtureRequest, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    argv, code = _UNREADABLE[case]
    monkeypatch.chdir(tmp_path)
    assert tune.main(["view", *argv(request, tmp_path)]) == _refusal.EXIT_UNREADABLE
    record = json.loads(capsys.readouterr().out)
    assert (record["reason"], record.get("code")) == (round_views.REASON_UNREADABLE, code)
