# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Round CLI responses and requests through the wizard's fake HTTP transport."""
from __future__ import annotations

import io
import json
import asyncio
import subprocess
import sys
import urllib.error
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from jasper.active_speaker import baseline_record
from jasper.active_speaker import baseline_apply
from jasper.audio_routes import output_topology_store
from jasper.active_speaker import bundles, candidate_bank, graph_safety, round_bank, wizard_client as wc
from jasper.active_speaker.bundles import mark_state
from jasper.active_speaker.candidate_bank import publish_authored_candidate
from jasper.active_speaker.candidate_parts import candidate_from_design_draft
from jasper.active_speaker import baseline_profile
from jasper.active_speaker.crossover_v2.prescription_document import judge_prescription_document
from jasper.active_speaker.crossover_v2 import prescription_document as prescription_document_mod
from jasper.active_speaker.measured_crossover_candidate import MeasuredCrossoverAlignment, compile_candidate_config
from jasper.active_speaker.design_draft import load_design_draft
from jasper.web import correction_crossover_v2_apply as v2apply
from jasper.active_speaker.crossover_v2.round_inputs import round_inputs, resolve_set
from jasper.cli import round as cli
from jasper.cli._refusal import STATUS_BY_CODE
from tests.active_speaker_fixtures import isolated_candidate_bank as isolated_candidate_bank
from tests.crossover_v2_banked_round import bank_measure_round
from tests.test_crossover_v2_tuning_scope import BASS_EXTENSION, tuning_profile as tuning_profile
from tests.test_active_speaker_measured_crossover_candidate import _candidate, _room_correction
from tests.test_rear_output_foundation import _rear_document, _rear_pair
from tests.test_correction_crossover_v2_endpoints import _FakeApplyCam, _seed_baseline_apply_environment
from tests.test_prescription_document import document, timing_evidence
from tests.test_active_speaker_measurement_door import box as box  # noqa: F401

_FINGERPRINT = "a" * 64
_OTHER = "b" * 64
_ENVELOPE = ("view", "schema", "subject", "parameters")


def _unwrapped(answer):
    """An answer's own fields, without the envelope every answer shares."""
    return {key: value for key, value in answer.items() if key not in _ENVELOPE}

@pytest.mark.parametrize("argv,heavy", [(None, "numpy"), (["list"], "scipy"), (["show", "no-such-round"], "scipy")])
def test_round_stays_light_enough_for_a_pi_zero(argv, heavy):
    """The parser loads no NumPy, and the reads load no view stack (ADR-0226)."""
    result = subprocess.run(
        [sys.executable, "-c", (
            "import contextlib, io, json, sys\n"
            "from jasper.cli import round as cli\n"
            f"imported = {heavy!r} in sys.modules\n"
            "with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):\n"
            f"    cli.build_parser() if {argv!r} is None else cli.main({argv!r})\n"
            f"print(json.dumps([imported, {heavy!r} in sys.modules]))\n"
        )], capture_output=True, text=True, check=True, timeout=30,
    )
    assert json.loads(result.stdout) == [False, False]


class _FakeResponse:
    def __init__(self, body: str) -> None:
        self._body = body.encode("utf-8")
        self.status = 200

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpener:
    """Serves canned bodies by path suffix; records every request it saw."""

    def __init__(
        self,
        pages: dict[str, str],
        envelopes: list[str] | None = None,
        raises: dict[str, Exception] | None = None,
    ):
        self.pages = pages
        self.envelopes = list(envelopes or [])
        self.raises = dict(raises or {})
        self.requests: list = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        for path, error in self.raises.items():
            if request.full_url.endswith(path):
                raise error
        if request.full_url.endswith(wc.STATUS_PATH) and self.envelopes:
            return _FakeResponse(self.envelopes.pop(0))
        for path, page in self.pages.items():
            if request.full_url.endswith(path):
                return _FakeResponse(page)
        return _FakeResponse("")

    def posted_to(self, path: str) -> list:
        return [
            request
            for request in self.requests
            if request.data is not None and request.full_url.endswith(path)
        ]

    def posts(self) -> list:
        return [r for r in self.requests if r.data is not None]


def _envelope(**block) -> str:
    return json.dumps({"crossover_v2": block})


