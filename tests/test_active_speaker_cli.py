# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from jasper.cli.active_speaker import main


def test_persisted_candidate_source_is_owned_only_by_safe_graph_host() -> None:
    repo = Path(__file__).resolve().parents[1]
    owners: set[tuple[str, str]] = set()

    for path in (repo / "jasper").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
            name = (
                call.func.id
                if isinstance(call.func, ast.Name)
                else call.func.attr
                if isinstance(call.func, ast.Attribute)
                else None
            )
            if name != "classify_bass_extension_graph":
                continue
            source = next(
                (keyword.value for keyword in call.keywords if keyword.arg == "evidence_source"),
                None,
            )
            if not isinstance(source, ast.Constant) or source.value != "persisted_candidate":
                continue
            enclosing = [
                function
                for function in functions
                if function.lineno <= call.lineno <= (function.end_lineno or call.lineno)
            ]
            owner = min(
                enclosing,
                key=lambda function: (function.end_lineno or function.lineno)
                - function.lineno,
            )
            owners.add((path.relative_to(repo).as_posix(), owner.name))

    assert owners == {
        (
            "jasper/active_speaker/graph_selector.py",
            "safe_graph_for_current_topology",
        )
    }


from jasper.audio_routes.output_topology_store import save_output_topology
from jasper.audio_routes.output_topology import OUTPUT_TOPOLOGY_KIND, OutputTopology


def test_environment_probe_cli_json_reports_payload(monkeypatch, capsys):
    monkeypatch.setattr(
        "jasper.cli.active_speaker.probe_active_speaker_environment",
        lambda **kwargs: {
            "status": "blocked",
            "camilla_config": {
                "classification": "jts_outputd_stereo",
                "path": "/etc/camilladsp/outputd-cutover.yml",
                "label": "JTS outputd stereo config",
                "playback_device": "jts_ring_playback",
                "playback_channels": 2,
                "volume_limit_db": 0.0,
            },
            "camilla_validation": {"status": "valid"},
            "alsa": {"available": True, "devices": [1]},
            "issues": [],
        },
    )

    code = main(["environment-probe", "--json"])

    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "blocked"
    assert payload["camilla_config"]["classification"] == "jts_outputd_stereo"


@pytest.mark.parametrize(
    "explicit_staged_metadata",
    [True, False],
    ids=["explicit", "default"],
)
def test_runtime_safe_graph_cli_writes_staged_config_for_active_topology(
    tmp_path: Path,
    capsys,
    monkeypatch,
    explicit_staged_metadata: bool,
):
    from tests.test_active_speaker_runtime_contract import _active_yaml, _flat_yaml, _staged_metadata
    from tests.active_speaker_fixtures import _active_topology

    topology = _active_topology("mono", "active_2_way")
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(topology, path=topology_path)
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_flat_yaml(), encoding="utf-8")
    staged = tmp_path / "active_speaker_staged_startup.yml"
    staged.write_text(_active_yaml("mono", 2, frozenset()), encoding="utf-8")
    metadata = tmp_path / "active_speaker_staged_config.json"
    metadata.write_text(
        json.dumps(_staged_metadata(topology, staged)),
        encoding="utf-8",
    )
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {flat}\n", encoding="utf-8")

    argv = [
        "runtime-safe-graph",
        "--topology",
        str(topology_path),
        "--statefile",
        str(statefile),
        "--flat-config",
        str(flat),
    ]
    if explicit_staged_metadata:
        argv.extend(["--staged-metadata", str(metadata)])
    else:
        monkeypatch.setenv(
            "JASPER_ACTIVE_SPEAKER_STAGED_METADATA_PATH",
            str(metadata),
        )
    argv.extend(["--write-statefile", "--json"])

    code = main(argv)

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["status"] == "select_active_startup"
    assert payload["statefile_written"] is True
    assert f"config_path: {staged}" in statefile.read_text(encoding="utf-8")