def _opener(*, v2=None, envelopes=None, raises=None, **pages) -> _FakeOpener:
    return _FakeOpener(
        {
            wc.CSRF_PAGE_PATH: '<meta name="jts-csrf" content="tok-abcd1234">',
            wc.STATUS_PATH: _envelope(**(v2 or {})),
            wc.SESSION_PATH: pages.get("session", "{}"),
            wc.APPLY_PATH: pages.get("apply", '{"status": "applied"}'),
        },
        envelopes=envelopes,
        raises=raises,
    )


def _lost(code: int) -> Exception:
    """What a dead daemon (0) and a refusing one (403) raise at the opener."""
    if not code:
        return urllib.error.URLError("[Errno 111] Connection refused")
    return urllib.error.HTTPError(
        "http://127.0.0.1", code, "Forbidden", {}, io.BytesIO(b"nope")
    )


def _run(argv, opener, monkeypatch, capsys):
    """The verb's exit code and the ONE document it answered with on stdout."""
    code = cli.main(list(argv), opener=opener)
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    "live",
    [
        {"candidate": {"fingerprint": _OTHER}},
        {"phase": "review"},
        {},
    ],
)
def test_apply_selects_a_banked_fingerprint_before_using_the_full_apply_path(
    live, monkeypatch, capsys
):
    opener = _opener(
        v2={"candidate": {"fingerprint": _FINGERPRINT}},
        envelopes=[_envelope(**live)],
    )
    code, receipt = _run(
        ["apply", _FINGERPRINT],
        opener, monkeypatch, capsys,
    )

    assert code == cli.EXIT_OK
    assert receipt["subject"] == {"candidate_id": _FINGERPRINT}
    assert [json.loads(request.data) for request in opener.posts()] == [
        {"expected_candidate_fingerprint": _FINGERPRINT},
    ]


def test_apply_posts_the_named_fingerprint_when_it_is_the_live_one(
    monkeypatch, capsys
):
    opener = _opener(v2={"candidate": {"fingerprint": _FINGERPRINT}})
    code, receipt = _run(
        ["apply", _FINGERPRINT],
        opener, monkeypatch, capsys,
    )

    assert code == cli.EXIT_OK
    assert receipt["subject"] == {"candidate_id": _FINGERPRINT}
    assert "status" not in receipt
    posted = opener.posted_to(wc.APPLY_PATH)
    assert [json.loads(r.data.decode()) for r in posted] == [
        {"expected_candidate_fingerprint": _FINGERPRINT}
    ]
    assert len(opener.posts()) == 1


def test_apply_sends_no_explicit_host_header_by_default(monkeypatch, capsys):
    """A same-box loopback client no longer resolves this speaker's own name
    into a synthetic Host header -- with no --hostname, urllib derives Host
    from base_url, and the management-host guard accepts loopback IPs with
    no identity lookup."""
    monkeypatch.setenv("JASPER_HOSTNAME", "other.local")
    opener = _opener(v2={"candidate": {"fingerprint": _FINGERPRINT}})
    code, _ = _run(["apply", _FINGERPRINT], opener, monkeypatch, capsys)

    assert code == cli.EXIT_OK
    assert opener.requests
    assert all(not request.has_header("Host") for request in opener.requests)


@pytest.mark.parametrize("cardioid", [False, True])
@pytest.mark.parametrize("program,keep_timing,sections", [
    (None, False, {"driver", "blend", "alignment", "rear_calibration", "bass", "room"}),
    (None, True, {"driver", "blend", "rear_calibration", "bass", "room"}),
    ("speaker", False, {"driver", "blend", "alignment"}),
    ("speaker", True, {"driver", "blend"}),
    ("rear", False, {"rear_calibration"}),
    ("bass", False, {"bass"}),
    ("room", False, {"room"}),
])
def test_reset_composes_and_applies_the_selected_scope(
    program, keep_timing, sections, cardioid, monkeypatch, capsys, tmp_path, isolated_candidate_bank,
):
    topology, _ = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    preset = None
    if cardioid:
        preset, topology = _rear_pair("mono")
    base = publish_authored_candidate(replace(_candidate(
        preset=preset, alignment=MeasuredCrossoverAlignment(22, "tweeter", "keep"),
        linearization={"tweeter": {"filters": [
            {"biquad_type": "Peaking", "freq": 4000, "q": 1, "gain": -1},
        ]}}, room_correction=_room_correction(), bass_extension=BASS_EXTENSION,
        rear_calibration=_rear_document() if cardioid else {},
    ), analysis={"measurement_status": "unmeasured"},
        blend_correction=[{"biquad_type": "Peaking", "freq": 1000, "q": 1, "gain": -1}]))
    base = publish_authored_candidate(judge_prescription_document(
        document(base.fingerprint), base=base, base_profile={},
    ))
    trims_db = base.candidate.role_attenuations_db
    timing = {"delay_us": 22, "polarity": "normal", "provenance": "measured"}
    applied = {"status": "applied", "source": {"measured_candidate_fingerprint": base.fingerprint},
               "timing": {**timing, "provenance": "incumbent"}, **(
        {"corrections": {role: {"gain_db": db} for role, db in trims_db.items()}}
        if trims_db else {}
    )}
    timing_kept = "alignment" not in sections
    persisted = {"timing": timing} if timing_kept else {}
    pre_apply_read = Mock(side_effect=[applied])
    post_apply_read = Mock(side_effect=[persisted])
    monkeypatch.setattr(prescription_document_mod, "load_applied_baseline_profile_state", pre_apply_read)
    monkeypatch.setattr(baseline_profile, "load_applied_baseline_profile_state", post_apply_read)
    monkeypatch.setattr(output_topology_store, "load_output_topology_strict", lambda: topology)
    real_compose = prescription_document_mod.judge_prescription_document
    composed_with: dict = {}
    def _spy_compose(document, *, base, evidence=None, base_profile=None):
        composed_with["document"] = document
        composed_with["base_profile"] = base_profile
        return real_compose(document, base=base, evidence=evidence, base_profile=base_profile)
    monkeypatch.setattr(prescription_document_mod, "judge_prescription_document", _spy_compose)

    opener = _opener()
    code, body = _run(["reset", *(["--program", program] if program else []),
                      *(["--keep-timing"] if keep_timing else [])],
                      opener, monkeypatch, capsys)

    assert code == cli.EXIT_OK, body
    candidate = candidate_bank.find_banked_candidate(body["subject"]["candidate_id"]).candidate
    assert candidate.role_attenuations_db == base.candidate.role_attenuations_db
    assert set(composed_with["document"]["sections"]) == sections
    for section, field in (("driver", "linearization"), ("blend", "blend_correction"),
                           ("alignment", "alignment"), ("rear_calibration", "rear_calibration"),
                           ("bass", "bass_extension"), ("room", "room_correction"), ("topology", "source_preset")):
        if section not in sections:
            assert json.dumps(candidate.to_dict().get(field), sort_keys=True) == json.dumps(
                base.candidate.to_dict().get(field), sort_keys=True)
        elif section == "alignment":
            assert candidate.alignment == MeasuredCrossoverAlignment()
        else:
            assert not getattr(candidate, field)
    if "driver" in sections:
        assert composed_with["document"]["sections"]["driver"]["pinned_trim_db"] == trims_db
    if "rear_calibration" in sections:
        assert composed_with["document"]["sections"]["rear_calibration"] is None
        if cardioid:
            graph = yaml.safe_load(compile_candidate_config(candidate, playback_device="null"))
            assert graph_safety.output_terminally_muted(
                graph, graph_safety.view_from_yaml_dict(graph), 2,
                mute_name="as_out2_rear_pending_mute", mute_gain_db=-120.0,
            )
    assert body["timing"] == {"saved": timing_kept,
                              "provenance": "measured" if timing_kept else None}
    assert body["trims_db"] == trims_db
    assert pre_apply_read.call_count == 1
    assert post_apply_read.call_count == 1
    assert composed_with["base_profile"] is applied
    assert [json.loads(request.data) for request in opener.posts()] == [
        {"expected_candidate_fingerprint": candidate.fingerprint},
    ]


@pytest.mark.parametrize("program", ["rear", "bass", "room"])
def test_reset_keep_timing_requires_timing_in_scope(program):
    opener = _opener()
    with pytest.raises(SystemExit) as caught:
        cli.main(["reset", "--program", program, "--keep-timing"], opener=opener)
    assert caught.value.code == 2
    assert not opener.requests