def test_runtime_safe_graph_cli_composes_flat_before_writing_statefile(
    tmp_path: Path,
    capsys,
    monkeypatch,
):
    from tests.test_active_speaker_runtime_contract import _flat_yaml
    from tests.active_speaker_fixtures import _full_range_stereo

    topology = _full_range_stereo()
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(topology, path=topology_path)
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_flat_yaml(), encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    calls = []

    def compose(decision, **kwargs):
        calls.append((decision.status, kwargs))
        return decision

    monkeypatch.setattr(
        "jasper.active_speaker.runtime_convergence.compose_selected_flat_graph",
        compose,
    )

    code = main(
        [
            "runtime-safe-graph",
            "--topology",
            str(topology_path),
            "--statefile",
            str(statefile),
            "--flat-config",
            str(flat),
            "--no-applied-baseline",
            "--write-statefile",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert calls == [("select_flat", {"topology": topology})]
    assert payload["statefile_written"] is True


def test_runtime_safe_graph_cli_prefers_applied_baseline_state(
    tmp_path: Path,
    capsys,
):
    from tests.test_active_speaker_runtime_contract import (
        _active_baseline_yaml, _active_yaml, _flat_yaml, _staged_metadata,
    )
    from tests.active_speaker_fixtures import _active_topology

    topology = _active_topology("mono", "active_2_way")
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(topology, path=topology_path)
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_flat_yaml(), encoding="utf-8")
    staged = tmp_path / "active_speaker_staged_startup.yml"
    staged.write_text(_active_yaml("mono", 2, frozenset()), encoding="utf-8")
    baseline = tmp_path / "active_speaker_baseline.yml"
    baseline.write_text(_active_baseline_yaml("mono", 2), encoding="utf-8")
    metadata = tmp_path / "active_speaker_staged_config.json"
    metadata.write_text(
        json.dumps(_staged_metadata(topology, staged)),
        encoding="utf-8",
    )
    profile_state = tmp_path / "active_speaker_baseline_profile.json"
    profile_state.write_text(
        json.dumps({"status": "applied", "config": {"path": str(baseline)}}),
        encoding="utf-8",
    )
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {staged}\n", encoding="utf-8")

    code = main([
        "runtime-safe-graph",
        "--topology",
        str(topology_path),
        "--statefile",
        str(statefile),
        "--flat-config",
        str(flat),
        "--staged-metadata",
        str(metadata),
        "--applied-baseline-state",
        str(profile_state),
        "--write-statefile",
        "--json",
    ])

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["status"] == "select_active_baseline"
    assert payload["preferred_graph"]["classification"] == "approved_active_runtime"
    assert payload["statefile_written"] is True
    assert f"config_path: {baseline}" in statefile.read_text(encoding="utf-8")


def _parked_config_dir(monkeypatch, tmp_path: Path) -> Path:
    """Point the parked graph's generated-config dir at tmp_path.

    ``parked_muted_config_path`` resolves it through
    ``staging.DEFAULT_CAMILLA_CONFIG_DIR`` (one spelling of the dir), so patching
    that constant relocates the whole parked path without a test-only flag.
    """
    from jasper.active_speaker import staging as staging_mod

    monkeypatch.setattr(staging_mod, "DEFAULT_CAMILLA_CONFIG_DIR", tmp_path)
    return tmp_path / "active_speaker_parked.yml"


def test_runtime_safe_graph_cli_parks_and_exits_success(
    tmp_path: Path,
    capsys,
    monkeypatch,
):
    # #2135: the install step invokes this CLI and fails the deploy on a nonzero
    # exit. A parked box must exit 0 so the deploy completes and the manifest
    # advances, and the transcript must print the two exits, not a blocker wall.
    from jasper.active_speaker.graph_selector import PARKED_MUTED_EXITS
    from tests.test_active_speaker_runtime_contract import _flat_yaml
    from tests.active_speaker_fixtures import _active_topology

    topology = _active_topology("mono", "active_2_way")
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(topology, path=topology_path)
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_flat_yaml(), encoding="utf-8")
    metadata = tmp_path / "active_speaker_staged_config.json"
    metadata.write_text("{}\n", encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {flat}\n", encoding="utf-8")
    parked = _parked_config_dir(monkeypatch, tmp_path)

    code = main([
        "runtime-safe-graph",
        "--topology",
        str(topology_path),
        "--statefile",
        str(statefile),
        "--flat-config",
        str(flat),
        "--staged-metadata",
        str(metadata),
        "--write-statefile",
    ])

    printed = capsys.readouterr().out
    assert code == 0
    assert "Runtime graph decision: parked_muted" in printed
    assert f"next: {PARKED_MUTED_EXITS}" in printed
    assert "[blocker]" not in printed
    assert parked.exists()
    assert f"config_path: {parked}" in statefile.read_text(encoding="utf-8")


def test_runtime_safe_graph_cli_parks_a_blocker_bearing_draft_and_prints_it(
    tmp_path: Path,
    capsys,
    monkeypatch,
):
    # #2145: a roleful topology carrying a topology-level blocker used to exit 1
    # here and abort every deploy, even though the parked graph it was refusing
    # is structurally silent. It now parks and exits 0 — but LOUDLY: the CLI
    # prints only `SafeGraphDecision.issues`, so this asserts the blocker
    # actually reaches the install transcript rather than vanishing with the
    # refusal that used to carry it.
    from dataclasses import replace

    from jasper.active_speaker.graph_selector import PARKED_MUTED_EXITS
    from tests.test_active_speaker_runtime_contract import _flat_yaml
    from tests.active_speaker_fixtures import _active_topology

    topology = _active_topology("mono", "active_2_way")
    draft = replace(
        topology,
        speaker_groups=tuple(
            replace(
                group,
                channels=tuple(
                    replace(channel, physical_output_index=None)
                    if channel.role == "tweeter"
                    else channel
                    for channel in group.channels
                ),
            )
            for group in topology.speaker_groups
        ),
    )
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(draft, path=topology_path)
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_flat_yaml(), encoding="utf-8")
    metadata = tmp_path / "active_speaker_staged_config.json"
    metadata.write_text("{}\n", encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {flat}\n", encoding="utf-8")
    parked = _parked_config_dir(monkeypatch, tmp_path)

    code = main([
        "runtime-safe-graph",
        "--topology",
        str(topology_path),
        "--statefile",
        str(statefile),
        "--flat-config",
        str(flat),
        "--staged-metadata",
        str(metadata),
        "--write-statefile",
    ])

    printed = capsys.readouterr().out
    # The deploy proceeds...
    assert code == 0
    assert "Runtime graph decision: parked_muted" in printed
    assert f"next: {PARKED_MUTED_EXITS}" in printed
    assert parked.exists()
    assert f"config_path: {parked}" in statefile.read_text(encoding="utf-8")
    # ...and the blocker is still on screen, named, exactly once.
    assert "[blocker] physical_output_unassigned:" in printed
    assert printed.count("physical_output_unassigned") == 1


def test_runtime_safe_graph_cli_names_capability_aware_exits(
    tmp_path: Path,
    capsys,
    monkeypatch,
):
    """The CLI must resolve the parked exits through the OWNED helper.

    On a DAC that declares no active outputd lane, "finish crossover preview"
    can never succeed, so `parked_muted_exits` drops it. The CLI used to print
    the bare `PARKED_MUTED_EXITS` constant, which offers that impossible action
    anyway — and because the constant and the helper agree on every ORDINARY
    DAC, only a passive-only profile can tell the two apart. That is what this
    fixture is for; without it a revert to the constant passes silently.
    """
    from jasper.active_speaker.graph_selector import (
        PARKED_MUTED_EXITS,
        parked_muted_exits,
    )
    from tests.active_speaker_fixtures import register_passive_only_dac
    from tests.test_active_speaker_runtime_contract import _flat_yaml

    profile = register_passive_only_dac(monkeypatch)
    topology = OutputTopology.from_mapping({
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": "bench",
        "name": "Bench speaker",
        "status": "draft",
        "hardware": {
            "device_id": profile.id,
            "device_label": profile.label,
            "physical_output_count": profile.physical_output_count,
        },
        "speaker_groups": [{
            "id": "mono",
            "label": "Mono",
            "kind": "mono",
            "mode": "active_2_way",
            "channels": [
                {
                    "role": "woofer",
                    "physical_output_index": 0,
                    "identity_verified": True,
                },
                {
                    "role": "tweeter",
                    "physical_output_index": 1,
                    "identity_verified": True,
                    "startup_muted": True,
                    "protection_required": True,
                },
            ],
        }],
        "routing": {"mono_group_id": "mono"},
    })
    # The fixture is only meaningful if the helper and the constant DISAGREE.
    assert parked_muted_exits(topology) != PARKED_MUTED_EXITS

    topology_path = tmp_path / "output_topology.json"
    save_output_topology(topology, path=topology_path)
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_flat_yaml(), encoding="utf-8")
    metadata = tmp_path / "active_speaker_staged_config.json"
    metadata.write_text("{}\n", encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {flat}\n", encoding="utf-8")
    _parked_config_dir(monkeypatch, tmp_path)

    code = main([
        "runtime-safe-graph",
        "--topology",
        str(topology_path),
        "--statefile",
        str(statefile),
        "--flat-config",
        str(flat),
        "--staged-metadata",
        str(metadata),
    ])

    printed = capsys.readouterr().out
    assert code == 0
    assert f"next: {parked_muted_exits(topology)}" in printed
    assert profile.label in printed


def test_runtime_safe_graph_cli_still_fails_on_an_unsafe_staged_graph(
    tmp_path: Path,
    capsys,
    monkeypatch,
):
    # The other half of the matrix: a staged graph that EXISTS but fails its
    # safety proof keeps exiting nonzero with its blockers. Parking is only for
    # "no staged graph at all".
    from tests.test_active_speaker_runtime_contract import _active_yaml, _flat_yaml, _staged_metadata
    from tests.active_speaker_fixtures import _active_topology

    topology = _active_topology("mono", "active_2_way")
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(topology, path=topology_path)
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_flat_yaml(), encoding="utf-8")
    staged = tmp_path / "active_speaker_staged_startup.yml"
    staged.write_text(_active_yaml("mono", 2, {1}), encoding="utf-8")
    metadata = tmp_path / "active_speaker_staged_config.json"
    metadata.write_text(
        json.dumps(_staged_metadata(topology, staged)),
        encoding="utf-8",
    )
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {flat}\n", encoding="utf-8")
    parked = _parked_config_dir(monkeypatch, tmp_path)

    code = main([
        "runtime-safe-graph",
        "--topology",
        str(topology_path),
        "--statefile",
        str(statefile),
        "--flat-config",
        str(flat),
        "--staged-metadata",
        str(metadata),
        "--write-statefile",
    ])

    printed = capsys.readouterr().out
    assert code == 1
    assert "Runtime graph decision: blocked" in printed
    assert "[blocker]" in printed
    assert not parked.exists()
    assert f"config_path: {flat}" in statefile.read_text(encoding="utf-8")