@pytest.mark.parametrize("source", ["saved", "measured"])
def test_apply_document_timing_reaches_record_and_loaded_graph(monkeypatch, tmp_path, capsys, source):
    topology, _ = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    base = publish_authored_candidate(candidate_from_design_draft(topology, load_design_draft(topology=topology)))
    saved = {"delay_us": 22, "polarity": "inverted", "provenance": "measured", "measured": {
        "round_id": "old", "take_id": "old-take", "graph_fingerprint": "old-graph", "at": "2026-09-14T12:00:00Z",
        "margin_db": .8, "residual_rms_db": .3, "repeat_spread_db": .2, "repeat_spread_us": 3, "repeat_count": 4,
    }} if source == "saved" else None
    if saved:
        (tmp_path / "baseline_profile.json").write_text(json.dumps({"status": "applied", "timing": saved,
            "artifact_schema_version": baseline_profile.SCHEMA_VERSION, "kind": baseline_profile.BASELINE_PROFILE_KIND}))
    evidence = timing_evidence(base, saved=saved)
    child = judge_prescription_document(document(base.fingerprint), base=base, evidence=evidence)
    publish_authored_candidate(child)
    cam = _FakeApplyCam()
    monkeypatch.setattr(baseline_record, "_utc_now", lambda: "2026-09-15T12:00:00Z")
    monkeypatch.setattr(baseline_apply, "_utc_now", lambda: "2026-09-15T12:00:00Z")
    opener = _opener()
    original_open = opener.open

    def open_and_apply(request, timeout=None):
        if request.full_url.endswith(wc.APPLY_PATH):
            payload = json.loads(request.data)
            result = asyncio.run(v2apply.apply_candidate(payload["expected_candidate_fingerprint"], camilla_factory=lambda: cam))
            opener.pages[wc.APPLY_PATH] = json.dumps(result)
        return original_open(request, timeout)

    opener.open = open_and_apply
    code, receipt = _run(["apply", child.fingerprint], opener, monkeypatch, capsys)
    assert code == 0 and receipt["subject"] == {"candidate_id": child.fingerprint}
    applied = baseline_profile.load_applied_baseline_profile_state()
    timing = applied["timing"]
    assert timing == (saved or {"delay_us": -37.5, "polarity": "inverted", "provenance": "measured", "measured": {
        "round_id": "r1", "take_id": "t2", "graph_fingerprint": "graph", "at": applied["applied_at"],
        "margin_db": .6, "residual_rms_db": .2, "repeat_spread_db": .1, "repeat_spread_us": 2, "repeat_count": 3}})
    filters = yaml.safe_load(Path(cam.path).read_text())["filters"]
    assert 1000 * (filters["as_tweeter_delay"]["parameters"]["delay"] - filters["as_woofer_delay"]["parameters"]["delay"]) == pytest.approx(timing["delay_us"])
    assert filters["as_tweeter_baseline_gain"]["parameters"]["inverted"] is True
    assert filters["as_woofer_baseline_gain"]["parameters"]["inverted"] is False


@pytest.mark.parametrize("payload,reason", [
    ({"status": "apply_failed", "issue": {"code": "apply_failed", "message": "Load failed."}}, "apply_failed"),
    ({"status": "blocked", "issue": {}, "issues": [{"code": "tweeter:required_highpass_missing", "message": "Declare the tweeter floor."}]}, "tweeter:required_highpass_missing"),
    ({"ok": False}, wc.REASON_NOT_APPLIED),
    ({"status": "needs_attention", "code": "declaration_update_failed", "apply": {"result": "success"},
      "issues": [{"code": "declaration_update_failed", "message": "Not recorded."}]}, "declaration_update_failed"),
])
def test_an_apply_that_answered_but_did_not_apply_is_a_refusal(
    payload, reason, monkeypatch, capsys
):
    """200 alone passes `apply_failed`; only 200 AND `applied` is right. A live graph whose record failed is no refusal."""
    opener = _opener(v2={"candidate": {"fingerprint": _FINGERPRINT}}, apply=json.dumps(payload))
    code, receipt = _run(
        ["apply", _FINGERPRINT],
        opener, monkeypatch, capsys,
    )

    graph_live = payload.get("status") == "needs_attention"
    exit_code = cli.EXIT_WRITE_FAILED if graph_live else cli.EXIT_REFUSED
    assert code == exit_code
    assert receipt["status"] == STATUS_BY_CODE[exit_code]
    assert receipt["reason"] == reason
    assert receipt["detail"]["refused_by"] == ("" if graph_live else "wizard")
    if reason != wc.REASON_NOT_APPLIED:
        issue = payload.get("issue") or payload["issues"][0]
        assert receipt["code"] == reason
        assert receipt["detail"]["error"]["error"] == issue["message"]


# --------------------------------------------------------------------------- #
# wait
# --------------------------------------------------------------------------- #


def test_an_apply_whose_answer_is_lost_is_not_a_wizard_refusal(
    monkeypatch, capsys
):
    """Nothing refused: the POST left and no answer came back (#3498)."""
    opener = _opener(
        v2={"candidate": {"fingerprint": _FINGERPRINT}},
        raises={wc.APPLY_PATH: _lost(0)},
    )
    code, receipt = _run(
        ["apply", _FINGERPRINT],
        opener, monkeypatch, capsys,
    )

    assert code == cli.EXIT_UNREADABLE
    assert receipt["status"] == STATUS_BY_CODE[cli.EXIT_UNREADABLE]
    assert receipt["reason"] == wc.REASON_ANSWER_LOST
    assert receipt["detail"]["refused_by"] == ""
    assert receipt["detail"]["http"] == 0


@pytest.mark.parametrize("argv", [["run"], ["trial", _FINGERPRINT], ["placed"], ["stop"], ["status"], ["wait"],
                                  ["presets"], ["open"], ["bank"]])
def test_retired_round_verbs_are_usage_errors(argv):
    """The run verbs moved to ``jts-tune plan|measure|wait`` with no alias (ADR-0460 §1)."""
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(argv)
    assert exc.value.code == 2


_CATALOG_ROW = {"round_id", "round_dir", "preset", "layout", "purposes", "banked_at", "result", "sets", "applied_identity"}


@pytest.mark.parametrize("argv,code,reason", [
    (["list", "--limit", "1"], cli.EXIT_OK, None),
    (["show", "r1"], cli.EXIT_OK, None),
    (["show", "<r1's bundle>"], cli.EXIT_OK, None),
    (["show", "absent"], cli.EXIT_UNREADABLE, "round_not_found"),
    (["show", "no-manifest"], cli.EXIT_REFUSED, "round_manifest_missing"),
])
def test_list_and_show_answer_through_the_shared_contract(tmp_path, monkeypatch, capsys, argv, code, reason):
    monkeypatch.setattr(bundles, "sessions_dir", lambda: tmp_path / "sessions")
    source = bank_measure_round(tmp_path / "live")
    session_dir = round_inputs(source).session_dir
    mark_state(session_dir, "applied")
    round_bank.bank_round(session_dir, campaign_root=tmp_path / "campaigns", state_path=source / "state.json")
    next(bank_measure_round(tmp_path / "campaigns", name="no-manifest").rglob("run_manifest.json")).unlink()
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    bundle = round_inputs(tmp_path / "campaigns" / "r1").session_dir

    assert cli.main([str(bundle) if arg == "<r1's bundle>" else arg for arg in argv]) == code
    printed = capsys.readouterr()
    answer = json.loads(printed.out)
    assert printed.err.count("\n") == 1
    if reason is not None:
        assert (answer["status"], answer["reason"]) == (STATUS_BY_CODE[code], reason)
        assert printed.err.startswith(f"{answer['status']} ({reason}): ")
    elif argv[0] == "list":
        assert (set(answer), answer["truncated"]) == ({*_ENVELOPE, "rounds", "truncated"}, True)
        assert [set(row) for row in answer["rounds"]] == [_CATALOG_ROW]
    else:
        selected = resolve_set(round_inputs(tmp_path / "campaigns" / "r1"))
        assert set(answer) == {*_ENVELOPE, *_CATALOG_ROW}
        assert answer["subject"] == {"round_id": "r1"}
        assert [take["take_id"] for group in answer["sets"] for take in group["takes"]] == list(selected.selected_ids)