def test_runtime_safe_graph_cli_rejects_corrupt_topology_without_repair(
    tmp_path: Path,
    capsys,
):
    from tests.test_active_speaker_runtime_contract import _flat_yaml

    topology_path = tmp_path / "output_topology.json"
    topology_path.write_text("{not json", encoding="utf-8")
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_flat_yaml(), encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text("config_path: /tmp/old.yml\nvolume: -20.0\n", encoding="utf-8")
    before = statefile.read_text(encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        main([
            "runtime-safe-graph",
            "--topology",
            str(topology_path),
            "--statefile",
            str(statefile),
            "--flat-config",
            str(flat),
            "--write-statefile",
            "--json",
        ])

    assert exc.value.code == 2
    assert "not valid JSON" in capsys.readouterr().err
    assert statefile.read_text(encoding="utf-8") == before


def test_runtime_safe_graph_summary_names_hard_muted_outputs(capsys) -> None:
    """The operator line, pinned.

    It resolved the "a deliberately-silenced physical output has no operator
    trail" should-fix, and until this test existed it could be deleted with the
    whole suite green. Install's transcript is the only place a household or
    operator ever sees that a DAC output was intentionally muted; without the
    line a silent output reads as a fault later.
    """
    from jasper.cli.active_speaker import _print_runtime_safe_graph_summary

    payload = {
        "status": "preserve_current",
        "reason": "current CamillaDSP graph is legal for saved topology",
        "topology_contract": {
            "classification": "normal_mono_full_range",
            "requires_roleful_graph": False,
        },
        "current_graph": {
            "classification": "flat_full_range",
            "allowed": True,
            "config_path": "/etc/camilladsp/outputd-cutover.yml",
            "details": {"hard_muted_outputs": [1]},
        },
        "issues": [],
    }

    _print_runtime_safe_graph_summary(payload, wrote_statefile=False)
    printed = capsys.readouterr().out

    assert "current hard-muted outputs: 1 (not assigned by the saved topology)" in printed


def test_runtime_safe_graph_summary_is_silent_when_nothing_is_muted(capsys) -> None:
    """The ordinary stereo box's transcript is unchanged."""
    from jasper.cli.active_speaker import _print_runtime_safe_graph_summary

    payload = {
        "status": "select_flat",
        "reason": "saved topology has no roleful/protected outputs",
        "topology_contract": {
            "classification": "normal_stereo_full_range",
            "requires_roleful_graph": False,
        },
        "fallback_graph": {
            "classification": "flat_full_range",
            "allowed": True,
            "config_path": "/etc/camilladsp/outputd-cutover.yml",
            "details": {"hard_muted_outputs": []},
        },
        "issues": [],
    }

    _print_runtime_safe_graph_summary(payload, wrote_statefile=True)

    assert "hard-muted" not in capsys.readouterr().out


# --- #2285: baseline-reemit's own text must not teach a rejected endpoint ----


def _reemit_texts() -> dict[str, object]:
    """``baseline-reemit``'s two operator-facing strings, off the real parser.

    They live in different places, which is part of why they drifted apart:
    ``help=`` is stored on the PARENT's pseudo-action (it renders in the
    top-level listing) while ``description=`` is stored on the SUBPARSER (it
    renders on ``baseline-reemit --help``). Both are read here so neither can
    be trued up alone again.
    """

    from jasper.cli.active_speaker import build_parser

    for action in build_parser()._subparsers._group_actions:  # noqa: SLF001
        choices = getattr(action, "choices", None)
        if not isinstance(choices, dict) or "baseline-reemit" not in choices:
            continue
        sub = choices["baseline-reemit"]
        help_text = next(
            (
                pseudo.help or ""
                for pseudo in action._choices_actions  # noqa: SLF001
                if pseudo.dest == "baseline-reemit"
            ),
            "",
        )
        return {"help": help_text, "description": sub.description or "", "_sub": sub}
    raise AssertionError("baseline-reemit subparser not found")


def test_baseline_reemit_text_never_names_an_endpoint_argparse_rejects() -> None:
    """`help=` AND `description=` may only name endpoints the parser accepts.

    HOW THIS DRIFTED, which is why the guard covers both strings rather than
    the one that was wrong: `--endpoint` has `choices=("ring",)`, so argparse
    hard-errors anything else. The rollback direction (`aloop`) was retired
    with the snd-aloop ACTIVE lane, and the `help=` string was trued up while
    the `description=` beside it was missed — and `description=` is the one an
    operator running `baseline-reemit --help` actually reads.

    Derived from the parser's own `choices` rather than a hardcoded list, so
    adding a legal endpoint later does not have to touch this test; and driven
    off both attributes, because fixing one and not the other is the exact
    failure being pinned.
    """
    texts = _reemit_texts()
    endpoint = next(
        action for action in texts["_sub"]._actions  # noqa: SLF001
        if "--endpoint" in getattr(action, "option_strings", ())
    )
    legal = set(endpoint.choices or ())
    assert legal, "--endpoint must constrain its choices"

    # `aloop` names the retired rollback direction. It is the value that
    # actually drifted; `rejected` is derived against the live choices so this
    # test stops firing on its own if the endpoint is ever readmitted.
    rejected = {"aloop"} - legal
    assert rejected, "aloop is legal again — retire this guard"
    for attribute in ("help", "description"):
        text = str(texts[attribute])
        assert text, f"baseline-reemit has no {attribute}"
        for value in rejected:
            assert f"--endpoint {value}" not in text, (
                f"{attribute}= names `--endpoint {value}`, which argparse "
                f"rejects (choices={sorted(legal)})"
            )

    # NON-VACUITY: the surviving choice IS named in both strings, so a guard
    # that passed because both were empty or endpoint-free would fail here.
    for attribute in ("help", "description"):
        text = str(texts[attribute])
        assert any(f"--endpoint {value}" in text for value in legal), attribute
