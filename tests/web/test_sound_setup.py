# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.output import topology_store as topology_mod

import asyncio
import functools
import io
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
import wave
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, contextmanager, nullcontext
from dataclasses import fields as dataclass_fields, replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call
from tests.active_speaker.rear.test_rear_preview import compare_evidence as compare_evidence
from tests.active_speaker.capture.test_program_admission import _profile_and_targets
from tests.volume.test_volume_floor_tone import FakePlayer

import numpy as np
import pytest

from jasper.active_speaker.plan.programs import programs_for_topology
from jasper.active_speaker.tune import applied as tune_applied
from jasper.active_speaker.declaration import commission_preset
from jasper.active_speaker.graph import output_route
from jasper.active_speaker.plan import speaker_inputs
from jasper.active_speaker.refusals import CrossoverV2Refused
from jasper.active_speaker.declaration.driver_targets import active_driver_targets
from jasper.active_speaker.declaration.draft import declared_driver_spacing_m, load_design_draft, save_design_draft
from jasper.active_speaker.declaration.draft_inputs import resolve_design_inputs
from jasper.active_speaker.declaration.commission_preset import CommissionPresetResolutionError
from jasper.active_speaker.declaration.layout import build_speaker_layout, layout_choices
from jasper.audio_measurement.geometry import rig as geometry_rig
from jasper.audio_measurement.program_analysis.model import MeasurementGeometry
from jasper.active_speaker.tune.apply import candidate as candidate_apply
from jasper.active_speaker.tune.apply.converge import PARK_SKIPPED, park_and_commit_topology
from jasper.active_speaker.tune.apply.select import safe_graph_for_current_topology
from jasper.active_speaker.graph.proof.flat import FLAT_PROGRAM_GRAPH_UNCONFIGURED
from jasper.output.dac import (
    APPLE_USB_C_DONGLE_ID,
    all_profiles as dac_all_profiles,
)
from jasper.platform.biquad import PeqFilter
from jasper.platform.systemd import make_http_server
from jasper.camilla import apply as dsp_apply
from jasper.camilla.client import CamillaController, CamillaUnavailable
from jasper.measurement_window import hold as measurement_hold
from jasper.camilla.apply import (
    CamillaConfigValidationResult,
    DspApplyError,
    DspApplyState,
    ValidationStatus,
    dsp_writer_lock,
    dsp_write_epoch,
    last_dsp_apply_state,
    record_dsp_apply_state,
)
from jasper.output.classify import (
    OutputCardFact,
    OutputHardwareState,
    classify_output_cards,
    write_state as write_output_hardware_state,
)
from jasper.active_speaker.graph.emit.flat import emit_sound_config, render_flat_cutover_config
from jasper.active_speaker.graph.proof.classify import classify_camilla_graph
from jasper.sound.profile import (
    ParametricBand,
    SimpleEq,
    SoundProfile,
    load_profile,
    loudness_compensation_db,
    load_profile_library,
    save_profile,
)
from jasper.active_speaker.tune.apply.preference_eq import (
    _config_without_id_header,
    reconcile_current_dsp,
)
from jasper.camilla.volume_floor import DEFAULT_VOLUME_FLOOR_DB
from jasper.sound.settings import SoundSettings, load_sound_settings
from jasper.volume.volume_carrier import CamillaCarrier
from jasper.volume.volume_coordinator import VolumeCoordinator
from jasper.volume.volume_curve import percent_to_db
from jasper.camilla.volume_owner import install_volume_owner
from jasper.platform.control_client import ControlError
from jasper.platform.json_fields import CodedFieldError
from jasper.volume.volume_persistence import VolumePersistence, configured_path
from jasper.web import (
    _common,
    nav,
    sound_active_speaker,
    sound_profile_apply,
    sound_setup,
    sound_speaker_setup,
    volume_floor_tone,
)

from tests.active_speaker_fixtures import (
    PASSIVE_ONLY_DAC_ID,
    PASSIVE_ONLY_DAC_LABEL,
    _full_range_mono,
    _full_range_stereo,
    register_passive_only_dac,
    epique_preset,
    mono_output_topology,
    rear_recipe_document,
)
from tests._async_wait import wait_until
from tests._hat_eeprom import write_hat_eeprom
from tests._log_events import event_field_maps, event_records, parse_event
from tests._web_test_helpers import (
    json_post_with_csrf,
    make_csrf_session,
)
from jasper.output.topology import (
    OutputTopology,
    OutputTopologyError,
)
from jasper.output.topology_store import new_topology_draft
from jasper.output.topology_store import (
    load_output_topology,
    load_output_topology_strict,
    output_topology_mutation,
    save_output_topology,
)
from tests.sound_camilla_fixtures import FakeCamilla
from tests.volume_coordinator_fixtures import (
    _FakeBackend,
    _FakeCamilla,
    _MinimalCamillaClient,
    _real_controller,
)
from tests.active_speaker.graph.test_runtime_contract import _active_baseline_yaml, _program_bake_yaml
from tests.output_topology_fixtures import (
    saved_group,
    saved_hardware,
    saved_layout,
    saved_topology,
)


class _RuntimeStep:
    ok = True
    live_applied = True
    error = None

    @staticmethod
    def to_dict():
        return {"ok": True, "live_applied": True}


class _RuntimeMutation:
    def __init__(self, committed_topology: OutputTopology) -> None:
        self.parked = _RuntimeStep()
        self.convergence = _RuntimeStep()
        self.committed_topology = committed_topology
        self.prior_config_path = "/tmp/prior.yml"


def _commit_topology_runtime(_topology, commit, **_kwargs):
    from jasper.active_speaker.tune.apply.converge import OUTPUTD_UNIT
    from jasper.platform.restart_broker import manage_units

    stopped = manage_units(
        OUTPUTD_UNIT,
        verb="stop",
        reason="output topology replace",
        no_block=False,
        timeout=15.0,
    )
    if not stopped.get("ok"):
        raise RuntimeError(str(stopped.get("error") or "could not stop outputd"))
    return _RuntimeMutation(commit())


@pytest.fixture(autouse=True)
def _no_privileged_unit_actions(monkeypatch, tmp_path: Path):
    def fake_manage_units(*units, **_kwargs):
        if units == ("jasper-outputd.service",):
            return {"ok": True}
        return {"ok": False, "error": "stubbed in tests"}

    monkeypatch.setattr(
        "jasper.platform.restart_broker.manage_units",
        fake_manage_units,
    )
    monkeypatch.setenv(
        "JASPER_OUTPUT_TOPOLOGY_PATH",
        str(tmp_path / "output_topology.json"),
    )
    monkeypatch.setattr(
        "jasper.active_speaker.tune.apply.converge.park_and_commit_topology",
        _commit_topology_runtime,
    )


def _event_record(caplog, event: str):
    (record,) = event_records(caplog, event)
    parsed = parse_event(record.getMessage())
    assert parsed is not None
    return record, parsed[1]


def _follower_post_status(base: str, path: str, session: dict) -> int:
    req = urllib.request.Request(
        base + path,
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-CSRF-Token": session["token"],
        },
    )
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(session["jar"]),
    )
    try:
        return opener.open(req).status
    except urllib.error.HTTPError as e:
        return e.code


def _follower_get_status(base: str, path: str, session: dict) -> int:
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(session["jar"]),
    )
    try:
        return opener.open(base + path).status
    except urllib.error.HTTPError as e:
        return e.code


def _room_config(peqs: list[PeqFilter] | None = None) -> str:
    return emit_sound_config(
        SoundProfile(enabled=False),
        room_peqs=peqs or [],
    )


def _preamp_gain(config_text: str) -> float:
    import yaml

    return yaml.safe_load(config_text)["filters"]["sound_preamp"]["parameters"]["gain"]


def _configure_passive_layout_for_eq(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    topology_path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))
    save_output_topology(saved_topology(saved_group("mono")), path=topology_path)


def _record_dsp_epoch(path: Path, op_id: str) -> None:
    record_dsp_apply_state(
        DspApplyState(
            schema_version=1,
            op_id=op_id,
            source="test",
            phase="done",
            result="success",
            started_at="2026-05-28T00:00:00Z",
            finished_at="2026-05-28T00:00:01Z",
            prior_config_path=None,
            candidate_config_path="/tmp/test.yml",
        ),
        state_path=path,
    )


_ROOM_PEQ = (PeqFilter(freq=80.0, q=4.0, gain=-3.0),)


def _eq_box(
    monkeypatch, tmp_path: Path, name: str = "sound_current.yml", *,
    peqs: tuple[PeqFilter, ...] = _ROOM_PEQ, layout: bool = True,
    epoch: str | None = None, fail_set: bool = False,
) -> tuple[Path, FakeCamilla]:
    """CamillaDSP running ``configs/<name>``, a room config; its state is under ``tmp_path``."""
    if layout:
        _configure_passive_layout_for_eq(monkeypatch, tmp_path)
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(tmp_path / "settings.json"))
    if epoch is not None:
        _record_dsp_epoch(tmp_path / "dsp.json", epoch)
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    (config_dir / name).write_text(_room_config(list(peqs)))
    return config_dir, FakeCamilla(str(config_dir / name), fail_set=fail_set)


class FakeCamillaWithoutLiveRaw:
    def __init__(self, current_path: str) -> None:
        self.current_path = current_path
        self.loaded_path: str | None = None
        self.set_calls: list[str] = []

    async def get_config_file_path(self, *, best_effort: bool = False) -> str:
        return self.loaded_path or self.current_path

    async def set_config_file_path(self, path: str, *, best_effort: bool = False) -> bool:
        self.set_calls.append(path)
        self.loaded_path = path
        return True


def _owned(camilla):
    """``camilla`` bound as `jasper.web` binds the real one (``volume_process``)."""
    install_volume_owner(CamillaCarrier(camilla=camilla).volume_owner)
    return camilla


@pytest.fixture
def floor_tone(tmp_path: Path, monkeypatch) -> volume_floor_tone.VolumeFloorToneSession:
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setenv("JASPER_VOLUME_FLOOR_TONE_DIR", str(tmp_path / "tones"))
    FakePlayer.install(monkeypatch)
    return volume_floor_tone.VolumeFloorToneSession()


async def _play(session, camilla, floor_db: float = -24.0) -> dict:
    return await session.start_or_update(
        {"volume_floor_db": floor_db}, camilla_factory=lambda: camilla, idle_hold=sound_setup.no_hold,
    )


def _writer_lock_held() -> Callable[[], bool | None]:
    """The reconciler's own probe of that lock (ADR-0213)."""
    return _real_controller(_MinimalCamillaClient(db=0.0)).graph_mutation_in_progress


class _WitnessCamilla(_FakeCamilla):
    def __init__(
        self, held: Callable[[], bool | None], *, breaks: str = "",
    ) -> None:
        super().__init__(db=-18.0)
        self.muted = True
        self._held = held
        self.breaks = breaks
        self.held_at_write: list[bool] = []
        self.unmute_entered = asyncio.Event()
        self.unmute_released = asyncio.Event()

    async def get_volume_and_mute(
        self, *, best_effort: bool = False,
    ) -> tuple[float, bool] | None:
        if self.breaks == "read":
            return None
        return await super().get_volume_and_mute(best_effort=best_effort)

    async def set_volume_db(self, db: float, *, best_effort: bool = False) -> bool:
        self.held_at_write.append(self._held())
        return await super().set_volume_db(db, best_effort=best_effort)

    async def set_main_mute(self, muted: bool, *, best_effort: bool = False) -> bool:
        self.held_at_write.append(self._held())
        if not muted and self.breaks.startswith("unmute"):
            if self.breaks == "unmute_slow":
                self.unmute_entered.set()
                await self.unmute_released.wait()
                return await super().set_main_mute(muted, best_effort=best_effort)
            if best_effort:
                return False
            raise CamillaUnavailable("camilla restarting")
        return await super().set_main_mute(muted, best_effort=best_effort)


def _household_fader(
    tmp_path: Path, monkeypatch,
) -> tuple[_MinimalCamillaClient, CamillaController, measurement_hold.MeasurementHold]:
    """A fader at the persisted 70%, on the DSP writer lock and a real jasper-control hold."""
    monkeypatch.setenv("JASPER_VOLUME_STATE_PATH", str(tmp_path / "volume.json"))
    monkeypatch.setattr(
        "jasper.local_sources.renderer.RendererClient", lambda **_: _FakeBackend(selected="idle"),
    )
    hold = measurement_hold.MeasurementHold()
    monkeypatch.setattr(
        "jasper.platform.control_client.get_measurement", lambda **_: hold.snapshot(),
    )
    VolumePersistence(configured_path()).save_listening_level(
        70, mark_user_change=True,
    )
    client = _MinimalCamillaClient(db=percent_to_db(70))
    return client, _real_controller(client), hold


_SOUND_MODULE = (
    Path(__file__).resolve().parents[2]
    / "deploy" / "assets" / "sound-profile" / "js" / "main.js"
)
_SOUND_HARNESS = Path(__file__).resolve().parents[1] / "js" / "sound_profile_harness.mjs"

_NODE = shutil.which("node")


@contextmanager
def sound_server(tmp_path: Path, *, mount: str = "/sound/eq/"):
    handler_cls = sound_setup._make_handler(
        profile_path=tmp_path / "sound_profile.json",
        library_path=tmp_path / "sound_profiles.json",
        config_dir=tmp_path / "configs",
    )
    handler_cls.mount = mount
    try:
        server = make_http_server(("127.0.0.1", 0), handler_cls)
    except PermissionError:
        pytest.skip("environment does not allow loopback test server bind")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class _ReadTrackingBytesIO(io.BytesIO):
    def __init__(self, initial_bytes: bytes) -> None:
        super().__init__(initial_bytes)
        self.read_calls: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.read_calls.append(size)
        return super().read(size)


def _drive_raw_sound_post(
    tmp_path: Path,
    *,
    path: str,
    content_length: int,
    body: bytes = b"must-not-be-read",
    idle_hold=sound_setup.no_hold,
    camilla_factory=lambda: None,
) -> tuple[bytes, list[int]]:
    handler_cls = sound_setup._make_handler(
        profile_path=tmp_path / "sound_profile.json",
        library_path=tmp_path / "sound_profiles.json",
        config_dir=tmp_path / "configs",
        camilla_factory=camilla_factory,
        idle_hold=idle_hold,
    )
    raw = (
        f"POST {path} HTTP/1.1\r\n".encode()
        + b"Host: jts.local\r\n"
        + f"Content-Length: {content_length}\r\n".encode()
        + b"\r\n"
        + body
    )
    rfile = _ReadTrackingBytesIO(raw)
    wfile = io.BytesIO()
    handler = handler_cls.__new__(handler_cls)
    handler.rfile = rfile
    handler.wfile = wfile
    handler.client_address = ("127.0.0.1", 0)
    handler.server = None
    handler.raw_requestline = rfile.readline()
    assert handler.parse_request() is True
    handler.protocol_version = "HTTP/1.1"
    handler.do_POST()
    return wfile.getvalue(), rfile.read_calls


def _get_json(tmp_path: Path, path: str) -> dict:
    handler_cls = sound_setup._make_handler(
        profile_path=tmp_path / "sound_profile.json",
        library_path=tmp_path / "sound_profiles.json",
        config_dir=tmp_path / "configs",
        camilla_factory=lambda: None,
    )
    handler_cls.mount = "/sound/eq/"
    handler = handler_cls.__new__(handler_cls)
    handler.rfile = io.BytesIO(f"GET {path} HTTP/1.1\r\nHost: jts.local\r\n\r\n".encode())
    handler.wfile = io.BytesIO()
    handler.client_address, handler.server = ("127.0.0.1", 0), None
    handler.raw_requestline = handler.rfile.readline()
    assert handler.parse_request()
    handler.do_GET()
    head, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
    assert b" 200 " in head.split(b"\r\n", 1)[0]
    assert b"Content-Type: application/json" in head
    return json.loads(body)


@pytest.mark.parametrize(
    ("route", "builder", "event"),
    [
        ("/output-topology", "_output_topology_payload", "sound.output_topology"),
        (
            "/active-speaker/tuning-handoff",
            "_active_speaker_tuning_handoff_payload",
            "sound.active_speaker_tuning_handoff",
        ),
    ],
)
def test_sound_route_builder_failure_answers_502_and_logs_one_error_event(
    tmp_path, monkeypatch, caplog, route, builder, event,
):
    error = OSError("payload builder failed")

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(sound_setup, builder, fail)
    caplog.set_level(logging.ERROR, logger=sound_setup.logger.name)
    with sound_server(tmp_path) as base:
        with pytest.raises(urllib.error.HTTPError) as failed:
            urllib.request.urlopen(f"{base}{route}")
        response = failed.value
        assert response.code == 502
        assert response.headers.get_content_type() == "application/json"
        payload = json.loads(response.read().decode("utf-8"))

    assert payload == {"error": str(error)}
    record, fields = _event_record(caplog, event)
    assert fields == {"result": "error"}
    assert record.levelno == logging.ERROR
    assert record.exc_info is not None
    assert record.exc_info[1] is error
    assert record.exc_info[2] is not None


@pytest.mark.parametrize(
    ("content_length", "expected_code"),
    [
        (-1, "negative_content_length"),
        (sound_setup.MAX_JSON_BYTES + 1, "body_too_large"),
    ],
)
def test_sound_post_rejects_invalid_body_length_before_read(
    tmp_path,
    monkeypatch,
    content_length,
    expected_code,
):
    monkeypatch.setattr(_common, "guard_mutating_request", lambda _handler: True)

    response, read_calls = _drive_raw_sound_post(
        tmp_path,
        path="/i2s-hat",
        content_length=content_length,
    )

    assert b" 400 " in response.split(b"\r\n", 1)[0]
    assert json.loads(response.split(b"\r\n\r\n", 1)[1])["code"] == expected_code
    assert read_calls == []


@pytest.mark.parametrize("path", [
    "/not-a-sound-route",
    # Retired active-speaker POST routes stay unregistered.
    "/active-speaker/crossover-preview",
    "/active-speaker/stop",
    "/active-speaker/channel-protection",
    "/active-speaker/stage-config",
    "/active-speaker/check-path-safety",
    "/active-speaker/load-startup-config",
    "/active-speaker/commission-load",
    "/active-speaker/commission-ramp-step",
    "/active-speaker/commission-ramp-ack",
    "/active-speaker/driver-measurement",
    "/active-speaker/summed-test",
    "/active-speaker/summed-test/level",
    "/active-speaker/summed-test/stop",
    "/active-speaker/summed-validation",
    "/active-speaker/seat-level/start",
    "/active-speaker/seat-level/stop",
])
def test_sound_post_unknown_route_precedes_csrf_and_body_read(tmp_path, monkeypatch, path):
    def fail_if_guarded(_handler):
        raise AssertionError("unknown route must return before the CSRF guard")

    monkeypatch.setattr(_common, "guard_mutating_request", fail_if_guarded)

    response, read_calls = _drive_raw_sound_post(
        tmp_path,
        path=path,
        content_length=-1,
    )

    assert b" 404 " in response.split(b"\r\n", 1)[0]
    assert read_calls == []


def test_sound_post_csrf_rejection_precedes_body_read(tmp_path, monkeypatch):
    guard_calls = []

    def reject(_handler):
        guard_calls.append("guard")
        return False

    monkeypatch.setattr(_common, "guard_mutating_request", reject)

    response, read_calls = _drive_raw_sound_post(
        tmp_path,
        path="/i2s-hat",
        content_length=-1,
    )

    assert b" 403 " in response.split(b"\r\n", 1)[0]
    assert guard_calls == ["guard"]
    assert read_calls == []

    monkeypatch.setattr(_common, "guard_mutating_request", lambda _handler: True)
    body = b'{"profile_id":1}'
    response, read_calls = _drive_raw_sound_post(
        tmp_path, path="/i2s-hat", content_length=len(body), body=body
    )
    assert b" 400 " in response.split(b"\r\n", 1)[0]
    assert read_calls == [len(body)]


# Content-DSP parts that the hardware pages must not render.
_EQ_ONLY_CHROME = ('id="tab-off"', 'id="tab-saved"', 'id="tab-draft"', 'id="plot"')


def _crossover_child_row() -> tuple[str, str]:
    row = nav.entry("/sound/speaker/crossover/")
    return row.path.removeprefix(row.parent), row.label


@pytest.mark.parametrize(
    ("page_mode", "title"),
    [("eq", "EQ"), ("speaker", "Speaker setup"), ("output", "Output")],
)
def test_index_html_renders_the_page_shell_for_its_mode(page_mode, title):
    html = sound_setup._index_html("csrf-token", page_mode=page_mode).decode()

    # The static module reads the token here and sends it as X-CSRF-Token.
    assert 'meta name="jts-csrf" content="csrf-token"' in html
    assert "/assets/app.css" in html
    assert "/assets/sound-profile/sound.css?v=" in html
    assert "<style>" not in html
    assert f'class="app-header__title">{title}' in html
    module = {"eq": "main", "speaker": "speaker", "output": "output"}[page_mode]
    assert f'<script type="module" src="/assets/sound-profile/js/{module}.js">' in html
    assert "<script>" not in html

    if page_mode == "eq":
        assert all(marker in html for marker in _EQ_ONLY_CHROME[:3])
        assert '<div class="segmented" role="group" aria-label="Sound source">' in html
        # The editor hides this wrapper: with an inner div, its bottom border would stay.
        assert '<div class="app-header__tabs" id="eq-tabs">' in html
    else:
        assert 'id="view-body"' in html
        assert not any(marker in html for marker in _EQ_ONLY_CHROME)
    assert 'id="seat-level-card"' not in html


@pytest.mark.parametrize(
    ("mount", "title"),
    [
        ("/sound/eq/", "EQ"),
        ("/sound/speaker/", "Speaker setup"),
        ("/sound/output/", "Output"),
    ],
)
def test_the_public_path_picks_the_page(tmp_path: Path, mount, title):
    with sound_server(tmp_path, mount=mount) as base:
        html = urllib.request.urlopen(base + "/", timeout=5).read().decode()

    assert f"<title>{title}</title>" in html
    assert f'class="app-header__title">{title}' in html


@pytest.mark.parametrize("manual,code", [
    ({"crossover_candidates": [{"between_roles": ["woofer", "tweeter"],
      "frequency_hz": 2500, "filter_type": "Butterworth", "slope_db_per_octave": 24}]}, "unsupported_filter_type"),
    ({"drivers": {}}, "field_not_list"),
    ({"drivers": [{"role": "woofer", "pad": {"kind": "direct_db", "attenuation_db": 1}}]}, "pad_attenuation_positive"),
    ({"drivers": [{"role": "woofer", "installation": []}]}, "field_not_object"),
    ({"drivers": [{"role": "woofer", "required_protection_filters": [{"kind": "highpass"}]}]}, "protection_filter_numbers_missing"),
    ({"drivers": [{"role": "woofer", "target_id": "unknown"}]}, "manual_target_unknown"),
])
def test_design_draft_save_carries_field_refusals(monkeypatch, tmp_path, manual, code):
    monkeypatch.setenv(
        "JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE",
        str(tmp_path / "active_speaker_design_draft.json"),
    )
    topology_path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))
    with output_topology_mutation(topology_path) as mutation:
        mutation.save(mono_output_topology(card_id=None))
    monkeypatch.setattr(_common, "guard_mutating_request", lambda handler: True)
    body = json.dumps({"manual_settings": manual}).encode()
    response, _ = _drive_raw_sound_post(
        tmp_path, path="/setup/details", content_length=len(body), body=body,
    )
    assert b" 400 " in response.split(b"\r\n", 1)[0]
    assert json.loads(response.split(b"\r\n\r\n", 1)[1])["code"] == code


@pytest.mark.parametrize("page_mode", ["eq", "speaker", "output"])
def test_a_bonded_follower_page_delegates_to_its_leader(monkeypatch, page_mode):
    """Content EQ, room correction and volume shaping belong to the leader while paired."""
    monkeypatch.setattr(sound_setup, "bonded_follower_active", lambda: True)
    leader_paths = []
    monkeypatch.setattr(
        sound_setup,
        "bonded_follower_leader_web_url",
        lambda path="/": leader_paths.append(path) or f"http://jts3.local{path}",
    )
    local = page_mode == "speaker"

    html = sound_setup._index_html(page_mode=page_mode).decode()

    assert leader_paths == [f"/sound/{page_mode}/"]
    assert f"http://jts3.local/sound/{page_mode}/" in html
    assert ('id="view-body"' in html) is local
    assert ("/assets/sound-profile/js/speaker.js" in html) is local
    assert not any(
        f"/assets/sound-profile/js/{module}.js" in html for module in ("main", "output")
    )
    assert ('href="/sound/speaker/">Open local speaker setup</a>' in html) is not local
    assert not any(
        marker in html for marker in (*_EQ_ONLY_CHROME, 'class="now-playing"')
    )
    assert _crossover_child_row()[1] + "</a>" not in html


def test_follower_block_set_is_content_dsp_only():
    """Crossover and commissioning endpoints are local driver work: never in the block set."""
    blocked = sound_setup._FOLLOWER_BLOCKED_CONTENT_DSP_POSTS
    assert blocked == frozenset({
        "/apply",
        "/live-draft",
        "/cardioid-compare",
        "/settings",
        "/volume-floor/audition",
        "/volume-floor/stop",
        "/profiles/save",
        "/profiles/rename",
        "/profiles/delete",
    })
    assert not any(path.startswith("/active-speaker/") for path in blocked)


def test_bonded_follower_allows_active_speaker_endpoints(monkeypatch, tmp_path: Path):
    """Local driver work stays with the DAC owner; only content-DSP POSTs go to the leader."""
    monkeypatch.setattr(sound_setup, "bonded_follower_active", lambda: True)
    with sound_server(tmp_path) as base:
        session = make_csrf_session(base, "/")
        assert _follower_post_status(base, "/settings", session) == 409
        assert _follower_get_status(base, "/setup", session) == 200
        active_status = _follower_post_status(base, "/setup/layout", session)
        assert active_status not in (404, 409), active_status


def test_i2s_hat_payload_offers_only_the_undetectable_hats(monkeypatch, tmp_path):
    """Detected HATs are reported, never offered as a choice (ADR-0234)."""

    intent = tmp_path / "i2s_hat.env"
    hat_dir = tmp_path / "hat"
    marker = tmp_path / "i2s-reboot"
    marker.touch()
    hardware = {"usb_data_role": {"board_topology": "shared_otg_port"}}
    monkeypatch.setattr(sound_active_speaker, "I2S_HAT_REBOOT_REQUIRED_PATH", str(marker))
    monkeypatch.setattr(sound_active_speaker, "_output_hardware_dict", lambda: hardware)

    payload = sound_active_speaker._i2s_hat_payload(intent_path=intent, hat_dir=hat_dir)

    detectable = {p.id for p in dac_all_profiles() if p.hat_products}
    offered = {entry["id"] for entry in payload["profiles"]}
    assert "innomaker_hifi_amp_pro" in offered
    assert not offered & detectable
    assert payload["desired_profile_id"] is None
    assert payload["detected_profile_id"] is None
    assert payload["detected_label"] == ""
    assert payload["restart_required"] is True
    assert payload["visibility"] == "visible"
    assert payload["available"] is True
    assert payload["shared_usb_data_port"] is True

    write_hat_eeprom(hat_dir, product="StudioDAC8x")
    detected = sound_active_speaker._i2s_hat_payload(intent_path=intent, hat_dir=hat_dir)

    assert detected["detected_profile_id"] == "hifiberry_dac8x_studio"
    assert detected["detected_label"] == next(
        p.label for p in dac_all_profiles() if p.id == "hifiberry_dac8x_studio"
    )
    assert "hifiberry_dac8x_studio" not in {e["id"] for e in detected["profiles"]}

    # A board the reconciler will not manage reports no detection either.
    hardware.clear()
    hardware["usb_data_role"] = {"board_topology": "unsupported"}
    unsupported = sound_active_speaker._i2s_hat_payload(intent_path=intent, hat_dir=hat_dir)
    assert unsupported["available"] is False
    assert unsupported["detected_profile_id"] is None
    assert unsupported["detected_label"] == ""


def test_i2s_hat_payload_surfaces_a_boot_config_collision(monkeypatch, tmp_path):
    intent = tmp_path / "i2s_hat.env"
    boot = tmp_path / "config.txt"
    boot.write_text("[all]\ndtoverlay=merus-amp\n", encoding="utf-8")
    sound_active_speaker.write_i2s_hat_intent("innomaker_hifi_amp_pro", intent)
    monkeypatch.setattr(
        sound_active_speaker, "_output_hardware_dict",
        lambda: {"usb_data_role": {"board_topology": "shared_otg_port"}},
    )

    payload = sound_active_speaker._i2s_hat_payload(
        intent_path=intent, boot_config_path=boot, hat_dir=tmp_path / "hat"
    )

    assert payload["desired_profile_id"] == "innomaker_hifi_amp_pro"
    assert len(payload["warnings"]) == 1
    assert isinstance(payload["warnings"][0], str)


def test_i2s_hat_save_reuses_start_only_reconcile_broker(monkeypatch):
    calls = []
    monkeypatch.setattr(
        sound_active_speaker,
        "_i2s_hat_payload",
        lambda: {"available": True, "reason": "", "restart_required": True,
                 "warnings": ["collision"]},
    )
    monkeypatch.setattr(
        sound_active_speaker,
        "write_i2s_hat_intent",
        lambda profile_id: calls.append(("write", profile_id)),
    )

    def manage(unit, **kwargs):
        calls.append((unit, kwargs))
        return {"ok": True}

    monkeypatch.setattr("jasper.platform.restart_broker.manage_units", manage)

    payload, result = sound_setup._save_i2s_hat_payload("innomaker_hifi_amp_pro")

    assert result == {"ok": True}
    assert payload["warnings"] == ["collision"]
    assert calls[0] == ("write", "innomaker_hifi_amp_pro")
    unit, options = calls[1]
    assert unit == "jasper-audio-hardware-reconcile.service"
    assert options["verb"] == "start"
    assert options["no_block"] is False
    assert options["timeout"] == 55.0

    def fail_apply(*_args, **_kwargs):
        raise OSError("broker unavailable")

    monkeypatch.setattr("jasper.platform.restart_broker.manage_units", fail_apply)
    refreshed, failed = sound_setup._save_i2s_hat_payload(None)
    assert refreshed["restart_required"] is True
    assert refreshed["warnings"] == ["collision"]
    assert failed == {"ok": False, "error": "broker unavailable"}


def _active_speaker_mono_topology_payload() -> dict:
    return saved_layout(
        saved_group("mono", "active_2_way"), hardware=saved_hardware(card_id="DAC8"))


def _passive_left_topology_payload() -> dict:
    return saved_layout(saved_group("left"))


_ACTIVE_SPEAKER_STATE_FILENAMES = {
    "JASPER_OUTPUT_TOPOLOGY_PATH": "output_topology.json",
    "JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE": "design_draft.json",
    "JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE": "baseline_profile.json",
    "JASPER_ACTIVE_SPEAKER_BASELINE_CONFIG_PATH": "active_speaker_baseline.yml",
}


def _set_active_speaker_state_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *extra_env_names: str,
) -> dict[str, Path]:
    env_names = (
        "JASPER_OUTPUT_TOPOLOGY_PATH",
        "JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE",
        *extra_env_names,
    )
    paths = {
        name: tmp_path / _ACTIVE_SPEAKER_STATE_FILENAMES[name]
        for name in env_names
    }
    for name, path in paths.items():
        monkeypatch.setenv(name, str(path))
    return paths


def _passive_stereo_with_sub_topology_payload(
    *,
    crossover_fc_hz: float | None = None,
) -> dict:
    corner = {} if crossover_fc_hz is None else {"crossover_fc_hz": crossover_fc_hz}
    return saved_layout(
        saved_group("left"), saved_group("right", first=1), saved_group("subwoofer", first=2, **corner),
        hardware=saved_hardware(card_id="DAC8"),
    )


def _sub_channel_from_saved(saved: dict) -> dict:
    for group in saved["output_topology"]["speaker_groups"]:
        if group.get("kind") == "subwoofer" or group.get("mode") == "subwoofer":
            return group["channels"][0]
    raise AssertionError("no subwoofer group in saved topology")


INNOMAKER_DEVICE_ID = "innomaker_hifi_amp_pro"


def _innomaker_topology_payload(
    *, active: bool, subwoofer: bool = False, hardware: dict | None = None,
) -> dict:
    if subwoofer:
        groups = [saved_group("mono"), saved_group("subwoofer", first=1)]
    elif active:
        groups = [saved_group("mono", "active_2_way")]
    else:
        groups = [saved_group("left"), saved_group("right", first=1)]
    return saved_layout(
        *groups, hardware=hardware or saved_hardware(INNOMAKER_DEVICE_ID, card_id="sndrpimerusamp"))


def _no_lane_topology_payload(*, active: bool, subwoofer: bool = False) -> dict:
    return _innomaker_topology_payload(active=active, subwoofer=subwoofer, hardware=saved_hardware(
        PASSIVE_ONLY_DAC_ID, device_label=PASSIVE_ONLY_DAC_LABEL,
        physical_output_count=2, card_id="benchpassive",
    ))


@pytest.mark.parametrize("output_index", [0, None])
def test_duplicate_dac_outputs_are_refused_and_unassigned_ones_save(tmp_path, output_index):
    topo_path = tmp_path / "output_topology.json"
    payload = _passive_left_topology_payload()
    payload["speaker_groups"].append(saved_group("right", physical_output_index=output_index))
    payload["routing"]["main_right_group_id"] = "right"

    if output_index is None:
        # A half-assigned layout is a supported stored state (#2145).
        saved = sound_active_speaker._save_output_topology_payload(payload)
        assert saved["output_topology"]["speaker_groups"][1]["channels"][0]["physical_output_index"] is None
        assert topo_path.exists()
        return
    with pytest.raises(OutputTopologyError):
        sound_active_speaker._save_output_topology_payload(payload)

    assert not topo_path.exists()


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param({"active": True}, id="active_2_way"),
        # A local subwoofer needs the active lane too.
        pytest.param({"active": False, "subwoofer": True}, id="local_sub"),
    ],
)
def test_a_roleful_layout_on_a_dac_without_an_active_lane_is_refused(
    monkeypatch, tmp_path: Path, caplog, shape,
):
    """Such a save looks clean, and then the speaker is silent with every daemon healthy."""
    register_passive_only_dac(monkeypatch)

    with pytest.raises(sound_active_speaker.OutputTopologyCapabilityBlocked) as refused:
        sound_active_speaker._save_output_topology_payload(_no_lane_topology_payload(**shape))

    assert refused.value.code == "dac_no_active_lane"
    _, fields = _event_record(caplog, "sound.output_topology_save")
    assert fields["result"] == "blocked"
    assert fields["reason"] == "dac_no_active_lane"
    assert fields["device_id"] == PASSIVE_ONLY_DAC_ID
    assert not (tmp_path / "output_topology.json").exists()


@pytest.mark.parametrize("subwoofer_supported, assigned", [(True, True), (True, False), (False, True)])
def test_layout_save_refuses_active_route_over_capacity(monkeypatch, tmp_path, caplog, subwoofer_supported, assigned):
    path = tmp_path / "output_topology.json"
    payload = _active_speaker_mono_topology_payload()
    payload["hardware"]["device_id"] = "hifiberry_dac8x"
    payload["hardware"]["physical_output_count"] = 8
    payload["speaker_groups"] = [
        saved_group("left", "active_3_way"), saved_group("right", "active_3_way", 3)]
    payload["routing"] = {"main_left_group_id": "left", "main_right_group_id": "right"}
    if not assigned:
        # A half-assigned layout can be stored (#2145), but it still needs a lane per channel.
        for channel in payload["speaker_groups"][1]["channels"]:
            channel["physical_output_index"] = None
    if not subwoofer_supported:
        sub_layout = _passive_stereo_with_sub_topology_payload()
        payload.update({key: sub_layout[key] for key in ("speaker_groups", "routing")})
    resolve = output_route.resolve_output_layout
    monkeypatch.setattr(output_route, "resolve_output_layout", lambda topology, **kwargs:
        replace(resolve(topology, **kwargs), transport_channel_count=4, subwoofer_supported=subwoofer_supported))
    with pytest.raises(sound_active_speaker.OutputTopologyCapabilityBlocked) as caught:
        sound_active_speaker._save_output_topology_payload(payload)
    _, refusal = _event_record(caplog, "sound.output_topology_save")
    assert caught.value.code == refusal["reason"]
    assert refusal["result"] == "blocked"
    assert refusal["reason"] == ("active_playback_route_too_narrow" if subwoofer_supported
                                 else "active_playback_subwoofer_not_supported")
    assert int(refusal["required_active_output_count"]) == (6 if subwoofer_supported else 3)
    assert int(refusal["transport_channel_count"]) == 4
    assert not path.exists()


def test_passive_layout_on_a_no_lane_dac_still_saves(monkeypatch, tmp_path: Path):
    register_passive_only_dac(monkeypatch)
    topo_path = tmp_path / "output_topology.json"

    saved = sound_active_speaker._save_output_topology_payload(
        _no_lane_topology_payload(active=False)
    )

    assert saved["output_topology"]["hardware"]["device_id"] == PASSIVE_ONLY_DAC_ID
    assert topo_path.exists()


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param({"active": True}, id="active_2_way"),
        pytest.param({"active": False, "subwoofer": True}, id="local_sub"),
    ],
)
def test_a_roleful_layout_on_the_innomaker_is_accepted_with_a_drivable_route(
    tmp_path: Path, shape,
):
    topo_path = tmp_path / "output_topology.json"

    saved = sound_active_speaker._save_output_topology_payload(
        _innomaker_topology_payload(**shape)
    )

    assert saved["output_topology"]["hardware"]["device_id"] == INNOMAKER_DEVICE_ID
    assert topo_path.exists()
    roleful = saved["output_topology"]["speaker_groups"][-1]
    assert roleful["mode"] == ("active_2_way" if shape["active"] else "subwoofer")


def test_topology_save_kicks_hardware_and_grouping_reconcile(
    monkeypatch,
    tmp_path: Path,
):
    """A save also revokes a stale grouping DAC bypass."""
    calls: list[dict] = []
    sentinel = {"ok": True, "action": "start"}
    grouping_env = tmp_path / "grouping-outputd.env"
    grouping_env.write_text("JASPER_OUTPUTD_DAC_CONTENT_LANE=1\n")
    grouping_complete = False

    def fake_manage_units(*units, **kwargs):
        nonlocal grouping_complete
        calls.append({"units": units, **kwargs})
        if units == ("jasper-outputd.service",):
            return {"ok": True}
        if units == ("jasper-grouping-reconcile.service",):
            assert not any(
                call["units"] == ("jasper-audio-hardware-reconcile.service",)
                for call in calls
            )
            grouping_env.write_text("JASPER_OUTPUTD_DAC_CONTENT_LANE=\n")
            grouping_complete = True
        if units == ("jasper-audio-hardware-reconcile.service",):
            assert grouping_complete is True
        return sentinel

    monkeypatch.setattr(
        "jasper.platform.restart_broker.manage_units", fake_manage_units
    )

    saved = sound_active_speaker._save_output_topology_payload(
        _innomaker_topology_payload(active=False)
    )

    assert calls[0]["units"] == ("jasper-outputd.service",)
    assert calls[0]["verb"] == "stop"
    assert calls[1]["units"] == ("jasper-grouping-reconcile.service",)
    assert calls[1]["verb"] == "start"
    assert calls[1]["reason"] == "output_topology_save"
    assert calls[2]["units"] == ("jasper-audio-hardware-reconcile.service",)
    assert calls[2]["verb"] == "start"
    # The save waits for the root reconciler, so that outputd agrees with the new topology.
    assert calls[1]["no_block"] is False
    assert grouping_env.read_text() == "JASPER_OUTPUTD_DAC_CONTENT_LANE=\n"
    assert saved["reconcile"] is sentinel


# A reconcile past its wait budget still works, so "needs attention" would be false (#3094).
RECONCILE_STILL_CONVERGING = {"ok": False, "converging": True}
RECONCILE_FAILED = {"ok": False, "error": "private backend detail"}


def _stub_reconcile(monkeypatch, result: dict) -> None:
    for owner in ("jasper.audio_hardware.output_topology_runtime", "jasper.web.sound_active_speaker"):
        monkeypatch.setattr(f"{owner}.trigger_reconcile", lambda **_kwargs: result)


@pytest.mark.parametrize(
    ("reconcile", "status"),
    [
        (RECONCILE_FAILED, "needs_attention"),
        (RECONCILE_STILL_CONVERGING, "converging"),
    ],
)
@pytest.mark.parametrize("mutation", ["save", "reset"])
def test_a_topology_mutation_reports_the_reconcile_verdict_without_leaking_it(
    monkeypatch, tmp_path: Path, mutation, reconcile, status,
):
    if mutation == "save":
        def mutate():
            return sound_active_speaker._save_output_topology_payload(
                _innomaker_topology_payload(active=False)
            )
    elif mutation == "reset":
        save_output_topology(new_topology_draft(name="Old intent"))
        monkeypatch.setattr(
            "jasper.active_speaker.declaration.reset.clear_active_speaker_setup_state",
            lambda: {"status": "cleared"},
        )
        def mutate():
            return sound_active_speaker._reset_output_topology_payload({})
    _stub_reconcile(monkeypatch, reconcile)

    verdict = mutate()[mutation]

    assert verdict["status"] == status
    assert "private backend detail" not in verdict["message"]


def test_topology_save_parks_before_replacing_saved_layout(
    monkeypatch, tmp_path: Path,
):
    path = tmp_path / "output_topology.json"
    original = new_topology_draft(name="Old layout")
    save_output_topology(original, path=path)
    seen: list[OutputTopology] = []

    def park_and_commit(topology, commit, **_kwargs):
        assert load_output_topology() == original
        seen.append(topology)
        return _RuntimeMutation(commit())

    monkeypatch.setattr(
        "jasper.active_speaker.tune.apply.converge.park_and_commit_topology",
        park_and_commit,
    )
    _stub_reconcile(monkeypatch, {"ok": True})

    saved = sound_active_speaker._save_output_topology_payload(
        _innomaker_topology_payload(active=False)
    )

    assert seen == [original]
    assert saved["output_topology"]["name"] != original.name


@pytest.mark.parametrize("applied, reconcile, loads, status", [
    (True, {"ok": True}, 1, "saved"),
    (False, {"ok": True}, 2, "needs_attention"),  # tried once more after the reconciler's pass
    (False, RECONCILE_STILL_CONVERGING, 1, "converging"),
])
def test_topology_resave_converges_without_parking(
        monkeypatch, tmp_path, caplog, applied, reconcile, loads, status):
    raw = _active_speaker_mono_topology_payload()
    save_output_topology(OutputTopology.from_mapping(raw))
    prior_path = str(tmp_path / "baseline.yml")
    Path(prior_path).write_text(_active_baseline_yaml("mono", 2))
    controller = Mock(spec=FakeCamilla)
    controller._graph_mutation_lock_path = tmp_path / "graph.lock"
    controller.get_config_file_path.return_value = prior_path
    controller.set_config_file_path.return_value = applied
    manage_units = Mock()
    monkeypatch.setattr("jasper.platform.restart_broker.manage_units", manage_units)
    monkeypatch.setattr("jasper.camilla.client.primary_controller", lambda: controller)
    monkeypatch.setattr(
        "jasper.active_speaker.tune.apply.converge.park_and_commit_topology",
        park_and_commit_topology,
    )
    _stub_reconcile(monkeypatch, reconcile)
    caplog.set_level(logging.INFO, logger=sound_active_speaker.logger.name)

    result = sound_active_speaker._save_output_topology_payload({"output_topology": raw})

    assert manage_units.mock_calls == []
    assert controller.mock_calls == [
        call.get_config_file_path(best_effort=True),
        call.set_config_file_path(prior_path, best_effort=True),
    ] * loads
    assert PARK_SKIPPED.to_dict() == {
        "ok": False, "decision": None, "live_applied": False, "error": None,
    }
    assert result["save"]["status"] == status
    assert result["runtime_convergence"]["ok"] is applied
    assert result["runtime_convergence"]["live_applied"] is applied
    assert result["runtime_convergence"]["decision"]["status"] == "preserve_current"
    assert load_output_topology() == OutputTopology.from_mapping(raw)
    _, fields = _event_record(caplog, "sound.output_topology_save")
    assert fields["parked"] == "false"
    assert fields["live_applied"] == str(applied).lower()


@pytest.mark.parametrize("before", [None, _full_range_stereo], ids=["first_save", "from_stereo"])
def test_a_normal_mono_save_ends_on_the_flat_graph_that_the_reconciler_writes(monkeypatch, tmp_path, before):
    """The flat file holds the old layout until the reconciler's pass, so the first load of a mono save is refused."""
    flat = render_flat_cutover_config(config_dir=tmp_path, topology=_full_range_stereo()).path
    if before is not None:
        save_output_topology(before())
    camilla = FakeCamilla(str(flat) if before is not None else "")
    camilla._graph_mutation_lock_path = tmp_path / "graph.lock"
    outputd_stops: list[str] = []

    def reconcile(**_kwargs):
        render_flat_cutover_config(config_dir=tmp_path, topology=load_output_topology())
        return {"ok": True}

    monkeypatch.setattr(
        "jasper.platform.restart_broker.manage_units",
        lambda unit, **kwargs: outputd_stops.append(f"{kwargs['verb']} {unit}") or {"ok": True})
    monkeypatch.setattr("jasper.camilla.client.primary_controller", lambda: camilla)
    monkeypatch.setitem(safe_graph_for_current_topology.__kwdefaults__, "flat_config_path", flat)
    monkeypatch.setattr("jasper.active_speaker.tune.apply.converge.compose_selected_flat_graph",
                        lambda decision, **_kwargs: decision)
    monkeypatch.setattr("jasper.active_speaker.tune.apply.converge.park_and_commit_topology", park_and_commit_topology)
    monkeypatch.setattr(sound_active_speaker, "trigger_reconcile", reconcile)

    saved = sound_active_speaker._save_output_topology_payload({"output_topology": _full_range_mono().to_dict()})

    assert saved["save"]["status"] == "saved"
    assert len(camilla.active_raw_values) == 1  # the park before the commit
    assert camilla.set_calls == [str(flat)]
    assert classify_camilla_graph(topology=_full_range_mono(), text=flat.read_text()).allowed
    assert outputd_stops == ["stop jasper-outputd.service"]


def test_topology_save_does_not_restore_old_graph_for_a_post_write_read_failure(
    monkeypatch,
    tmp_path: Path,
) -> None:
    path = tmp_path / "output_topology.json"
    save_output_topology(new_topology_draft(name="Old layout"), path)
    real_snapshot = topology_mod.load_output_topology_snapshot
    snapshot_reads = 0
    events: list[str] = []

    def one_snapshot_only(snapshot_path=None):
        nonlocal snapshot_reads
        snapshot_reads += 1
        if snapshot_reads > 1:
            raise OSError("post-publication read failed")
        return real_snapshot(snapshot_path)

    def park_and_commit(_topology, commit, **_kwargs):
        events.append("park")
        committed = commit()
        events.append("converge-new-graph")
        return _RuntimeMutation(committed)

    monkeypatch.setattr(
        topology_mod,
        "load_output_topology_snapshot",
        one_snapshot_only,
    )
    monkeypatch.setattr(
        "jasper.active_speaker.tune.apply.converge.park_and_commit_topology",
        park_and_commit,
    )
    _stub_reconcile(monkeypatch, {"ok": True})
    monkeypatch.setattr(
        sound_active_speaker,
        "_output_topology_payload",
        lambda: {"output_topology": {"status": "valid"}},
    )

    sound_active_speaker._save_output_topology_payload(
        _innomaker_topology_payload(active=False)
    )

    assert snapshot_reads == 1
    assert events == ["park", "converge-new-graph"]
    monkeypatch.setattr(topology_mod, "load_output_topology_snapshot", real_snapshot)
    assert load_output_topology(path).name != "Old layout"


def test_topology_save_refuses_invalid_input_before_parking(monkeypatch):
    monkeypatch.setattr(
        "jasper.active_speaker.tune.apply.converge.park_and_commit_topology",
        lambda *_args, **_kwargs: pytest.fail("invalid input must not park audio"),
    )

    with pytest.raises(OutputTopologyError):
        sound_active_speaker._save_output_topology_payload({"name": "not a topology"})


@pytest.mark.parametrize(
    ("posted_fc_hz", "blocker"),
    [
        (110, None),
        (None, None),
        # Out of range is a blocker, never a silent clamp.
        (999, "subwoofer_crossover_out_of_range"),
    ],
)
def test_subwoofer_crossover_fc_round_trips_through_topology_save(posted_fc_hz, blocker):
    saved = sound_active_speaker._save_output_topology_payload(
        _passive_stereo_with_sub_topology_payload(crossover_fc_hz=posted_fc_hz)
    )
    channel = _sub_channel_from_saved(saved)
    codes = {
        issue["code"]
        for issue in saved["output_topology"]["evaluation"]["blockers"]
    }

    assert channel.get("crossover_fc_hz") == posted_fc_hz
    assert ("crossover_fc_hz" in channel) is (posted_fc_hz is not None)
    assert (blocker in codes) if blocker else "subwoofer_crossover_out_of_range" not in codes

    # From disk, not the in-memory echo.
    sub_group = next(
        group
        for group in load_output_topology().speaker_groups
        if group.mode == "subwoofer"
    )
    assert sub_group.channels[0].crossover_fc_hz == posted_fc_hz


def _record_dac8x() -> None:
    write_output_hardware_state(
        OutputHardwareState(
            profile_id="hifiberry_dac8x",
            profile_label="HiFiBerry DAC8x",
            status="ready",
            physical_output_count=8,
            selected_card_id="sndrpihifiberry",
            selected_pcm="hw:CARD=sndrpihifiberry,DEV=0",
            child_devices=(
                OutputCardFact(card_id="sndrpihifiberry", device_id="hifiberry_dac8x"),
            ),
        ),
        os.environ["JASPER_OUTPUT_HARDWARE_STATE_PATH"],
    )


def test_output_topology_payload_does_not_take_mutation_lock(monkeypatch):
    monkeypatch.setattr(
        sound_active_speaker,
        "output_topology_mutation",
        lambda: pytest.fail("read-only payload must not take the mutation lock"),
    )

    assert sound_setup._output_topology_payload()["output_topology"]["status"] == "draft"


def test_output_topology_payload_serializes_with_populated_hardware_state():
    """A populated output-hardware state file must not 502 the route."""
    card = OutputCardFact(
        card_id="A",
        pcm="hw:A,0",
        device_id=APPLE_USB_C_DONGLE_ID,
        label="Apple USB-C dongle",
        has_playback=True,
    )
    write_output_hardware_state(classify_output_cards([card]))

    envelope = sound_setup._output_topology_payload()

    # The same serialization as ``_send_json``.
    json.dumps(envelope)
    hardware = envelope["output_hardware"]
    assert isinstance(hardware, dict)
    assert hardware["status"] == "ready"


@pytest.mark.parametrize("cardioid", [False, True])
@pytest.mark.parametrize("spacing", [{}, {"driver_spacing_mm": None}, {"driver_spacing_mm": 200}])
def test_driver_spacing_draft_save_reaches_geometry(monkeypatch, tmp_path, spacing, cardioid):
    paths = _set_active_speaker_state_paths(monkeypatch, tmp_path)
    topology = mono_output_topology(card_id=None)
    if cardioid:
        group, = topology.speaker_groups
        rear = replace(group.channels[0], output_variant="rear", physical_output_index=2)
        topology = replace(topology, speaker_groups=(replace(group, channels=(*group.channels, rear)),))
    monkeypatch.setattr(sound_active_speaker, "load_output_topology", lambda: topology)
    saved = save_design_draft(topology, manual_settings={
        "drivers": [{"role": "woofer", "target_id": "mono:woofer", "model": "Test woofer"}], **spacing})
    loaded = load_design_draft(topology=topology, path=paths["JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE"])
    expected = spacing.get("driver_spacing_mm")
    geometry = MeasurementGeometry(driver_spacing_m=declared_driver_spacing_m(loaded) or 0.0, mic_distance_m=1.0)
    assert geometry.parallax_us() == pytest.approx(57.7 if expected else 0.0, abs=0.05)
    for reader in (saved["manual_settings"], loaded["manual_settings"],
                   resolve_design_inputs(topology, loaded["manual_settings"], None)):
        assert reader["driver_spacing_mm"] == expected


def _declared_candidate_box(
    monkeypatch,
    tmp_path: Path,
    *,
    slope_db_per_octave: int | None = 24,
    operator_inputs: dict | None = None,
) -> list[int]:
    from tests.active_speaker.declaration.test_driver_safety import _manual_settings

    topology = mono_output_topology(card_id=None)
    _set_active_speaker_state_paths(monkeypatch, tmp_path)

    save_output_topology(topology)
    monkeypatch.setattr(sound_active_speaker, "load_output_topology", lambda: topology)
    monkeypatch.setattr(candidate_apply, "load_output_topology", lambda: topology)
    candidate = {
        "between_roles": ["woofer", "tweeter"],
        "frequency_hz": 5500,
        "filter_type": "Linkwitz-Riley",
        "confidence": "medium",
    }
    if slope_db_per_octave is not None:
        candidate["slope_db_per_octave"] = slope_db_per_octave
    manual = _manual_settings()
    manual["crossover_candidates"] = [candidate]

    fsync_calls: list[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: fsync_calls.append(fd))
    saved = save_design_draft(topology, manual_settings=manual, operator_inputs=operator_inputs or {})
    assert fsync_calls == []  # no fsync in an ordinary wizard save
    assert saved["driver_safety_profile"]["issues"] == []
    return fsync_calls


def _geometry(fc_hz: float, slope_db_per_octave: int):
    from jasper.active_speaker.declaration.crossover import CrossoverGeometry

    return CrossoverGeometry(
        fc_hz=fc_hz,
        filter_type="Linkwitz-Riley",
        slope_db_per_octave=slope_db_per_octave,
    )


def test_measured_fc_saves_the_declaration_and_leaves_the_loop_open(
    monkeypatch, tmp_path: Path,
) -> None:
    _declared_candidate_box(
        monkeypatch, tmp_path, operator_inputs={"notes": "keep this"}
    )

    saved = candidate_apply.apply_measured_crossover_geometry(
        between_roles=("woofer", "tweeter"),
        configured=_geometry(5500, 24),
        selected=_geometry(5750, 24),
    )

    assert saved["revision"] == 2
    assert saved["operator_inputs"]["notes"] == "keep this"
    # The machine's own write must not lock the loop. The gates read from disk, so reload too.
    profile = saved["driver_safety_profile"]
    assert saved["driver_safety_profile"]["issues"] == []
    reloaded = load_design_draft(topology=sound_active_speaker.load_output_topology())
    assert reloaded["driver_safety_profile"] == profile


@pytest.mark.parametrize(
    ("selected_fc_hz", "selected_slope"),
    [
        pytest.param(5750, 24, id="frequency_only"),
        # Same corner, other slope: still a write.
        pytest.param(5500, 48, id="slope_only"),
        pytest.param(6000, 48, id="frequency_and_slope"),
    ],
)
def test_apply_measured_crossover_geometry_writes_the_measured_declaration(
    monkeypatch, tmp_path: Path, selected_fc_hz, selected_slope,
) -> None:
    fsync_calls = _declared_candidate_box(monkeypatch, tmp_path)

    saved = candidate_apply.apply_measured_crossover_geometry(
        between_roles=("woofer", "tweeter"),
        configured=_geometry(5500, 24),
        selected=_geometry(selected_fc_hz, selected_slope),
    )

    candidate = saved["manual_settings"]["crossover_candidates"][0]
    assert candidate["frequency_hz"] == selected_fc_hz
    assert candidate["slope_db_per_octave"] == selected_slope
    assert len(fsync_calls) == 2  # file + directory (#2292)


@pytest.mark.parametrize(
    "declared_slope",
    [
        # All three declared fields must match, not only ``frequency_hz``.
        pytest.param(24, id="declared_slope_moved"),
        # No slope: the writer refuses, it does not fill in the caller's guess.
        pytest.param(None, id="declared_slope_absent"),
    ],
)
def test_apply_measured_crossover_geometry_refuses_an_unreconcilable_declaration(
    monkeypatch, tmp_path: Path, declared_slope,
) -> None:
    _declared_candidate_box(
        monkeypatch, tmp_path, slope_db_per_octave=declared_slope
    )

    with pytest.raises(
        ValueError, match="Sound changed since this measurement; review afresh"
    ):
        candidate_apply.apply_measured_crossover_geometry(
            between_roles=("woofer", "tweeter"),
            configured=_geometry(5500, 48),
            selected=_geometry(5500, 24),
        )


def test_sound_output_topology_save_validates_and_persists_complete_contract(tmp_path: Path):
    path = tmp_path / "output_topology.json"
    sound_active_speaker._save_output_topology_payload(
        {"output_topology": _passive_left_topology_payload()}
    )
    payload = sound_setup._output_topology_payload()
    topology = payload["output_topology"]
    saved = json.loads(path.read_text(encoding="utf-8"))

    assert topology["status"] == "valid"
    assert topology["evaluation"]["assigned_output_count"] == 1
    assert topology["safety"]["sound_tests_allowed"] is False
    assert saved["status"] == "valid"
    assert saved["speaker_groups"][0]["channels"][0]["human_output_label"] == (
        "DAC output 1"
    )


def test_sound_output_topology_get_route_serves_the_draft(tmp_path: Path):
    _record_dac8x()
    with sound_server(tmp_path) as base:
        payload = json.loads(urllib.request.urlopen(f"{base}/output-topology").read())
    assert payload["output_topology"]["status"] == "draft"


def test_reset_after_a_normal_save_clears_the_layout(monkeypatch):
    monkeypatch.setattr(
        "jasper.active_speaker.declaration.reset.clear_active_speaker_setup_state",
        lambda: {"status": "cleared", "removed": []},
    )

    sound_active_speaker._save_output_topology_payload(
        _innomaker_topology_payload(active=False)
    )
    reset = sound_active_speaker._reset_output_topology_payload({})

    assert reset["saved"] is True
    assert reset["output_topology"]["speaker_groups"] == []


def test_without_an_output_device_the_page_opens_with_the_words_that_refuse_a_layout():
    opened = sound_speaker_setup.load_setup_view()
    assert (opened["stage"], [row["code"] for row in opened["issues"]]) == ("layout", ["output_device_missing"])
    with pytest.raises(OutputTopologyError) as refused:
        sound_speaker_setup.preview_layout(opened["layout"]["choices"])
    assert str(refused.value) == opened["issues"][0]["message"]
    _record_dac8x()
    opened = sound_speaker_setup.load_setup_view()
    assert opened["issues"] == []
    assert sound_speaker_setup.preview_layout(opened["layout"]["choices"])["topology"]["speaker_groups"]


@pytest.mark.parametrize("mode,tuned,severity", [
    ("active_2_way", False, "blocker"), ("full_range_passive", True, "blocker"), ("full_range_passive", False, "warning"),
])
def test_another_dac_than_the_one_of_the_layout_is_the_first_step(monkeypatch, mode, tuned, severity):
    hardware = {"device_id": "apple_usb_c_dongle", "device_label": "Old DAC", "physical_output_count": 2}
    save_output_topology(OutputTopology.from_mapping({**mono_output_topology(mode=mode).to_dict(), "hardware": hardware}))
    monkeypatch.setattr("jasper.active_speaker.tune.applied.applied_layers",
                        lambda profile: dict.fromkeys(("speaker", "rear", "bass", "room"), tuned))
    monkeypatch.setattr(sound_speaker_setup.setup_steps, "load_commissioning_view", Mock(side_effect=CodedFieldError("x")))
    assert "reset" not in [issue["card"] for issue in sound_speaker_setup.load_setup_view()["issues"]]
    _record_dac8x()
    step = sound_speaker_setup.load_setup_view()["issues"][0]
    assert (step["severity"], step["code"], step["card"]) == (severity, "output_device_changed", "reset")
    with pytest.raises(OutputTopologyError) as refused:
        sound_speaker_setup.preview_layout({"layout": "stereo", "crossover": "active"})
    assert all(name in str(refused.value) for name in ("Old DAC", "HiFiBerry DAC8x"))


@pytest.mark.parametrize("path", ["/setup/save-layout", "/setup/reset"])
def test_a_layout_file_that_cannot_be_read_is_replaced_from_the_page(monkeypatch, tmp_path: Path, path):
    """Audio always stops first: nothing says what the old layout plays."""
    from jasper.active_speaker.run import state as run_state

    layout = _full_range_stereo().to_dict()
    (tmp_path / "output_topology.json").write_text("{not json")
    _record_dac8x()
    monkeypatch.setattr(run_state, "STATE_PATH", tmp_path / "v2_state.json")
    replaced = []

    def park_and_commit(_topology, commit, *, replacement=None, **_kwargs):
        replaced.append(replacement)
        return _RuntimeMutation(commit())

    monkeypatch.setattr("jasper.active_speaker.tune.apply.converge.park_and_commit_topology", park_and_commit)
    _stub_reconcile(monkeypatch, {"ok": True})

    with sound_server(tmp_path) as base:
        opened = sound_speaker_setup.load_setup_view()
        answer = json.loads(json_post_with_csrf(base, path, {"output_topology": layout}).read())

    assert (opened["stage"], [row["code"] for row in opened["issues"]]) == ("layout", ["output_topology_unreadable"])
    assert answer["setup"]["issues"] == []
    assert replaced == [None]
    groups = load_output_topology_strict().speaker_groups
    assert len(groups) == (len(layout["speaker_groups"]) if path == "/setup/save-layout" else 0)
    assert answer["setup"]["stage"] == ("tune" if groups else "layout")


#: The artifacts ``clear_active_speaker_setup_state`` unlinks that an env var redirects.
_RESET_UNLINKED_STATE_ENVS = (
    "JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE",
    "JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE",
)


def _stale_setup_state(
    monkeypatch, tmp_path: Path, *, outputd_ok: bool,
) -> tuple[list[Path], list[str]]:
    """Stale setup state on disk, and the ordered log one reset writes into."""
    from jasper.active_speaker.declaration.reset import clear_active_speaker_setup_state

    paths = _set_active_speaker_state_paths(
        monkeypatch,
        tmp_path,
        *_RESET_UNLINKED_STATE_ENVS,
    )
    rig = tmp_path / "measurement_geometry.json"
    monkeypatch.setattr(geometry_rig, "DEFAULT_PATH", str(rig))
    written = [*(paths[name] for name in _RESET_UNLINKED_STATE_ENVS), rig]
    for path in written:
        path.write_text('{"stale": true}\n', encoding="utf-8")

    events: list[str] = []

    def stop_outputd(*_units, **_kwargs):
        events.append("outputd-stop")
        return {"ok": outputd_ok}

    def clear_and_record():
        events.append("clear")
        return clear_active_speaker_setup_state()

    monkeypatch.setattr("jasper.platform.restart_broker.manage_units", stop_outputd)
    monkeypatch.setattr(
        "jasper.active_speaker.declaration.reset.clear_active_speaker_setup_state",
        clear_and_record,
    )
    _stub_reconcile(monkeypatch, {"ok": True})
    return written, events


def test_reset_stops_audio_before_it_unlinks_setup_state(monkeypatch, tmp_path: Path):
    """The other order would leave a graph playing with no record of what it is."""
    paths, events = _stale_setup_state(monkeypatch, tmp_path, outputd_ok=True)

    payload = sound_active_speaker._reset_output_topology_payload({})

    assert events == ["outputd-stop", "clear"]
    assert payload["reset"]["status"] == "reset"
    assert [path for path in paths if path.exists()] == []


def test_reset_unlinks_nothing_when_the_audio_stop_fails(monkeypatch, tmp_path: Path):
    paths, events = _stale_setup_state(monkeypatch, tmp_path, outputd_ok=False)

    with pytest.raises(RuntimeError):
        sound_active_speaker._reset_output_topology_payload({})

    assert events == ["outputd-stop"]
    assert all(path.exists() for path in paths)


def test_active_speaker_baseline_http_route_is_exposed(
    monkeypatch,
    tmp_path: Path,
):
    _set_active_speaker_state_paths(
        monkeypatch,
        tmp_path,
        "JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE",
        "JASPER_ACTIVE_SPEAKER_BASELINE_CONFIG_PATH",
    )
    monkeypatch.setenv("JASPER_AUDIO_DAC_ID", "hifiberry_dac8x")
    with sound_server(tmp_path) as base:
        profile_resp = urllib.request.urlopen(
            f"{base}/active-speaker/baseline-profile"
        )
        profile_payload = json.loads(profile_resp.read().decode("utf-8"))

        assert profile_payload["kind"] == "jts_active_speaker_baseline_profile_candidate"


BASELINE_CONFIG_PATH = "/var/lib/camilladsp/configs/active_speaker_baseline.yml"


def _stub_baseline_apply(monkeypatch, *, applied_profile: bool = True):
    apply_calls: list[dict] = []
    mux_commands: list[str] = []

    async def fake_apply_candidate(candidate=None, **kwargs):
        apply_calls.append(kwargs)
        applied = {
            "status": "applied",
            "apply": {"result": "success", "active_config_path": BASELINE_CONFIG_PATH},
            "issues": [],
        }
        if applied_profile:
            applied["profile"] = {
                "status": "applied",
                "config": {
                    "path": BASELINE_CONFIG_PATH,
                    "basename": "active_speaker_baseline.yml",
                },
                "issues": [],
            }
        return applied

    async def fake_mux_command(command: str) -> dict:
        mux_commands.append(command)
        return {
            "mode": "auto",
            "selected_source": None,
            "active_source": "airplay",
            "test_source": None,
        }

    monkeypatch.setattr(
        "jasper.active_speaker.tune.apply.candidate.apply_candidate",
        fake_apply_candidate,
    )
    monkeypatch.setattr(
        sound_active_speaker, "mux_socket_command", fake_mux_command
    )
    monkeypatch.setattr(sound_active_speaker, "trigger_reconcile", lambda **kw: {"ok": True})
    return apply_calls, mux_commands


@pytest.mark.parametrize("route_ready", [True, False])
async def test_active_speaker_baseline_apply_converges_route_before_source_auto(monkeypatch, route_ready):
    apply_calls, mux_commands = _stub_baseline_apply(
        monkeypatch, applied_profile=False
    )
    def reconcile(**kwargs):
        assert len(apply_calls) == 1
        assert mux_commands == []
        return {"ok": route_ready}
    monkeypatch.setattr(sound_active_speaker, "trigger_reconcile", reconcile)

    payload = await sound_active_speaker._active_speaker_baseline_profile_apply_payload(
        camilla_factory=lambda: FakeCamilla("/tmp/prior.yml"),
    )

    assert payload["reconcile"]["ok"] is route_ready
    assert mux_commands == (["AUTO"] if route_ready else [])
    assert payload["status"] == ("applied" if route_ready else "needs_attention")
    if route_ready:
        assert payload["source_selection_restore"]["state"]["mode"] == "auto"
    else:
        assert payload["issues"][-1]["code"] == "output_route_not_ready"


async def test_setup_apply_refuses_an_invalid_graph_before_any_load(monkeypatch, tmp_path):
    from jasper.active_speaker.tune.base import candidate_from_design_draft
    from jasper.active_speaker.tune.apply import candidate as candidate_apply
    from tests.web.test_measurement_endpoints import _FakeApplyCam, _seed_baseline_apply_environment

    topology, _ = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    monkeypatch.setattr("jasper.sound.settings.saved_sound_layers", lambda: ([], 0.0))
    events: list[str] = []

    def invalid(path):
        events.append("validated")
        return CamillaConfigValidationResult(ValidationStatus.INVALID_CONFIG, str(path))

    class RecordingCam(_FakeApplyCam):
        async def set_config_file_path(self, path, *, best_effort=False):
            events.append("loaded")
            return await super().set_config_file_path(path, best_effort=best_effort)

        async def set_active_config_raw(self, text, *, best_effort=False):
            events.append("loaded")
            return True

    monkeypatch.setattr(candidate_apply, "validate_camilla_config", invalid)
    cam = RecordingCam()
    candidate = candidate_from_design_draft(topology, load_design_draft(topology=topology))

    with pytest.raises(CrossoverV2Refused) as refused:
        await sound_active_speaker._active_speaker_baseline_profile_apply_payload(
            candidate=candidate, camilla_factory=lambda: cam,
        )

    assert refused.value.code == "baseline_config_validation_failed"
    assert events == ["validated"]
    assert cam.path is None


@pytest.fixture(scope="module")
def sound_harness_out() -> dict:
    if _NODE is None:
        pytest.skip("node not on PATH")
    proc = subprocess.run(
        [_NODE, str(_SOUND_HARNESS), str(_SOUND_MODULE)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_sound_module_replays_latest_tab_intent_after_apply_finishes(
    sound_harness_out,
):
    assert sound_harness_out["applyProfileIds"] == ["stock:flat"]
    assert sound_harness_out["liveDraftRequests"] == 1
    assert sound_harness_out["liveDraftEpoch"] == "apply-1"
    assert sound_harness_out["liveTabMarked"] is True


@pytest.mark.parametrize("scenario", [
    "blockedEqCarrierIsThePageState", "splitPageModesRenderAndBootOnlyOwnedSurfaces",
    "eqSliderDragSendsNoLiveAudioUntilRelease", "volumeFloorRequiresExplicitSaveButAuditionsDraft",
])
def test_the_sound_module_passes_its_harness_scenario(sound_harness_out, scenario):
    assert {scenario: True} in sound_harness_out["results"]


def test_state_payload_contains_stock_curves_and_profiles(tmp_path: Path):
    payload = sound_setup._state_payload(
        SoundProfile(curve_id="harman"),
        library_path=tmp_path / "sound_profiles.json",
        include_library=True,
    )

    assert [curve["id"] for curve in payload["curves"]] == ["flat", "harman", "bk"]
    assert [entry["id"] for entry in payload["profile_library"][:3]] == [
        "stock:flat",
        "stock:harman",
        "stock:bk",
    ]
    assert payload["profile"]["curve_id"] == "harman"
    assert "components" not in payload  # single-line graph: no per-band overlay data
    assert payload["limits"]["max_parametric_bands"] == 8
    # The page's Width slider bounds HP/LP with this.
    assert payload["limits"]["cut_max_q"] == 1.4
    # The page's reset button reads this, so it must come from the one backend owner.
    assert payload["limits"]["volume_floor_default_db"] == DEFAULT_VOLUME_FLOOR_DB
    assert payload["headroom_db"] > 0


def test_state_filter_count_signals_effective_eq_for_initial_view():
    # 0 opens the page on Off, more than 0 opens it on Saved.
    assert sound_setup._state_payload(SoundProfile())["filter_count"] == 0
    assert sound_setup._state_payload(
        SoundProfile(enabled=False, curve_id="harman")
    )["filter_count"] == 0
    assert sound_setup._state_payload(
        SoundProfile(curve_id="harman")
    )["filter_count"] > 0
    assert sound_setup._state_payload(
        SoundProfile(simple_eq=SimpleEq(bass_db=3.0))
    )["filter_count"] > 0
    # Cuts alone have no headroom, which is why the signal is filter_count.
    cuts_only = sound_setup._state_payload(SoundProfile(simple_eq=SimpleEq(mid_db=-3.0)))
    assert cuts_only["headroom_db"] == 0
    assert cuts_only["filter_count"] > 0


@pytest.mark.parametrize(
    "config_name, layout, expected",
    [
        ("foreign.yml", True, {"status": "blocked", "reason_code": "unknown_config"}),
        ("sound_current.yml", True, {"status": "ok"}),
        (
            "sound_current.yml",
            False,
            {"status": "blocked", "reason_code": FLAT_PROGRAM_GRAPH_UNCONFIGURED},
        ),
    ],
)
def test_state_reports_whether_the_loaded_graph_can_host_eq(
    tmp_path: Path, monkeypatch, config_name: str, layout: bool, expected: dict,
):
    """The EQ page shows the refusal when it opens, not at save time."""
    config_dir, fake = _eq_box(
        monkeypatch, tmp_path, config_name, peqs=(), layout=layout,
    )
    if config_name == "foreign.yml":
        (config_dir / config_name).write_text("devices: {}\n")
    monkeypatch.setattr("jasper.camilla.client.primary_controller", lambda: fake)

    with sound_server(tmp_path) as base:
        payload = json.loads(
            urllib.request.urlopen(f"{base}/state").read().decode("utf-8")
        )

    carrier = payload["eq_carrier"]
    assert {k: carrier[k] for k in expected} == expected
    if carrier["status"] == "blocked":
        assert carrier["message"]


@pytest.mark.parametrize("failure", ["no_loaded_path", "controller_unreachable"])
def test_state_falls_open_when_camilla_cannot_be_read(
    tmp_path: Path, monkeypatch, failure: str,
):
    """The POST is the fail-closed gate; an unreachable CamillaDSP must not blank the editor."""

    class _Unreachable:
        async def get_config_file_path(self, *, best_effort: bool = False):
            if failure == "controller_unreachable":
                raise RuntimeError("CamillaDSP websocket is not answering")
            return None

    monkeypatch.setattr("jasper.camilla.client.primary_controller", _Unreachable)

    with sound_server(tmp_path) as base:
        with urllib.request.urlopen(f"{base}/state") as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode("utf-8"))

    assert payload["eq_carrier"] == {"status": "unknown"}


@pytest.mark.parametrize("mount", ["/sound/speaker/", "/sound/output/"])
def test_state_skips_the_carrier_probe_off_the_eq_page(
    tmp_path: Path, monkeypatch, mount,
):
    """The probe recomposes the loaded graph; only the EQ page pays for it."""
    # A reachable controller and a loaded config: only the page can stop the probe.
    _, fake = _eq_box(monkeypatch, tmp_path, peqs=())
    monkeypatch.setattr("jasper.camilla.client.primary_controller", lambda: fake)

    def _must_not_probe(*_args, **_kwargs):
        raise AssertionError("a hardware page must not probe the loaded graph")

    monkeypatch.setattr(
        "jasper.active_speaker.tune.apply.carrier.eq_block_for_loaded_config", _must_not_probe,
    )

    with sound_server(tmp_path, mount=mount) as base:
        with urllib.request.urlopen(f"{base}/state") as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode("utf-8"))

    assert payload["eq_carrier"] == {"status": "unknown"}


async def test_apply_profile_preserves_active_room_peqs(tmp_path: Path, monkeypatch):
    config_dir, fake = _eq_box(monkeypatch, tmp_path, "sound_current.yml")
    profile_path = tmp_path / "sound_profile.json"

    payload = await sound_setup._apply_profile(
        SoundProfile(curve_id="bk", simple_eq=SimpleEq(treble_db=1.5)),
        profile_path=profile_path,
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    assert fake.loaded_path is not None
    generated = Path(fake.loaded_path).read_text()
    assert Path(fake.loaded_path).name == "sound_current.yml"
    assert "room_peq_1:" in generated
    assert "sound_curve_bass:" in generated
    assert payload["preserved_room_peqs"] == 1
    assert payload["dsp_write_epoch"] == payload["last_dsp_apply"]["op_id"]
    assert load_profile(profile_path).curve_id == "bk"


async def test_reconcile_current_dsp_reemits_saved_profile_without_restamping(
    tmp_path: Path, monkeypatch,
):
    config_dir, fake = _eq_box(monkeypatch, tmp_path)
    profile_path = tmp_path / "sound_profile.json"
    save_profile(
        SoundProfile(
            simple_eq=SimpleEq(bass_db=6.0),
            updated_at="2020-01-01T00:00:00+00:00",
        ),
        profile_path,
    )

    payload = await reconcile_current_dsp(
        profile_path=profile_path,
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    assert payload["status"] == "reconciled"
    assert Path(fake.loaded_path).name == "sound_current.yml"
    generated = Path(fake.loaded_path).read_text()
    assert "room_peq_1:" in generated
    assert "sound_simple_bass:" in generated
    assert "id=reconcile-current-dsp" in generated
    assert load_profile(profile_path).updated_at == "2020-01-01T00:00:00+00:00"


async def test_reconcile_current_dsp_skips_unknown_config(
    tmp_path: Path, monkeypatch, caplog,
):
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(tmp_path / "settings.json"))
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    current = tmp_path / "custom.yml"
    current.write_text("# handmade\n")
    fake = FakeCamilla(str(current))
    caplog.set_level(logging.INFO, logger="jasper.active_speaker.tune.apply.preference_eq")

    payload = await reconcile_current_dsp(
        profile_path=tmp_path / "sound_profile.json",
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    assert payload["status"] == "skipped"
    assert payload["reason"] == "unknown_config"
    assert fake.loaded_path is None
    assert not (tmp_path / "dsp.json").exists()
    _, fields = _event_record(caplog, "sound.reconcile_current_dsp")
    assert fields["result"] == "skipped"
    assert fields["reason"] == "unknown_config"


async def test_reconcile_current_dsp_logs_unchanged_config(
    tmp_path: Path, monkeypatch, caplog,
):
    # A wizard save stamps sound_current.yml with a ``time.time_ns()`` id, not the reconcile id.
    # With a reconcile id in the file, the raw bytes would match by accident.
    config_dir, fake = _eq_box(monkeypatch, tmp_path, peqs=())
    profile = SoundProfile(simple_eq=SimpleEq(bass_db=2.0))
    current = config_dir / "sound_current.yml"
    profile_path = tmp_path / "sound_profile.json"
    save_profile(profile, profile_path)
    await reconcile_current_dsp(
        profile_path=profile_path,
        config_dir=config_dir,
        camilla_factory=lambda: fake,
        force=True,
    )
    current.write_text(
        re.sub(
            r"id=reconcile-current-dsp",
            "id=1717000000000000001",
            current.read_text(),
            count=1,
        )
    )
    fake.loaded_path = None
    assert "id=1717000000000000001" in current.read_text()
    assert "id=reconcile-current-dsp" not in current.read_text()
    caplog.set_level(logging.INFO, logger="jasper.active_speaker.tune.apply.preference_eq")

    payload = await reconcile_current_dsp(
        profile_path=profile_path,
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    assert payload["status"] == "unchanged"
    assert fake.loaded_path is None
    # The old id is still there: reconcile did not write the file again.
    assert "id=1717000000000000001" in current.read_text()
    assert _event_record(caplog, "sound.reconcile_current_dsp")[1]["result"] == (
        "unchanged"
    )


def test_config_id_header_strip_only_touches_the_header_line():
    # Only the header id is cosmetic. An ``(id=...)`` anywhere else, such as in a device
    # name, is a real change and must never read as "unchanged".
    header_ts = (
        "---\n"
        "# Auto-generated JTS DSP config (id=1717000000000000001).\n"
        'devices:\n  device: "hw:CARD=x (id=realA)"\n'
    )
    header_reconcile = (
        "---\n"
        "# Auto-generated JTS DSP config (id=reconcile-current-dsp).\n"
        'devices:\n  device: "hw:CARD=x (id=realA)"\n'
    )
    assert _config_without_id_header(header_ts) == _config_without_id_header(
        header_reconcile
    )
    assert "# Auto-generated JTS DSP config.\n" in _config_without_id_header(header_ts)

    assert '(id=realA)' in _config_without_id_header(header_ts)

    device_a = header_reconcile
    device_b = header_reconcile.replace("(id=realA)", "(id=realB)")
    assert _config_without_id_header(device_a) != _config_without_id_header(device_b)


@pytest.mark.parametrize("match_loudness", [False, True])
async def test_apply_profile_trims_the_output_only_when_match_loudness_is_on(
    tmp_path: Path, monkeypatch, match_loudness,
):
    """The preamp filter's presence must never depend on a value; it is inert at 0 dB."""
    config_dir, fake = _eq_box(monkeypatch, tmp_path, "sound_current.yml", peqs=())
    (tmp_path / "settings.json").write_text(json.dumps({"match_loudness": match_loudness}))

    payload = await sound_setup._apply_profile(
        SoundProfile(simple_eq=SimpleEq(bass_db=6.0)),
        profile_path=tmp_path / "sound_profile.json",
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    generated = Path(fake.loaded_path).read_text()
    assert "sound_simple_bass:" in generated
    assert "  sound_preamp:" in generated
    assert (payload["output_trim_db"] > 0) is match_loudness
    assert (_preamp_gain(generated) == 0.0) is not match_loudness


async def test_apply_settings_reapplies_with_trim_without_restamping_profile(
    tmp_path: Path, monkeypatch
):
    config_dir, fake = _eq_box(monkeypatch, tmp_path, "sound_current.yml", peqs=())
    settings_path = tmp_path / "settings.json"
    profile_path = tmp_path / "sound_profile.json"
    # An applied profile with a boost, stamped at a fixed time.
    save_profile(
        SoundProfile(
            simple_eq=SimpleEq(bass_db=6.0), updated_at="2020-01-01T00:00:00+00:00"
        ),
        profile_path,
    )

    payload = await sound_setup._apply_settings(
        SoundSettings(match_loudness=True, volume_floor_db=-24.0),
        profile_path=profile_path,
        library_path=tmp_path / "lib.json",
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    generated = Path(fake.loaded_path).read_text()
    assert "sound_preamp:" in generated
    assert payload["output_trim_db"] > 0
    assert "warning" not in payload
    assert load_sound_settings(settings_path).match_loudness is True
    assert load_sound_settings(settings_path).volume_floor_db == -24.0
    assert load_profile(profile_path).updated_at == "2020-01-01T00:00:00+00:00"


async def test_apply_settings_merges_only_recognized_posted_fields(
    tmp_path: Path, monkeypatch,
):
    config_dir, fake = _eq_box(
        monkeypatch, tmp_path, "sound_current.yml", peqs=(), layout=False,
    )
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps({
            "headroom_trim_db": 4.0,
            "match_loudness": False,
            "volume_floor_db": -36.0,
        })
    )

    payload = await sound_setup._apply_settings(
        {"match_loudness": True, "not_a_sound_setting": "discard me"},
        profile_path=tmp_path / "sound_profile.json",
        library_path=tmp_path / "lib.json",
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    merged = load_sound_settings(settings_path)
    assert merged == SoundSettings(
        headroom_trim_db=4.0,
        match_loudness=True,
        volume_floor_db=-36.0,
    )
    assert payload["sound_settings"] == merged.to_dict()
    assert "not_a_sound_setting" not in json.loads(settings_path.read_text())


def test_concurrent_split_page_settings_merge_and_live_state_converge(
    tmp_path: Path, monkeypatch,
) -> None:
    settings_path = tmp_path / "sound_settings.json"
    profile_path = tmp_path / "sound_profile.json"
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(settings_path))
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    profile = SoundProfile(simple_eq=SimpleEq(bass_db=6.0))
    save_profile(profile, profile_path)

    start = threading.Barrier(3)
    attempted = [threading.Event(), threading.Event()]
    reemit_entered = threading.Event()
    allow_reemit = threading.Event()
    call_lock = threading.Lock()
    save_snapshots = []
    emitted = []
    reconciled_floors = []
    worker_context = threading.local()

    real_save = sound_profile_apply.save_sound_settings

    def recording_save(settings):
        real_save(settings)
        with call_lock:
            save_snapshots.append(settings.to_dict())

    async def fake_reemit(_profile, **kwargs):
        with call_lock:
            call_index = len(emitted)
            emitted.append({
                "worker": worker_context.index,
                "trim": kwargs["output_trim_db"],
                "settings": load_sound_settings().to_dict(),
            })
        if call_index == 0:
            reemit_entered.set()
            assert allow_reemit.wait(timeout=2.0)
        state = DspApplyState(
            schema_version=1,
            op_id=f"settings-{call_index}",
            source="sound_settings",
            phase="done",
            result="success",
            started_at="2026-08-04T00:00:00Z",
            finished_at="2026-08-04T00:00:01Z",
            prior_config_path=None,
            candidate_config_path=str(config_dir / f"settings-{call_index}.yml"),
            room_peq_count=0,
        )
        return state, config_dir / f"settings-{call_index}.yml", _profile

    async def fake_reconcile(**_kwargs):
        with call_lock:
            reconciled_floors.append(load_sound_settings().volume_floor_db)
        return True

    monkeypatch.setattr(sound_profile_apply, "save_sound_settings", recording_save)
    monkeypatch.setattr(sound_profile_apply, "_load_profile_config", fake_reemit)
    monkeypatch.setattr(
        sound_profile_apply,
        "_reconcile_volume_curve_after_settings",
        fake_reconcile,
    )

    patches = (
        {"match_loudness": True},
        {"headroom_trim_db": 6.0, "volume_floor_db": -30.0},
    )

    def worker(index: int):
        start.wait(timeout=2.0)
        attempted[index].set()
        worker_context.index = index
        response = asyncio.run(
            sound_setup._apply_settings(
                patches[index],
                profile_path=profile_path,
                config_dir=config_dir,
                camilla_factory=lambda: None,
            )
        )
        return index, response

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(worker, index) for index in range(2)]
        start.wait(timeout=2.0)
        assert attempted[0].wait(timeout=1.0)
        assert attempted[1].wait(timeout=1.0)
        assert reemit_entered.wait(timeout=1.0)
        assert len(save_snapshots) == 1
        allow_reemit.set()
        responses = dict(future.result(timeout=3.0) for future in futures)

    merged = load_sound_settings()
    assert merged == SoundSettings(
        headroom_trim_db=6.0,
        match_loudness=True,
        volume_floor_db=-30.0,
    )
    assert len(save_snapshots) == 2
    assert emitted[-1]["settings"] == merged.to_dict()
    assert emitted[-1]["trim"] == sound_profile_apply._output_trim(profile, merged)
    assert reconciled_floors == [-30.0]
    assert responses[emitted[-1]["worker"]]["sound_settings"] == merged.to_dict()


@pytest.mark.parametrize("first_operation", ("profile", "settings"))
def test_concurrent_profile_and_settings_apply_converge_in_both_orders(
    first_operation: str,
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings_path = tmp_path / "sound_settings.json"
    profile_path = tmp_path / "sound_profile.json"
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(settings_path))
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))

    initial_profile = SoundProfile(
        curve_id="flat",
        simple_eq=SimpleEq(bass_db=1.0),
        updated_at="2026-08-01T00:00:00+00:00",
    )
    requested_profile = SoundProfile(
        curve_id="bk",
        simple_eq=SimpleEq(bass_db=6.0, treble_db=1.5),
    )
    initial_settings = SoundSettings(
        headroom_trim_db=1.0,
        match_loudness=False,
        volume_floor_db=-48.0,
    )
    requested_settings = SoundSettings(
        headroom_trim_db=5.0,
        match_loudness=True,
        volume_floor_db=-30.0,
    )
    save_profile(initial_profile, profile_path)
    sound_profile_apply.save_sound_settings(initial_settings)

    first_inside_emit = threading.Barrier(2)
    release_first_emit = threading.Event()
    second_boundary_attempted = threading.Event()
    second_entered_emit = threading.Event()
    record_lock = threading.Lock()
    entered_sources = []
    live_emits = []
    reconciled_floors = []
    settings_reads = []
    worker_role = threading.local()

    class ObservedSoundStateLock:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._owner: int | None = None

        def __enter__(self):
            if getattr(worker_role, "value", None) == "second":
                second_boundary_attempted.set()
            self._lock.acquire()
            self._owner = threading.get_ident()
            return self

        def __exit__(self, _exc_type, _exc, _tb) -> None:
            self._owner = None
            self._lock.release()

        def owned_by_current_thread(self) -> bool:
            return self._owner == threading.get_ident()

    observed_state_lock = ObservedSoundStateLock()
    monkeypatch.setattr(
        sound_profile_apply,
        "_sound_state_write_lock",
        observed_state_lock,
    )
    real_load_sound_settings = sound_profile_apply.load_sound_settings

    def observed_load_sound_settings(*args, **kwargs):
        if getattr(worker_role, "value", None) in {"first", "second"}:
            with record_lock:
                settings_reads.append(observed_state_lock.owned_by_current_thread())
        return real_load_sound_settings(*args, **kwargs)

    monkeypatch.setattr(
        sound_profile_apply,
        "load_sound_settings",
        observed_load_sound_settings,
    )

    async def fake_emit(profile, **kwargs):
        source = kwargs["source"]
        with record_lock:
            call_index = len(entered_sources)
            entered_sources.append(source)
        if call_index == 0:
            first_inside_emit.wait(timeout=2.0)
            assert release_first_emit.wait(timeout=2.0)
        else:
            second_entered_emit.set()

        state = DspApplyState(
            schema_version=1,
            op_id=f"{source}-{call_index}",
            source=source,
            phase="done",
            result="success",
            started_at="2026-08-04T00:00:00Z",
            finished_at="2026-08-04T00:00:01Z",
            prior_config_path=None,
            candidate_config_path=str(config_dir / f"{source}-{call_index}.yml"),
            room_peq_count=0,
        )
        if kwargs["persist_profile"]:
            save_profile(profile, profile_path)
        with record_lock:
            live_emits.append({
                "source": source,
                "profile": profile.to_dict(),
                "settings": load_sound_settings().to_dict(),
                "trim": kwargs["output_trim_db"],
                "epoch": state.op_id,
            })
        return state, Path(state.candidate_config_path), profile

    async def fake_reconcile(**_kwargs):
        reconciled_floors.append(load_sound_settings().volume_floor_db)
        return True

    monkeypatch.setattr(sound_profile_apply, "_load_profile_config", fake_emit)
    monkeypatch.setattr(
        sound_profile_apply,
        "_reconcile_volume_curve_after_settings",
        fake_reconcile,
    )

    def run(operation: str, role: str):
        worker_role.value = role
        if operation == "profile":
            return asyncio.run(
                sound_setup._apply_profile(
                    requested_profile,
                    profile_path=profile_path,
                    config_dir=config_dir,
                    camilla_factory=lambda: None,
                )
            )
        return asyncio.run(
            sound_setup._apply_settings(
                requested_settings.to_dict(),
                profile_path=profile_path,
                config_dir=config_dir,
                camilla_factory=lambda: None,
            )
        )

    second_operation = "settings" if first_operation == "profile" else "profile"
    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(run, first_operation, "first")
        first_inside_emit.wait(timeout=2.0)

        second_future = executor.submit(run, second_operation, "second")
        assert second_boundary_attempted.wait(timeout=1.0)
        # The second worker must wait at the shared lock, not in the DSP transaction.
        assert not second_entered_emit.wait(timeout=0.25)
        assert entered_sources == [
            "sound" if first_operation == "profile" else "sound_settings"
        ]
        release_first_emit.set()

        responses = {
            first_operation: first_future.result(timeout=3.0),
            second_operation: second_future.result(timeout=3.0),
        }

    final_profile = load_profile(profile_path)
    final_settings = load_sound_settings()
    assert final_profile.curve_id == requested_profile.curve_id
    assert final_profile.simple_eq == requested_profile.simple_eq
    assert final_settings == requested_settings
    assert len(live_emits) == 2
    assert live_emits[-1]["profile"] == final_profile.to_dict()
    assert live_emits[-1]["settings"] == final_settings.to_dict()
    assert live_emits[-1]["trim"] == sound_profile_apply._output_trim(
        final_profile,
        final_settings,
    )
    assert reconciled_floors == [requested_settings.volume_floor_db]
    assert settings_reads
    assert all(settings_reads)

    emits_by_operation = {
        "profile" if emit["source"] == "sound" else "settings": emit
        for emit in live_emits
    }
    for operation, response in responses.items():
        emit = emits_by_operation[operation]
        assert response["profile"] == emit["profile"]
        assert response["sound_settings"] == emit["settings"]
        assert response["output_trim_db"] == emit["trim"]
        assert response["dsp_write_epoch"] == emit["epoch"]
        assert response["last_dsp_apply"]["op_id"] == emit["epoch"]

    last_response = responses[second_operation]
    assert last_response["profile"] == final_profile.to_dict()
    assert last_response["sound_settings"] == final_settings.to_dict()
    assert last_response["dsp_write_epoch"] == live_emits[-1]["epoch"]
    assert last_response["last_dsp_apply"]["op_id"] == live_emits[-1]["epoch"]


async def test_audition_volume_floor_holds_updates_and_restores_on_stop(floor_tone):
    settings_path = Path(os.environ["JASPER_SOUND_SETTINGS_PATH"])
    fake = _owned(_FakeCamilla(db=-18.0))
    fake.muted = True

    payload = await _play(floor_tone, fake)

    assert payload == {
        "ok": True,
        "active": True,
        "continuous": True,
        "status": "started",
        "volume_floor_db": -24.0,
        "percent": 1,
        "db": round(percent_to_db(1, floor_db=-24.0), 3),
    }
    assert [player.returncode for player in FakePlayer.started] == [None]
    assert fake.events[0] == (
        "volume", pytest.approx(percent_to_db(1, floor_db=-24.0)),
    )
    assert fake.events[1] == ("mute", False)
    assert fake._db == pytest.approx(percent_to_db(1, floor_db=-24.0))
    assert fake.muted is False
    assert not settings_path.exists()

    payload = await _play(floor_tone, fake, -36.0)

    assert payload["status"] == "updated"
    assert payload["volume_floor_db"] == -36.0
    assert [player.returncode for player in FakePlayer.started] == [None]
    assert fake.events[-2:] == [
        ("volume", pytest.approx(percent_to_db(1, floor_db=-36.0))),
        ("mute", False),
    ]
    assert fake._db == pytest.approx(percent_to_db(1, floor_db=-36.0))
    assert fake.muted is False

    stop_payload = await floor_tone.stop(reason="stop")

    assert stop_payload == {
        "ok": True,
        "active": False,
        "status": "stopped",
        "reason": "stop",
        "volume_floor_db": -36.0,
    }
    assert FakePlayer.started[0].returncode is not None
    assert fake.events[-2:] == [("mute", True), ("volume", pytest.approx(-18.0))]
    assert fake._db == pytest.approx(-18.0)
    assert fake.muted is True
    assert not settings_path.exists()


async def test_audition_volume_floor_update_survives_a_withdrawn_owner(floor_tone):
    fake = _owned(_FakeCamilla(db=-18.0))

    await _play(floor_tone, fake)
    held_db = fake._db
    install_volume_owner(None)

    payload = await _play(floor_tone, fake, -36.0)

    assert payload["status"] == "updated"
    assert payload["volume_floor_db"] == -36.0
    assert fake._db == pytest.approx(held_db)
    assert FakePlayer.started[0].returncode is None
    await floor_tone.stop(reason="stop")


def _dominant_frequency_hz(samples: np.ndarray, sample_rate: int) -> float:
    window = np.hanning(len(samples))
    spectrum = np.fft.rfft(samples.astype(np.float64) * window)
    bins = np.fft.rfftfreq(len(samples), d=1.0 / sample_rate)
    peak = int(np.argmax(np.abs(spectrum)))
    return float(bins[peak])


def test_volume_floor_reference_tone_uses_low_mid_high_sequence(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("JASPER_VOLUME_FLOOR_TONE_DIR", str(tmp_path / "tones"))

    wav_path = volume_floor_tone._volume_floor_tone_wav_path()

    assert wav_path.name.startswith("volume_floor_reference_")
    with wave.open(str(wav_path), "rb") as wav:
        sample_rate = wav.getframerate()
        assert wav.getnchannels() == 1
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)

    segment_n = int(
        round(volume_floor_tone.VOLUME_FLOOR_TONE_SEGMENT_DURATION_S * sample_rate)
    )
    for index, expected in enumerate(volume_floor_tone.VOLUME_FLOOR_TONE_FREQS_HZ):
        segment = pcm[index * segment_n:(index + 1) * segment_n]
        assert _dominant_frequency_hz(segment, sample_rate) == pytest.approx(
            expected,
            abs=3.0,
        )
        steady = slice(sample_rate // 10, segment_n - sample_rate // 10)
        exact = (
            32767.0 * 10 ** (volume_floor_tone.VOLUME_FLOOR_TONE_SOURCE_DBFS / 20.0)
            * np.sin(2 * np.pi * expected * np.arange(segment_n) / sample_rate)
        )
        assert np.max(np.abs(segment[steady] - exact[steady])) <= 0.5 + 1e-6


async def test_volume_floor_stop_silences_the_tone_before_a_slow_update_ends(floor_tone):
    fake = _owned(_FakeCamilla(db=-18.0))
    fake.muted = True
    await _play(floor_tone, fake)
    update_entered, release_update = asyncio.Event(), asyncio.Event()
    write_fader = fake.set_volume_db

    async def slow_relevel(db: float, *, best_effort: bool = False) -> bool:
        del fake.set_volume_db
        update_entered.set()
        await release_update.wait()
        return await write_fader(db, best_effort=best_effort)

    fake.set_volume_db = slow_relevel
    update_task = asyncio.create_task(_play(floor_tone, fake, -36.0))
    await asyncio.wait_for(update_entered.wait(), timeout=1.0)

    stop_task = asyncio.create_task(floor_tone.stop(reason="stop"))
    await wait_until(lambda: FakePlayer.started[0].returncode is not None, timeout=5.0)
    assert stop_task.done() is False

    release_update.set()
    update_payload = await asyncio.wait_for(update_task, timeout=1.0)
    stop_payload = await asyncio.wait_for(stop_task, timeout=1.0)

    assert update_payload["active"] is False
    assert update_payload["status"] == "stale"
    assert stop_payload["status"] == "stopped"
    assert fake.events[-2:] == [("mute", True), ("volume", pytest.approx(-18.0))]
    assert fake._db == pytest.approx(-18.0)
    assert fake.muted is True


@pytest.mark.parametrize("ending", ["stop", "time_limit", "player_exits"])
async def test_floor_tone_moves_the_fader_only_under_the_dsp_writer_lock(
    floor_tone, monkeypatch, ending: str,
):
    """The lock that every reconciler probes covers each audition write, until the fader is back.
    The 10-minute limit ends a tone whose page vanished (ADR-0368)."""
    assert volume_floor_tone.VOLUME_FLOOR_TONE_MAX_DURATION_S == 600.0
    if ending == "time_limit":
        monkeypatch.setattr(volume_floor_tone, "VOLUME_FLOOR_TONE_MAX_DURATION_S", 1.0)
    held = _writer_lock_held()
    fake = _owned(_WitnessCamilla(held))

    await _play(floor_tone, fake)
    assert held() is True
    player = FakePlayer.started[0]
    if ending == "stop":
        await floor_tone.stop(reason="pagehide")
        assert held() is False
    elif ending == "player_exits":
        player.returncode = 1
    await wait_until(lambda: held() is False, timeout=5.0)

    assert player.returncode is not None
    assert (await floor_tone.stop(reason="stop"))["status"] == "idle"
    assert fake._db == pytest.approx(-18.0)
    assert fake.muted is True
    assert fake.held_at_write and all(fake.held_at_write)


@pytest.mark.parametrize(
    ("failure", "raised", "fader_moved"),
    [
        ("lock_directory_missing", RuntimeError, False),
        ("lock_held_by_a_dsp_writer", RuntimeError, False),
        ("camilla_unbuildable", ValueError, False),
        ("camilla_unreadable", RuntimeError, False),
        ("camilla_unavailable", RuntimeError, True),
        ("player_missing", RuntimeError, True),
        ("player_exits", RuntimeError, True),
    ],
)
async def test_a_floor_tone_that_cannot_start_leaves_fader_and_lock_as_found(
    floor_tone, tmp_path: Path, monkeypatch, caplog, failure: str,
    raised: type[BaseException], fader_moved: bool,
):
    """A start that cannot take the lock refuses before the fader moves. Any later failure
    releases the lock, after the restore if the fader moved (#3038)."""
    held = _writer_lock_held()
    fake = _owned(_WitnessCamilla(held, breaks={
        "camilla_unreadable": "read",
        "camilla_unavailable": "unmute",
    }.get(failure, "")))

    def unbuildable() -> _FakeCamilla:
        raise ValueError("camilla port is not a number")

    with monkeypatch.context() as broken:
        if failure == "lock_directory_missing":
            broken.setattr(
                dsp_apply, "CANONICAL_DSP_WRITER_LOCK_PATH",
                tmp_path / "absent" / ".dsp_apply.lock",
            )
        if failure == "player_missing":
            broken.setattr(
                volume_floor_tone, "popen_correction_play",
                Mock(side_effect=FileNotFoundError("aplay")),
            )
        if failure == "player_exits":
            broken.setattr(FakePlayer, "exits", 1)
        async with AsyncExitStack() as writer:
            if failure == "lock_held_by_a_dsp_writer":
                broken.setattr(
                    dsp_apply, "dsp_writer_lock",
                    functools.partial(dsp_writer_lock, timeout_s=0.05),
                )
                await writer.enter_async_context(dsp_writer_lock(source="test.swap"))
            start = floor_tone.start_or_update(
                {"volume_floor_db": -24.0},
                camilla_factory=(
                    unbuildable if failure == "camilla_unbuildable" else lambda: fake
                ),
                idle_hold=sound_setup.no_hold,
            )
            with pytest.raises(raised):
                await asyncio.wait_for(start, timeout=5.0)

    assert held() is False
    assert fake._db == pytest.approx(-18.0)
    assert fake.muted is True
    assert bool(fake.held_at_write) is fader_moved
    assert all(fake.held_at_write)
    assert len(FakePlayer.started) == (failure == "player_exits")
    assert not (tmp_path / "absent").exists()
    # The refusal reads like that of any other DSP writer.
    assert len(event_field_maps(
        caplog, "dsp.writer_lock", result="timeout", source="volume_floor_tone",
    )) == (failure == "lock_held_by_a_dsp_writer")

    fake.breaks = ""
    payload = await asyncio.wait_for(_play(floor_tone, fake), timeout=5.0)
    assert payload["status"] == "started"
    await floor_tone.stop(reason="stop")
    assert held() is False


@pytest.mark.parametrize("interruption", ["cancel", "stop"])
async def test_a_floor_tone_interrupted_while_it_waits_never_plays(
    floor_tone, interruption: str,
):
    """The lock that it wins too late must be released, with the fader never moved."""
    held = _writer_lock_held()
    fake = _owned(_WitnessCamilla(held))

    async with dsp_writer_lock(source="test.swap"):
        start = asyncio.create_task(_play(floor_tone, fake))
        await asyncio.sleep(0.1)
        await _interrupt(floor_tone, start, interruption)
    await _assert_never_played(start, interruption)

    assert held() is False
    assert fake.events == []


async def _interrupt(floor_tone, start: asyncio.Task, interruption: str) -> None:
    if interruption == "cancel":
        start.cancel()
    else:
        # At once: a start can wait 10 s for the lock.
        stopped = await asyncio.wait_for(floor_tone.stop(reason="pagehide"), timeout=0.5)
        assert stopped["status"] == "stopped"


async def _assert_never_played(start: asyncio.Task, interruption: str) -> None:
    if interruption == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(start, timeout=5.0)
    else:
        assert (await asyncio.wait_for(start, timeout=5.0))["status"] == "stopped"
    assert FakePlayer.started == []


@pytest.mark.parametrize("interruption", ["cancel", "stop"])
async def test_a_floor_tone_interrupted_after_the_fader_moved_restores_it(
    floor_tone, interruption: str,
):
    held = _writer_lock_held()
    fake = _owned(_WitnessCamilla(held, breaks="unmute_slow"))

    start = asyncio.create_task(_play(floor_tone, fake))
    await asyncio.wait_for(fake.unmute_entered.wait(), timeout=5.0)
    assert fake._db < -18.0
    await _interrupt(floor_tone, start, interruption)
    fake.unmute_released.set()
    await _assert_never_played(start, interruption)

    assert held() is False
    assert fake._db == pytest.approx(-18.0)
    assert fake.muted is True
    assert all(fake.held_at_write)
    payload = await asyncio.wait_for(_play(floor_tone, fake), timeout=5.0)
    assert payload["status"] == "started"
    await floor_tone.stop(reason="stop")
    assert held() is False


def test_the_floor_tone_outlives_the_request_that_starts_it(
    floor_tone, tmp_path: Path, monkeypatch,
):
    """Each request comes on its own thread, and one tone with one idle hold serves them all."""
    monkeypatch.setattr(_common, "guard_mutating_request", lambda handler: True)
    monkeypatch.setattr(sound_setup, "VOLUME_FLOOR_TONE_SESSION", floor_tone)
    fake = _owned(_FakeCamilla(db=-18.0))
    holds: list[str] = []

    def post(path: str, fields: dict) -> dict:
        body = json.dumps(fields).encode()
        response, _ = _drive_raw_sound_post(
            tmp_path, path=path, content_length=len(body), body=body,
            camilla_factory=lambda: fake,
            idle_hold=lambda label: holds.append(label) or nullcontext(),
        )
        return json.loads(response.split(b"\r\n\r\n", 1)[1])

    answers = [
        post("/volume-floor/audition", {"volume_floor_db": -24.0}),
        post("/volume-floor/audition", {"volume_floor_db": -36.0}),
        post("/volume-floor/stop", {"reason": "pagehide"}),
    ]

    assert [answer["status"] for answer in answers] == ["started", "updated", "stopped"]
    assert len(FakePlayer.started) == len(holds) == 1
    assert fake._db == pytest.approx(-18.0)


@pytest.mark.parametrize("reconciler", ["mux_observer", "floor_save"])
async def test_no_reconciler_corrects_the_floor_tone_up_but_each_repairs_it_after(
    floor_tone, tmp_path: Path, monkeypatch, reconciler: str,
):
    """jasper-mux's 1 Hz observer and the coordinator of a floor save both read the tone's
    floor as a deep quiet drift. See ADR-0368 and ADR-0455."""
    client, web, _hold = _household_fader(tmp_path, monkeypatch)
    household_db = client.db
    _owned(web)
    mux = VolumeCoordinator(
        camilla=_real_controller(client),
        persistence=VolumePersistence(configured_path()),
        backend=_FakeBackend(selected="idle"),
    )
    mux.load_persisted_level()

    async def reconcile() -> bool:
        if reconciler == "mux_observer":
            await mux.maybe_reconcile_camilla()
            return not mux.reconcile_deferred
        return await sound_profile_apply._reconcile_volume_curve_after_settings(
            camilla_factory=lambda: web,
        )

    await _play(floor_tone, web, -40.0)
    floor_db = client.db
    assert household_db - floor_db > 20.0

    assert await reconcile() is False
    assert client.db == pytest.approx(floor_db)

    await floor_tone.stop(reason="stop")
    assert client.db == pytest.approx(household_db)

    client.db = floor_db
    assert await reconcile() is True
    assert client.db == pytest.approx(household_db)


@pytest.mark.parametrize("hold_read", ["held", "unreachable"])
async def test_a_floor_save_never_raises_the_fader_a_measurement_holds(
    tmp_path: Path, monkeypatch, hold_read: str,
):
    """An open or unreadable hold: the save writes nothing to the fader. See ADR-0368."""
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    client, web, hold = _household_fader(tmp_path, monkeypatch)
    client.db = measuring_db = client.db - 25.0

    def control_refused(**_kwargs: object) -> dict:
        raise ControlError("connection refused")

    async def save_floor(floor_db: float) -> dict:
        return await sound_profile_apply._apply_settings(
            {"volume_floor_db": floor_db},
            profile_path=tmp_path / "sound_profile.json",
            config_dir=tmp_path,
            camilla_factory=lambda: web,
        )

    hold.acquire("correction-measurement")
    with monkeypatch.context() as outage:
        if hold_read == "unreachable":
            outage.setattr(
                "jasper.platform.control_client.get_measurement", control_refused,
            )
        assert (await save_floor(-40.0))["volume_reconciled"] is False
    assert client.db == pytest.approx(measuring_db)

    hold.release("correction-measurement")
    assert (await save_floor(-45.0))["volume_reconciled"] is True
    assert client.db == pytest.approx(percent_to_db(70))


async def test_saving_the_floor_while_the_tone_plays_neither_waits_nor_fails(
    floor_tone, tmp_path: Path, monkeypatch,
):
    """The floor never reaches the graph, so saving it takes no writer lock (ADR-0368)."""
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    client, web, _hold = _household_fader(tmp_path, monkeypatch)
    _owned(web)
    emits: list[dict] = []

    async def emit(*_args: object, **kwargs: object) -> None:
        emits.append(kwargs)

    monkeypatch.setattr(sound_profile_apply, "_load_profile_config", emit)
    await _play(floor_tone, web, -40.0)
    tone_db = client.db

    payload = await asyncio.wait_for(sound_profile_apply._apply_settings(
        {"volume_floor_db": -40.0},
        profile_path=tmp_path / "sound_profile.json",
        config_dir=tmp_path,
        camilla_factory=lambda: web,
    ), timeout=5.0)

    assert emits == []
    assert "warning" not in payload
    assert payload["sound_settings"]["volume_floor_db"] == -40.0
    assert payload["volume_reconciled"] is False
    assert client.db == pytest.approx(tone_db)
    await floor_tone.stop(reason="stop")


@pytest.mark.parametrize("no_answer", [False, True])
async def test_apply_settings_warns_but_keeps_settings_on_reapply_failure(
    tmp_path: Path, monkeypatch, no_answer
):
    # Without a saved layout the re-apply is a typed refusal, not this warning.
    config_dir, fake = _eq_box(
        monkeypatch, tmp_path, "sound_current.yml", fail_set=True,
    )
    if no_answer:
        fake.get_config_file_path = AsyncMock(side_effect=CamillaUnavailable("[Errno 111]"))
    settings_path = tmp_path / "settings.json"

    payload = await sound_setup._apply_settings(
        SoundSettings(headroom_trim_db=6.0),
        profile_path=tmp_path / "sound_profile.json",
        library_path=tmp_path / "lib.json",
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    assert "warning" in payload
    assert load_sound_settings(settings_path).headroom_trim_db == 6.0


async def test_apply_settings_returns_the_typed_refusal_not_a_prose_warning(
    tmp_path: Path, monkeypatch
):
    _configure_passive_layout_for_eq(monkeypatch, tmp_path)
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    settings_path = tmp_path / "sound_settings.json"
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(settings_path))
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    current = tmp_path / "custom.yml"
    current.write_text("# handmade\n")
    fake = FakeCamilla(str(current))

    payload = await sound_setup._apply_settings(
        {"match_loudness": True},
        profile_path=tmp_path / "sound_profile.json",
        library_path=tmp_path / "lib.json",
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    assert payload["status"] == "blocked"
    assert payload["reason_code"] == "unknown_config"
    assert "warning" not in payload
    assert load_sound_settings(settings_path).match_loudness is True


async def test_live_draft_profile_updates_active_config_without_persisting(
    tmp_path: Path,
    monkeypatch,
):
    config_dir, fake = _eq_box(monkeypatch, tmp_path, epoch="epoch-1")
    profile_path = tmp_path / "sound_profile.json"
    draft = SoundProfile(curve_id="harman", simple_eq=SimpleEq(bass_db=2.0))

    payload = await sound_setup._live_draft_profile(
        draft,
        expected_dsp_write_epoch=dsp_write_epoch(),
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    assert fake.set_calls == []
    assert len(fake.active_raw_values) == 1
    assert "sound_curve_bass:" in fake.active_raw_values[0]
    assert "room_peq_1:" in fake.active_raw_values[0]
    # The preamp is always defined; its presence must not depend on a value.
    assert "  sound_preamp:" in fake.active_raw_values[0]
    assert "gain: 0.0000" in fake.active_raw_values[0]
    assert payload["live_status"] == "live"
    assert fake.ducks[-1] is True
    assert payload["dsp_write_epoch"] == "epoch-1"
    assert not profile_path.exists()


async def _live(fake, draft, config_dir):
    return await sound_setup._live_draft_profile(
        draft,
        expected_dsp_write_epoch=dsp_write_epoch(),
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )


def _one_band(**band) -> SoundProfile:
    return SoundProfile(parametric_bands=(
        ParametricBand(**{"freq_hz": 1000.0, "gain_db": 2.0, "q": 1.0, **band}),
    ))


@pytest.mark.parametrize(
    "edited",
    [
        pytest.param(_one_band(gain_db=5.0), id="gain"),
        pytest.param(_one_band(freq_hz=120.0), id="frequency"),
        pytest.param(_one_band(q=4.5), id="q"),
        pytest.param(
            SoundProfile(parametric_bands=(
                ParametricBand(freq_hz=1000.0, gain_db=2.0, q=1.0),
                ParametricBand(freq_hz=60.0, gain_db=3.0, q=1.0),
            )),
            id="band_added",
        ),
        pytest.param(SoundProfile(parametric_bands=()), id="band_removed"),
        pytest.param(_one_band(gain_db=0.0), id="gain_dragged_to_exactly_flat"),
        pytest.param(
            replace(_one_band(), curve_id="harman"), id="curve_preset_changed",
        ),
        # A biquad's type is a parameter; CamillaDSP recomputes coefficients in place.
        pytest.param(_one_band(biquad_type="Highshelf"), id="retyped"),
    ],
)
async def test_a_live_edit_writes_parameters_and_never_swaps_the_pipeline(
    tmp_path: Path, monkeypatch, edited,
):
    """A drag must not reach the ducked swap path."""
    config_dir, fake = _eq_box(monkeypatch, tmp_path, epoch="epoch-1")
    await _live(fake, _one_band(), config_dir)
    swaps_after_install = len(fake.active_raw_values)
    assert fake.ducks[0] is True

    payload = await _live(fake, edited, config_dir)

    assert payload["live_status"] == "live"
    assert fake.ducks[-1] is False
    assert len(fake.active_raw_values) == swaps_after_install + 1


async def test_the_live_trim_is_frozen_so_an_edit_cannot_step_the_level(
    tmp_path: Path, monkeypatch,
):
    config_dir, fake = _eq_box(monkeypatch, tmp_path, epoch="epoch-1")
    (tmp_path / "settings.json").write_text('{"match_loudness": true}')
    # The frozen trim is the one that the saved flat profile earns.
    profile_path = tmp_path / "sound_profile.json"
    monkeypatch.setenv("JASPER_SOUND_PROFILE_PATH", str(profile_path))
    save_profile(SoundProfile(), profile_path)

    quiet = SoundProfile(parametric_bands=(
        ParametricBand(freq_hz=1000.0, gain_db=1.0, q=1.0),
    ))
    loud = SoundProfile(parametric_bands=(
        ParametricBand(freq_hz=100.0, gain_db=12.0, q=0.5),
        ParametricBand(freq_hz=1000.0, gain_db=12.0, q=0.5),
        ParametricBand(freq_hz=8000.0, gain_db=12.0, q=0.5),
    ))
    assert loudness_compensation_db(loud) > loudness_compensation_db(quiet)

    await _live(fake, quiet, config_dir)
    after_quiet = fake.running
    second = await _live(fake, loud, config_dir)
    after_loud = fake.running

    assert _preamp_gain(after_quiet) == _preamp_gain(after_loud)
    import yaml as _yaml

    assert set(_yaml.safe_load(after_quiet)["filters"]) == set(
        _yaml.safe_load(after_loud)["filters"]
    )
    assert second["live_status"] == "live"
    assert fake.ducks[-1] is False
    assert len(fake.active_raw_values) == 2


async def test_a_redraw_that_changed_nothing_writes_nothing(
    tmp_path: Path, monkeypatch,
):
    config_dir, fake = _eq_box(monkeypatch, tmp_path, epoch="epoch-1")
    draft = _one_band()
    await _live(fake, draft, config_dir)

    payload = await _live(fake, draft, config_dir)

    assert payload["live_status"] == "live"
    assert len(fake.active_raw_values) == 1


async def test_live_draft_profile_skips_stale_epoch_without_touching_audio(
    tmp_path: Path,
    monkeypatch,
):
    config_dir, fake = _eq_box(
        monkeypatch, tmp_path, peqs=(), layout=False, epoch="newer-apply",
    )
    draft = SoundProfile(curve_id="bk", simple_eq=SimpleEq(treble_db=1.0))

    payload = await sound_setup._live_draft_profile(
        draft,
        expected_dsp_write_epoch="older-apply",
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    assert fake.active_raw_values == []
    assert fake.set_calls == []
    assert payload["live_status"] == "stale"
    assert payload["dsp_write_epoch"] == "newer-apply"


async def test_live_draft_profile_reports_unavailable_without_reload(
    tmp_path: Path,
    monkeypatch,
):
    config_dir, live = _eq_box(
        monkeypatch, tmp_path, peqs=(), layout=False, epoch="epoch-1",
    )
    fake = FakeCamillaWithoutLiveRaw(live.current_path)
    draft = SoundProfile(curve_id="bk", simple_eq=SimpleEq(treble_db=1.0))

    payload = await sound_setup._live_draft_profile(
        draft,
        expected_dsp_write_epoch="epoch-1",
        config_dir=config_dir,
        camilla_factory=lambda: fake,
    )

    assert fake.loaded_path is None
    assert fake.set_calls == []
    assert payload["live_status"] == "unavailable"


async def test_apply_profile_rejects_unknown_active_config(tmp_path: Path):
    current = tmp_path / "custom.yml"
    current.write_text("# handmade\n")
    fake = FakeCamilla(str(current))

    with pytest.raises(RuntimeError) as excinfo:
        await sound_setup._apply_profile(
            SoundProfile(simple_eq=SimpleEq(bass_db=1.0)),
            profile_path=tmp_path / "sound_profile.json",
            config_dir=tmp_path / "configs",
            camilla_factory=lambda: fake,
        )
    # The durable path wraps the carrier refusal as DspApplyError.
    refusal = sound_setup._carrier_refusal(excinfo.value)
    assert refusal is not None
    assert refusal.reason_code == "unknown_config"


def _active_baseline_config() -> str:
    return _active_baseline_yaml("mono", 2)


def _program_bake_member_kwargs(monkeypatch) -> None:
    monkeypatch.setattr(
        "jasper.grouping.member_config.member_camilla_kwargs",
        lambda: {"enable_rate_adjust": True, "playback_pipe_path": None},
    )


@pytest.mark.parametrize(
    ("basename", "yaml_factory", "reason_code", "prepare"),
    [
        pytest.param(
            "active_speaker_baseline.yml",
            _active_baseline_config,
            "active_baseline_compile_unavailable",
            None,
            id="active_speaker_baseline",
        ),
        pytest.param(
            "grouping_active_leader_bake.yml",
            _program_bake_yaml,
            "program_bake_pipe_unavailable",
            _program_bake_member_kwargs,
            id="grouping_program_bake",
        ),
    ],
)
async def test_apply_profile_blocks_a_carrier_that_cannot_host_eq(
    tmp_path: Path, monkeypatch, basename, yaml_factory, reason_code, prepare,
):
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    (config_dir / basename).write_text(yaml_factory(), encoding="utf-8")
    fake = FakeCamilla(str(config_dir / basename))
    if prepare is not None:
        prepare(monkeypatch)

    with pytest.raises(RuntimeError) as excinfo:
        await sound_setup._apply_profile(
            SoundProfile(simple_eq=SimpleEq(bass_db=1.0)),
            profile_path=tmp_path / "sound_profile.json",
            config_dir=config_dir,
            camilla_factory=lambda: fake,
        )

    refusal = sound_setup._carrier_refusal(excinfo.value)
    assert refusal is not None
    assert refusal.reason_code == reason_code
    assert refusal.to_payload()["status"] == "blocked"
    assert fake.loaded_path is None
    assert last_dsp_apply_state() is None


def test_carrier_refusal_unwraps_raw_and_wrapped():
    from jasper.active_speaker.tune.apply.carrier import CarrierCannotHostEq

    raw = CarrierCannotHostEq("unknown_config", "m")
    assert sound_setup._carrier_refusal(raw) is raw

    # A concurrent swap makes the in-lock check raise this wrapped form.
    try:
        try:
            raise raw
        except CarrierCannotHostEq as cause:
            raise RuntimeError("DSP config preparation failed: m") from cause
    except RuntimeError as wrapped:
        assert sound_setup._carrier_refusal(wrapped) is raw

    assert sound_setup._carrier_refusal(ValueError("unrelated")) is None


def test_apply_route_returns_200_blocked_for_active_config(tmp_path, monkeypatch):
    # Through the real do_POST: a handler that lost its ``return`` would fall through to the
    # 502 branch, and no other test would see it.
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    monkeypatch.setattr(_common, "guard_mutating_request", lambda handler: True)

    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    active = config_dir / "active_speaker_baseline.yml"
    active.write_text(_active_baseline_config())
    fake = FakeCamilla(str(active))
    body = json.dumps(SoundProfile().to_dict()).encode()

    resp, _ = _drive_raw_sound_post(
        tmp_path, path="/apply", content_length=len(body), body=body,
        camilla_factory=lambda: fake,
    )

    status_line = resp.split(b"\r\n", 1)[0]
    assert b"200" in status_line, status_line
    assert b"502" not in status_line
    payload = json.loads(resp.split(b"\r\n\r\n", 1)[1].decode())
    assert payload["status"] == "blocked"
    assert payload["reason_code"] == "active_baseline_compile_unavailable"
    assert fake.loaded_path is None
    assert last_dsp_apply_state() is None


async def test_apply_profile_rechecks_carrier_under_lock_against_concurrent_swap(
    tmp_path: Path, monkeypatch
):
    # The loaded config can change between the check and the writer lock. The in-lock check
    # must see it: a stereo config must never replace the active crossover.
    _configure_passive_layout_for_eq(monkeypatch, tmp_path)
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    (config_dir / "sound_current.yml").write_text(_room_config())
    (config_dir / "active_speaker_baseline.yml").write_text(
        _active_baseline_config()
    )

    class _RacingCamilla:
        def __init__(self) -> None:
            self.calls = 0
            self.loaded_path: str | None = None

        async def get_config_file_path(self, *, best_effort: bool = True):
            self.calls += 1
            name = "sound_current.yml" if self.calls == 1 else "active_speaker_baseline.yml"
            return str(config_dir / name)

        async def set_config_file_path(self, path, *, best_effort: bool = False):
            self.loaded_path = path

    cam = _RacingCamilla()
    with pytest.raises(RuntimeError) as excinfo:
        await sound_setup._apply_profile(
            SoundProfile(simple_eq=SimpleEq(bass_db=1.0)),
            profile_path=tmp_path / "sound_profile.json",
            config_dir=config_dir,
            camilla_factory=lambda: cam,
        )
    refusal = sound_setup._carrier_refusal(excinfo.value)
    assert refusal is not None
    assert refusal.reason_code == "active_baseline_compile_unavailable"
    assert cam.calls >= 2
    assert cam.loaded_path is None


async def test_apply_profile_rolls_back_when_reload_fails(
    tmp_path: Path,
    monkeypatch,
):
    config_dir, fake = _eq_box(
        monkeypatch, tmp_path, "sound_current.yml", fail_set=True,
    )

    with pytest.raises(DspApplyError) as failed:
        await sound_setup._apply_profile(
            SoundProfile(simple_eq=SimpleEq(bass_db=1.0)),
            profile_path=tmp_path / "sound_profile.json",
            config_dir=config_dir,
            camilla_factory=lambda: fake,
        )

    assert failed.value.state.phase == "load"
    assert fake.set_calls[-1] == fake.current_path
    assert not (tmp_path / "sound_profile.json").exists()


def test_profile_library_route_helpers_create_rename_delete(tmp_path: Path):
    library_path = tmp_path / "sound_profiles.json"

    created = sound_setup.save_named_profile(
        SoundProfile(curve_id="harman"),
        name="Library Test",
        path=library_path,
    )
    renamed = sound_setup.rename_named_profile(
        created.id,
        name="Library Renamed",
        path=library_path,
    )
    sound_setup.delete_named_profile(renamed.id, path=library_path)

    assert load_profile_library(library_path) == ()


@pytest.mark.parametrize("review_ready", [False, True])
@pytest.mark.parametrize(("exists", "stands"), [(False, False), (True, True), (True, False)])
def test_tuning_handoff_follows_the_pages_applied_record(monkeypatch, review_ready, exists, stands):
    from jasper.active_speaker.rounds import handoff as rounds_handoff

    monkeypatch.setenv("JASPER_HOSTNAME", "jts7.local")
    payload = rounds_handoff.build_tuning_handoff(
        commissioning_view={"review": {"ready": review_ready}, "applied_profile": {
            "exists": exists, "stands": stands, "candidate_fingerprint": "applied-fp",
            "applied_at": "2026-09-13T12:00:00Z", "config_path": "/var/lib/camilladsp/applied.yml",
        }},
        design_draft={"revision": 5},
    )
    assert payload["status"] == ("ready" if stands else "not_ready")
    assert payload["reason"] == (None if stands else "no_applied_baseline")
    assert bool(payload["prompt"]) is stands
    assert payload["binding"]["hostname"] == "jts7.local"
    assert payload["binding"]["design_draft_revision"] == 5
    assert payload["binding"]["declaration_url"] == "http://jts7.local/sound/speaker/"


@pytest.mark.parametrize("program_id", ["speaker", "room", "bass"])
@pytest.mark.parametrize("has_applied", [False, True])
def test_tuning_handoff_prompt_binds_this_speaker_and_carries_no_credential(
    monkeypatch, program_id, has_applied,
):
    from jasper.active_speaker.rounds import handoff as rounds_handoff
    from jasper.identity.reader import DEFAULT_HOSTNAME

    monkeypatch.setenv("JASPER_HOSTNAME", "jts7.local")
    applied = {
        "exists": has_applied, "stands": has_applied,
        "candidate_fingerprint": "applied-fp" if has_applied else None,
        "record": "record-12" if has_applied else None,
        "applied_at": "2026-09-13T12:00:00Z" if has_applied else None,
    }
    payload = rounds_handoff.build_tuning_handoff(
        commissioning_view={"applied_profile": applied,
                            "next_action": {"round_dir": "/var/lib/jasper/active_speaker/campaigns/round-7"}},
        design_draft={"revision": 5},
        program_id=program_id,
    )
    prompt = rounds_handoff.build_tuning_handoff_prompt(payload["binding"], program_id)

    assert set(payload["binding"]) == {"speaker_name", "hostname", "declaration_url", "design_draft_revision"}
    assert payload["binding"]["declaration_url"] in prompt
    assert "jts7.local" in prompt
    assert DEFAULT_HOSTNAME not in prompt


def test_tuning_handoff_route_serves_the_minted_payload(tmp_path, monkeypatch):
    from jasper.active_speaker.rounds import handoff as rounds_handoff

    monkeypatch.setenv("JASPER_HOSTNAME", "jts7.local")
    monkeypatch.setattr(
        "jasper.active_speaker.rounds.setup_steps.load_commissioning_view",
        lambda *a, **k: {"applied_profile": {
            "exists": True, "stands": True, "candidate_fingerprint": "applied-fp",
            "record": "record-12", "applied_at": "2026-09-13T12:00:00Z",
        }},
    )
    monkeypatch.setattr(
        "jasper.active_speaker.declaration.draft.load_design_draft",
        lambda *a, **k: {"status": "ready_for_review", "revision": 2},
    )
    with sound_server(tmp_path) as base:
        with urllib.request.urlopen(base + "/active-speaker/tuning-handoff?program=room") as resp:
            assert resp.status == 200
            payload = json.loads(resp.read())
        with urllib.request.urlopen(base + "/active-speaker/tuning-handoff") as resp:
            default_payload = json.loads(resp.read())
        with pytest.raises(urllib.error.HTTPError) as invalid:
            urllib.request.urlopen(base + "/active-speaker/tuning-handoff?program=unknown")

    assert payload["status"] == "ready"
    assert payload["binding"]["design_draft_revision"] == 2
    assert payload["prompt"] == rounds_handoff.build_tuning_handoff_prompt(
        payload["binding"], "room")
    assert default_payload["prompt"] == rounds_handoff.build_tuning_handoff_prompt(
        default_payload["binding"], "speaker")
    assert invalid.value.code == 400
    assert set(json.loads(invalid.value.read())) == {"error"}


@pytest.mark.parametrize("reason", ["", "follower", "no_rear_output", "no_applied_profile", "no_rear_layer",
                                    "rear_muted_in_tune", "rear_calibration_invalid"])
def test_cardioid_compare_availability_contract(tmp_path, monkeypatch, reason):
    from types import SimpleNamespace

    applied = {"applied_at": "2026-09-21T12:00:00Z", "recomposition_snapshot": {
        "rear_calibration": {"schema": 1} if reason == "rear_calibration_invalid"
                            else rear_recipe_document(rear_muted=reason == "rear_muted_in_tune"),
        "linearization": {"woofer": [{}]},
    }}
    if reason == "no_rear_layer":
        del applied["recomposition_snapshot"]["rear_calibration"]
    if reason == "no_applied_profile":
        applied = None
    topology = SimpleNamespace(speaker_groups=[SimpleNamespace(channels=[
        SimpleNamespace(output_variant="primary" if reason == "no_rear_output" else "rear"),
    ])])
    monkeypatch.setattr(tune_applied, "load_applied_baseline_profile_state", lambda: applied)
    monkeypatch.setattr(sound_active_speaker, "load_output_topology", lambda: topology)
    monkeypatch.setattr(sound_active_speaker, "bonded_follower_active", lambda: reason == "follower")
    monkeypatch.setattr(sound_active_speaker, "audition_summary", lambda: None)
    level = {"status": "matched", "trim_db": 1.2, "louder": "on", "reason": "",
             "round_id": "pair", "banked_at": "2026-09-20T12:00:00Z"}
    monkeypatch.setattr(sound_active_speaker, "rear_compare_level", lambda **kwargs: level)
    stale = {"code": "rear_basis_stale"}
    monkeypatch.setattr("jasper.active_speaker.rounds.status.rear_basis_stale", lambda document: stale)
    payload = _get_json(tmp_path, "/cardioid-compare")
    assert payload == {
        "available": not reason, "reason": reason, "state": "normal",
        "tune": {"label": "Current tune", "layers": [] if applied is None else
                 ["driver"] if reason == "no_rear_layer" else ["driver", "rear"],
                 "applied_at": applied["applied_at"] if applied else None,
                 **({} if reason else {"rear_basis_stale": stale})},
        "level_match": level,
        "expires_in_s": None,
    }


@pytest.mark.parametrize("layer,state,seconds", [("rear_compare", "off", 42), ("rear_compare", "on", 1799), ("baseline", None, None)])
def test_cardioid_compare_session_disclosure(tmp_path, monkeypatch, layer, state, seconds):
    monkeypatch.setattr(sound_active_speaker, "audition_summary", lambda: {
        "layer": layer, "state": state, "expires_in_s": seconds,
    })
    payload = _get_json(tmp_path, "/cardioid-compare")
    assert payload["state"] == (state or "normal")
    assert payload["expires_in_s"] == seconds


@pytest.mark.parametrize("refusal,status", [(None, 200), ("audition_measurement_session_active", 409), ("audition_running_graph_differs", 409), ("audition_malformed_graph", 409), ("audition_restore_failed", 502)])
@pytest.mark.parametrize("state", ["off", "on", "normal"])
def test_cardioid_compare_post_contract(tmp_path, monkeypatch, refusal, status, state):
    from jasper.active_speaker.rear.audition import AuditionRefused

    payload = {"available": state != "normal", "state": "normal", "level_match": {
        "status": "unavailable", "trim_db": None, "louder": None, "reason": "cache_miss"}}
    block = Mock(return_value=payload)
    monkeypatch.setattr(sound_setup.time, "time", lambda: 1000.0)
    calls, holders = [], []
    async def change(state, *, cam, trim_db):
        calls.append((state, trim_db))
        if refusal:
            raise AuditionRefused(refusal, "The compare could not change.")
        return {"status": "restored" if state == "normal" else "auditioning", "token": "session", "deadline_at": 1042.0}
    monkeypatch.setattr(sound_setup, "start_web_audition_holder", lambda record, *args: holders.append(record["token"]))
    monkeypatch.setattr(sound_setup, "_cardioid_compare_payload", block)
    monkeypatch.setattr(sound_setup, "set_compare_state", change)
    monkeypatch.setattr(_common, "guard_mutating_request", lambda handler: True)
    body = json.dumps({"state": state}).encode()
    response, reads = _drive_raw_sound_post(tmp_path, path="/cardioid-compare", content_length=len(body), body=body)
    assert f" {status} ".encode() in response.split(b"\r\n", 1)[0]
    result = json.loads(response.split(b"\r\n\r\n", 1)[1])
    assert result.get("error") == refusal
    if refusal:
        assert set(result) == {"error", "message"}
    else:
        assert result == {**payload, "state": state, "expires_in_s": None if state == "normal" else 42}
    block.assert_called_once_with(cached_only=True)
    assert calls == [(state, 0.0)]
    assert holders == (["session"] if not refusal and state != "normal" else [])
    assert reads == [len(body)]


@pytest.mark.parametrize("louder", ["on", "off", None])
@pytest.mark.parametrize("state", ["on", "off", "normal"])
def test_cardioid_compare_passes_only_the_louder_states_trim(tmp_path, monkeypatch, louder, state):
    change = AsyncMock(return_value={"status": "restored"})
    monkeypatch.setattr(sound_setup, "set_compare_state", change)
    monkeypatch.setattr(sound_setup, "_cardioid_compare_payload", lambda **kwargs: {
        "available": True, "level_match": {"trim_db": 1.23, "louder": louder}})
    monkeypatch.setattr(_common, "guard_mutating_request", lambda handler: True)
    body = json.dumps({"state": state}).encode()
    response, _ = _drive_raw_sound_post(tmp_path, path="/cardioid-compare", content_length=len(body), body=body)
    assert b" 200 " in response.split(b"\r\n", 1)[0]
    change.assert_awaited_once_with(state, cam=None, trim_db=1.23 if state == louder else 0.0)


@pytest.mark.parametrize("failure,reason", [("rear", "no_applied_rear"), ("round", "no_pair_round"),
    ("range", "delta_out_of_range"), ("preview", "preview_refused"), ("selector", "preview_refused"),
    ("applied", "level_error")])
def test_unavailable_level_never_blocks_compare(compare_evidence, tmp_path, monkeypatch, failure, reason):
    from jasper.active_speaker.rear import compare as rear_compare
    from jasper.active_speaker import state_paths
    from jasper.active_speaker.rear import preview as rear_preview, pair_round as readers
    from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable

    if failure == "rear":
        compare_evidence[1]["recomposition_snapshot"].clear()
    elif failure == "round":
        monkeypatch.setattr(state_paths, "DEFAULT_CAMPAIGN_ROOT", tmp_path / "empty")
    elif failure == "range":
        monkeypatch.setattr(rear_preview, "rear_compare_delta_db", lambda preview: 6.01)
    elif failure == "preview":
        monkeypatch.setattr(rear_preview, "preview_rear_section", Mock(side_effect=EvidenceUnavailable("refused", {})))
    elif failure == "selector":
        monkeypatch.setattr(readers, "newest_rear_pair_round", Mock(side_effect=LookupError()))
    else:
        monkeypatch.setattr(tune_applied, "load_applied_baseline_profile_state", Mock(side_effect=OSError()))
    level = rear_compare.rear_compare_level()
    assert (level["status"], level["reason"], level["trim_db"], level["louder"]) == ("unavailable", reason, None, None)
    monkeypatch.setattr(sound_setup, "_cardioid_compare_payload", lambda **kwargs: {
        "available": True, "level_match": rear_compare.rear_compare_level(**kwargs)})
    change = AsyncMock(return_value={"status": "auditioning", "token": "session", "deadline_at": 9999999999.0})
    monkeypatch.setattr(sound_setup, "set_compare_state", change)
    monkeypatch.setattr(sound_setup, "start_web_audition_holder", Mock())
    monkeypatch.setattr(_common, "guard_mutating_request", lambda handler: True)
    for state in ("off", "on"):
        body = json.dumps({"state": state}).encode()
        response, _ = _drive_raw_sound_post(tmp_path, path="/cardioid-compare", content_length=len(body), body=body)
        assert b" 200 " in response.split(b"\r\n", 1)[0]
        change.assert_awaited_with(state, cam=None, trim_db=0.0)


@pytest.mark.parametrize("failure", ["hold", "enter", "thread", "start"])
def test_compare_restores_if_holder_setup_fails(tmp_path, monkeypatch, failure):
    from unittest.mock import AsyncMock, MagicMock
    from jasper.active_speaker.rear import audition

    events = []
    async def change(*args, **kwargs):
        events.append("installed")
        return {"status": "auditioning", "token": "session", "deadline_at": 9999999999.0}
    restore = AsyncMock(side_effect=lambda **kwargs: events.append("restored"))
    hold = MagicMock()
    if failure == "enter":
        hold.__enter__.side_effect = LookupError()
    idle_hold = Mock(return_value=hold, side_effect=LookupError() if failure == "hold" else None)
    if failure == "thread":
        monkeypatch.setattr(audition.threading, "Thread", Mock(side_effect=RuntimeError()))
    elif failure == "start":
        monkeypatch.setattr(audition.threading.Thread, "start", Mock(side_effect=RuntimeError()))
    monkeypatch.setattr(sound_setup, "set_compare_state", change)
    monkeypatch.setattr(audition, "stop_audition", restore)
    monkeypatch.setattr(sound_setup, "_cardioid_compare_payload", lambda **kwargs: {"available": True})
    monkeypatch.setattr(_common, "guard_mutating_request", lambda handler: True)
    body = b'{"state":"off"}'
    response, _ = _drive_raw_sound_post(tmp_path, path="/cardioid-compare", content_length=len(body),
                                        body=body, idle_hold=idle_hold)
    assert b" 502 " in response.split(b"\r\n", 1)[0]
    assert json.loads(response.split(b"\r\n\r\n", 1)[1])["error"] == "audition_load_refused"
    restore.assert_awaited_once_with(cam=None, expect_token="session")
    assert events == ["installed", "restored"]
    assert hold.__exit__.call_count == int(failure in {"thread", "start"})


def test_cardioid_compare_post_unavailable_and_csrf(tmp_path, monkeypatch):
    monkeypatch.setattr(sound_setup, "_cardioid_compare_payload", lambda **kwargs: {"available": False})
    body = b'{"state":"off"}'
    response, reads = _drive_raw_sound_post(tmp_path, path="/cardioid-compare", content_length=len(body), body=body)
    assert b" 403 " in response.split(b"\r\n", 1)[0]
    assert reads == []
    monkeypatch.setattr(_common, "guard_mutating_request", lambda handler: True)
    response, _ = _drive_raw_sound_post(tmp_path, path="/cardioid-compare", content_length=len(body), body=body)
    assert b" 409 " in response.split(b"\r\n", 1)[0]
    assert json.loads(response.split(b"\r\n\r\n", 1)[1])["error"] == "cardioid_compare_unavailable"


def test_cardioid_compare_absent_from_get_state(tmp_path, monkeypatch):
    block = Mock(side_effect=AssertionError())
    monkeypatch.setattr(sound_setup, "_cardioid_compare_payload", block)
    monkeypatch.setattr(sound_setup, "_eq_carrier_block", lambda *a, **k: None)
    assert "cardioid_compare" not in _get_json(tmp_path, "/state")
    block.assert_not_called()


@pytest.mark.parametrize("warm", [False, True])
def test_compare_post_never_selects_or_previews(compare_evidence, tmp_path, monkeypatch, warm):
    from jasper.active_speaker.rear import compare as rear_compare
    from jasper.active_speaker.rear import preview as rear_preview, pair_round as readers

    monkeypatch.setattr(rear_preview, "preview_rear_section", lambda *a, **k: {})
    monkeypatch.setattr(rear_preview, "rear_compare_delta_db", lambda preview: 0.35)
    if warm:
        rear_compare.rear_compare_level()
        rear_compare._levels.clear()
    selector, preview = Mock(side_effect=AssertionError()), Mock(side_effect=AssertionError())
    monkeypatch.setattr(readers, "newest_rear_pair_round", selector)
    monkeypatch.setattr(rear_preview, "preview_rear_section", preview)
    level = Mock(wraps=rear_compare.rear_compare_level)
    def block(**kwargs):
        return {"available": True, "level_match": level(**kwargs)}
    payload = Mock(side_effect=block)
    monkeypatch.setattr(sound_setup, "_cardioid_compare_payload", payload)
    change = AsyncMock(return_value={"status": "auditioning", "deadline_at": 9999999999.0, "token": "session"})
    monkeypatch.setattr(sound_setup, "set_compare_state", change)
    monkeypatch.setattr(sound_setup, "start_web_audition_holder", Mock())
    monkeypatch.setattr(_common, "guard_mutating_request", lambda handler: True)
    body = b'{"state":"on"}'
    response, _ = _drive_raw_sound_post(tmp_path, path="/cardioid-compare", content_length=len(body), body=body)
    assert b" 200 " in response.split(b"\r\n", 1)[0]
    result = json.loads(response.split(b"\r\n\r\n", 1)[1])
    assert result["level_match"]["status"] == ("matched" if warm else "unavailable")
    change.assert_awaited_once_with("on", cam=None, trim_db=0.35 if warm else 0.0)
    payload.assert_called_once_with(cached_only=True)
    level.assert_called_once_with(cached_only=True)
    selector.assert_not_called()
    preview.assert_not_called()


def test_cardioid_compare_uses_follower_post_guard(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(sound_setup, "bonded_follower_active", lambda: True)
    monkeypatch.setattr(_common, "guard_mutating_request", lambda handler: True)
    caplog.set_level(logging.INFO, logger=sound_setup.logger.name)
    responses = []
    for route in ("/cardioid-compare", "/live-draft"):
        response, reads = _drive_raw_sound_post(tmp_path, path=route, content_length=2, body=b"{}")
        assert b" 409 " in response.split(b"\r\n", 1)[0]
        assert reads == []
        responses.append(json.loads(response.split(b"\r\n\r\n", 1)[1]))
    assert responses[0] == responses[1]
    assert set(responses[0]) == {"error"}
    assert event_field_maps(caplog, "sound.follower_content_dsp_blocked") == [
        {"path": "/cardioid-compare"}, {"path": "/live-draft"},
    ]


def test_making_the_sound_page_starts_no_thread(tmp_path, monkeypatch):
    start = Mock(side_effect=AssertionError())
    monkeypatch.setattr(threading.Thread, "start", start)
    sound_setup._make_handler(
        profile_path=tmp_path / "profile.json",
        library_path=tmp_path / "library.json", config_dir=tmp_path,
    )
    start.assert_not_called()


async def test_live_draft_retires_compare_record(tmp_path, monkeypatch):
    from jasper.active_speaker.rear import audition
    from tests.camilla.test_camilla_controller import _controller, _FakeClient

    _configure_passive_layout_for_eq(monkeypatch, tmp_path)
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    _record_dsp_epoch(tmp_path / "dsp.json", "epoch-1")
    current = tmp_path / "sound_current.yml"
    current.write_text(_room_config([PeqFilter(freq=80.0, q=4.0, gain=-3.0)]))
    record = tmp_path / "audition.json"
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_AUDITION_STATE", str(record))
    record.write_text(json.dumps({"kind": audition.AUDITION_STATE_KIND, "schema_version": 1,
        "layer": "rear_compare", "state": "off", "token": "session", "owner_pid": 123,
        "deadline_at": 9999999999.0}))
    assert sound_active_speaker._cardioid_compare_payload()["state"] == "off"
    client = _FakeClient()
    client.parse_yaml = lambda text: text
    cam = _controller(client)
    async def anchor(**kwargs):
        return str(current)
    monkeypatch.setattr(cam, "get_config_file_path", anchor)
    monkeypatch.setattr("jasper.camilla.client.MAIN_VOLUME_RAMP_SETTLE_S", 0.0)
    payload = await sound_setup._live_draft_profile(
        SoundProfile(curve_id="harman", simple_eq=SimpleEq(bass_db=2.0)),
        expected_dsp_write_epoch=dsp_write_epoch(), config_dir=tmp_path,
        camilla_factory=lambda: cam,
    )
    assert payload["live_status"] == "live"
    assert len(client.active_raw_values) == 1
    assert not record.exists()
    assert sound_active_speaker._cardioid_compare_payload()["state"] == "normal"


@pytest.mark.parametrize('before', [None, 'stereo'], ids=['first_setup', 'after_a_three_way_pair'])
@pytest.mark.parametrize('layout,crossover,channels,cardioid,count', [
    ('mono', 'passive', 2, False, 1), ('stereo', 'passive', 2, False, 2),
    ('mono', 'active', 2, False, 2), ('stereo', 'active', 2, False, 4),
    ('mono', 'active', 3, False, 3), ('stereo', 'active', 3, False, 6),
    ('mono', 'active', 3, True, 3), ('stereo', 'active', 3, True, 6),
])
def test_setup_layout_choices_number_the_driver_outputs_without_a_gap(before, layout, crossover, channels, cardioid, count):
    choices = dict(layout=layout, crossover=crossover, channels=channels, cardioid=cardioid)
    stored = mono_output_topology()
    if before:
        stored = build_speaker_layout(stored, dict(layout=before, crossover='active', channels=3, cardioid=False))
    topology = build_speaker_layout(stored, choices)
    targets = [channel.target_id(group.id) for group in topology.speaker_groups for channel in group.channels]
    outputs = [channel.physical_output_index for group in topology.speaker_groups for channel in group.channels]
    assert (len(set(targets)), sorted(outputs)) == (count, list(range(count)))
    assert topology.evaluation()['status'] == 'valid'
    assert layout_choices(topology) == choices
    assert ('rear' in programs_for_topology(topology)) is cardioid


def test_a_normal_mono_speaker_stays_on_the_second_output_through_another_look_at_the_layouts():
    choices = dict(layout='mono', crossover='passive')
    raw = build_speaker_layout(mono_output_topology(), choices).to_dict()
    raw['speaker_groups'][0]['channels'][0]['physical_output_index'] = 1
    again = build_speaker_layout(OutputTopology.from_mapping(raw), choices)
    assert again.speaker_groups[0].channels[0].physical_output_index == 1


def test_setup_research_import_uses_one_draft_writer_and_preserves_edits(tmp_path, monkeypatch):
    from jasper.web import sound_speaker_setup as setup
    from jasper.active_speaker.declaration.draft_inputs import resolved_draft_inputs
    from jasper.active_speaker.declaration.draft import save_design_draft
    from jasper.active_speaker.declaration.driver_safety import build_driver_research_context
    from tests.active_speaker.declaration.test_driver_safety import _operator_inputs, _research_result

    topology = mono_output_topology()
    path = tmp_path / 'draft.json'
    monkeypatch.setenv('JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE', str(path))
    monkeypatch.setattr(setup, 'load_output_topology', lambda: topology)
    inputs = _operator_inputs()
    target = topology.speaker_groups[0].channels[0].target_id(topology.speaker_groups[0].id)
    edits = {'drivers': [{'target_id': target, 'role': 'woofer', 'gain_offset_db': -3,
                         'cabinet': {'enclosure_kind': 'sealed'}}]}
    save_design_draft(topology, operator_inputs=inputs, manual_settings=edits)
    context = build_driver_research_context(topology, inputs, edits)
    assert context['targets'][0]['installation']['enclosure_kind'] == 'sealed'
    assert context['targets'][0]['installation']['pad'] == {'kind': 'none'}
    assert 'gain_offset_db' not in context['targets'][0]['installation']
    research = _research_result(context)
    research['drivers'][0]['sensitivity_db_2v83_1m'] = 85
    setup.import_research({'text': 'Result:\n```json\n' + json.dumps(research) + '\n```'})
    research['drivers'][0]['sensitivity_db_2v83_1m'] = 86
    setup.import_research({'text': json.dumps(research)})
    draft = load_design_draft(topology=topology)
    resolved = resolved_draft_inputs(draft)['drivers'][0]
    assert resolved['sensitivity_db_2v83_1m'] == 86
    assert resolved['gain_offset_db'] == -3
    assert resolved['gain_offset_db_provenance'] == 'operator_pinned'
    assert resolved['cabinet']['enclosure_kind'] == 'sealed'
    assert 'sensitivity_db_2v83_1m' not in draft['manual_settings']['drivers'][0]
    before = path.read_bytes()
    for bad in ('{', json.dumps({**research, 'drivers': [{**row, 'model': 'Wrong speaker'} for row in research['drivers']]})):
        with pytest.raises(ValueError):
            setup.import_research({'text': bad})
        assert path.read_bytes() == before
    inputs = {**inputs, 'target_models': {target: 'Replacement woofer'}}
    setup.save_details({'operator_inputs': inputs, 'manual_settings': edits})
    draft = load_design_draft(topology=topology)
    assert draft['driver_research'] is None
    assert draft['manual_settings']['drivers'][0]['gain_offset_db'] == -3


def _stored_setup(tmp_path, monkeypatch, *, stereo):
    from jasper.web import sound_speaker_setup as setup
    from jasper.active_speaker.declaration.draft import save_design_draft
    from jasper.active_speaker.declaration.driver_safety import build_driver_research_context
    from tests.active_speaker.declaration.test_driver_safety import (
        _operator_inputs, _research_result, _stereo_operator_inputs, _stereo_topology,
    )

    topology = _stereo_topology() if stereo else mono_output_topology()
    path = tmp_path / 'draft.json'
    monkeypatch.setenv('JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE', str(path))
    monkeypatch.setattr(setup, 'load_output_topology', lambda: topology)
    monkeypatch.setattr(tune_applied, 'load_applied_baseline_profile_state', lambda: None)

    def coordinator(topology):
        load_design_draft(topology=topology)
        return {'programs': programs_for_topology(topology), 'applied_profile': {'stands': False},
                'driver_values': {'complete': False}, 'review': {'issues': []}}
    monkeypatch.setattr(setup.setup_steps, 'load_commissioning_view', coordinator)
    inputs = _stereo_operator_inputs() if stereo else _operator_inputs()
    research = _research_result(build_driver_research_context(topology, inputs))
    save_design_draft(topology, driver_research=research, operator_inputs=inputs)
    return setup, topology, inputs, research, path


def _store(path, *, rows=None, stale_research=False):
    stored = json.loads(path.read_text())
    if rows is not None:
        stored['manual_settings'] = {'drivers': rows}
    if stale_research:
        stored['driver_research']['drivers'][0]['horn_coverage_deg'] = 90
    path.write_text(json.dumps(stored))


TWO_WAY, THREE_WAY, CARDIOID, PAIR = ('mono', 2, False), ('mono', 3, False), ('mono', 3, True), ('stereo', 2, False)


@pytest.mark.parametrize('before,after,changes,style,typed_hz,kept_hz', [
    (THREE_WAY, THREE_WAY, {'tweeter': 'New'}, '', 2750, [400]),
    (THREE_WAY, THREE_WAY, {'tweeter': 'New'}, '', 3600, [400, 3600]),
    (THREE_WAY, THREE_WAY, {}, 'dome_tweeter', 2750, [400, 2750]),
    (TWO_WAY, CARDIOID, {}, '', 2750, [2750]),
    (CARDIOID, CARDIOID, {'woofer:rear': 'New'}, '', 2750, [2750]),
    (CARDIOID, CARDIOID, {'woofer': 'New'}, '', 2750, []),
    (TWO_WAY, PAIR, {}, '', 2750, [2750]),
    (TWO_WAY, PAIR, {'tweeter': 'New'}, '', 2750, []),
], ids=['new_driver', 'new_driver_and_crossover', 'driver_type_only', 'rear_added', 'new_rear', 'new_front', 'pair', 'pair_with_a_new_driver'])
def test_a_stored_crossover_goes_with_the_two_drivers_it_was_set_for(
        tmp_path, monkeypatch, before, after, changes, style, typed_hz, kept_hz):
    """A measured apply stores its crossover there, and a stored one wins over the research of the new driver."""
    setup, topology, *_ = _stored_setup(tmp_path, monkeypatch, stereo=False)
    monkeypatch.setattr(setup, 'save_layout', lambda raw: {})

    def save(shape, changes, style, hz):
        built = build_speaker_layout(topology, dict(zip(('layout', 'channels', 'cardioid'), shape), crossover='active'))
        monkeypatch.setattr(setup, 'load_output_topology', lambda: built)
        outputs = [channel.target_id(group.id) for group in built.speaker_groups for channel in group.channels]
        rows = [(['woofer', 'mid'], 400), (['mid', 'tweeter'], hz)] if shape == THREE_WAY else [(['woofer', 'tweeter'], hz)]
        setup.save_details({
            'operator_inputs': {'target_models': {output: changes.get(output.split(':', 1)[1], 'Old') for output in outputs}},
            'driver_styles': {output: style for output in outputs if output.endswith('tweeter')},
            'manual_settings': {'crossover_candidates': [
                {'between_roles': roles, 'frequency_hz': frequency, 'filter_type': 'Linkwitz-Riley', 'slope_db_per_octave': 24}
                for roles, frequency in rows]}})
        stored = load_design_draft(topology=built)['manual_settings'] or {}
        return [row['frequency_hz'] for row in stored.get('crossover_candidates', [])]

    save(before, {}, '', 2750)
    assert save(after, changes, style, typed_hz) == kept_hz


def _active_setup(tmp_path, monkeypatch, shape):
    from tests.web.test_measurement_endpoints import _seed_baseline_apply_environment

    _seed_baseline_apply_environment(monkeypatch, tmp_path)
    (tmp_path / 'design_draft.json').unlink()
    topology = build_speaker_layout(mono_output_topology(), dict(zip(('layout', 'channels', 'cardioid'), shape), crossover='active'))
    save_output_topology(topology)
    return topology, {channel.target_id(group.id): channel.role for group in topology.speaker_groups for channel in group.channels}


def test_a_save_without_the_crossover_list_keeps_the_one_that_a_tune_stored(tmp_path, monkeypatch):
    topology, outputs = _active_setup(tmp_path, monkeypatch, TWO_WAY)
    row = {'between_roles': ['woofer', 'tweeter'], 'frequency_hz': 3200, 'filter_type': 'Linkwitz-Riley', 'slope_db_per_octave': 24}

    def save(tweeter, **crossovers):
        sound_speaker_setup.save_details({'manual_settings': crossovers, 'operator_inputs': {
            'target_models': {output: tweeter if role == 'tweeter' else 'Old' for output, role in outputs.items()}}})
        stored = load_design_draft(topology=topology)['manual_settings'] or {}
        return [candidate['frequency_hz'] for candidate in stored.get('crossover_candidates', [])]

    assert [save('Old', crossover_candidates=[row]), save('Old'), save('New')] == [[3200], [3200], []]
    assert [save('New', crossover_candidates=[row]), save('New', crossover_candidates=[])] == [[3200], []]


_OF_THE_CABINET = {'cabinet': {'enclosure_kind': 'sealed'}, 'installation': {'horn_model': 'H1'}}
_OLD_VALUES = {
    'recommended_highpass_hz': 2000, 'recommended_highpass_slope_db_per_octave': 24, 'sensitivity_db_2v83_1m': 95,
    'nominal_impedance_ohm': 8, 'pad': {'kind': 'l_pad', 'series_ohm': 5, 'shunt_ohm': 6}, 'usable_frequency_range_hz': [1000, 20000],
}


@pytest.mark.parametrize('shape,target,model,typed,left', [
    (TWO_WAY, 'main:tweeter', ' old  DRIVER', {}, set(_OLD_VALUES)),
    (PAIR, 'right:tweeter', 'New', {}, set()),
    (CARDIOID, 'main:woofer:rear', 'New', {}, set()),
    (TWO_WAY, 'main:tweeter', 'New', {'recommended_highpass_hz': 3500}, {'recommended_highpass_hz'}),
    (TWO_WAY, 'main:tweeter', 'New', {'recommended_highpass_slope_db_per_octave': 48}, set()),
    (TWO_WAY, 'main:tweeter', 'New', {'pad': {'kind': 'series_resistor', 'series_ohm': 4}}, {'pad', 'nominal_impedance_ohm'}),
], ids=['same_driver', 'one_side_of_a_pair', 'rear', 'typed_minimum', 'typed_slope', 'typed_pad'])
def test_a_new_driver_takes_no_value_that_was_typed_for_the_old_one(tmp_path, monkeypatch, shape, target, model, typed, left):
    """A typed value wins over the research, so an old minimum would play the new driver too low."""
    topology, outputs = _active_setup(tmp_path, monkeypatch, shape)

    def save(models, changes):
        sound_speaker_setup.save_details({
            'operator_inputs': {'target_models': {output: models.get(output, 'Old driver') for output in outputs}},
            'manual_settings': {'drivers': [{'target_id': output, 'role': role, **_OF_THE_CABINET, **_OLD_VALUES, **changes.get(output, {})}
                                            for output, role in outputs.items()]}})
        return {row['target_id']: row for row in load_design_draft(topology=topology)['manual_settings']['drivers']}

    before, after = save({}, {}), save({target: model}, {target: typed})
    assert {output for output in outputs if before[output] != after[output]} == ({target} if left != set(_OLD_VALUES) else set())
    assert set(after[target]) & set(_OLD_VALUES) == left
    assert {key: after[target][key] for key in _OF_THE_CABINET} == _OF_THE_CABINET
    assert all(after[target][key] == value for key, value in typed.items() if key in left and key != 'pad')


_SENSITIVITY = 'sensitivity_db_2v83_1m'


def _tweeter_trim():
    return next(trim for trim in sound_speaker_setup.load_setup_view()['base_preview']['trims'] if trim['role'] == 'tweeter')


@pytest.mark.parametrize('shape,values,new,changes,trim_db', [
    (TWO_WAY, {'tweeter': {'gain_offset_db': -18}}, 'tweeter', {}, -18),
    (TWO_WAY, {'woofer': {_SENSITIVITY: 90}, 'tweeter': {_SENSITIVITY: 108}}, 'woofer', {}, -18),
    (TWO_WAY, {'woofer': {_SENSITIVITY: 90}, 'tweeter': {_SENSITIVITY: 108}}, 'woofer', {_SENSITIVITY: 111}, -21),
    (TWO_WAY, {'woofer': {_SENSITIVITY: 90}, 'tweeter': {_SENSITIVITY: 108, 'pad': {'kind': 'direct_db', 'attenuation_db': -10}}}, 'tweeter', {}, -18),
    (THREE_WAY, {'woofer': {_SENSITIVITY: 90}, 'mid': {_SENSITIVITY: 85}, 'tweeter': {_SENSITIVITY: 95}}, 'mid', {}, -10),
], ids=['typed_trim', 'new_woofer', 'typed_sensitivity', 'pad', 'one_unknown_sensitivity'])
def test_a_new_driver_does_not_make_the_tweeter_louder(tmp_path, monkeypatch, shape, values, new, changes, trim_db):
    """A trim needs the sensitivity of each driver, and a tweeter without a trim plays at full level."""
    _topology, outputs = _active_setup(tmp_path, monkeypatch, shape)
    sources = []

    def save(models, rows, **tweeter):
        sound_speaker_setup.save_details({'operator_inputs': {'target_models': models}, 'manual_settings': {
            'drivers': [{**row, **(tweeter if row['role'] == 'tweeter' else {})} for row in rows]}})
        trim = _tweeter_trim()
        sources.append(trim['source'])
        return trim['gain_db']

    old, rows = {output: 'Old driver' for output in outputs}, [{'target_id': output, 'role': role} for output, role in outputs.items()]
    changed, typed = {**old, f'main:{new}': 'New'}, [{**row, **values.get(row['role'], {})} for row in rows]
    assert save(old, rows) == 0
    save(old, typed)
    assert save(changed, typed, gain_offset_db=-3) == -3
    save(old, typed)
    assert save(changed, typed, **changes) == trim_db
    shown = sound_speaker_setup.load_setup_view()['draft']['manual_settings']['drivers']
    assert not any('gain_offset_db' in row for row in shown)
    assert save(changed, shown) == trim_db
    assert save(changed, [{**row, _SENSITIVITY: 90} for row in shown], **{_SENSITIVITY: 95}) == -5
    not_set, _, custom, _, *kept, estimated = sources
    assert len({not_set, custom, *kept, estimated}) == 4


@pytest.mark.parametrize('before,after,minimum_hz,kept', [
    ('', 'compression_driver', 2500, True),
    ('', 'supertweeter', 1300, False),
    ('dome_tweeter', 'compression_driver', 2500, False),
], ids=['first_choice', 'first_choice_that_the_research_contradicts', 'another_type'])
def test_the_loaded_research_stays_through_the_first_choice_of_the_driver_type(tmp_path, monkeypatch, before, after, minimum_hz, kept):
    from tests.active_speaker_fixtures import research_design_draft, standard_driver_research

    topology, _outputs = _active_setup(tmp_path, monkeypatch, TWO_WAY)
    research = standard_driver_research()
    research['drivers'][1]['recommended_highpass_hz'] = minimum_hz
    draft = research_design_draft(topology, research)

    def save(style):
        sound_speaker_setup.save_details({'operator_inputs': draft['operator_inputs'], 'driver_styles': {'main:tweeter': style}})
        targets = sound_speaker_setup.load_setup_view()['draft']['targets']
        return next(target['driver_style'] or '' for target in targets if target['role'] == 'tweeter')

    assert save(before) == before
    (tmp_path / 'design_draft.json').write_text(json.dumps(draft))
    trim_db = _tweeter_trim()['gain_db']
    assert save(after) == after
    assert (load_design_draft(topology=load_output_topology())['driver_research'] is not None) == kept
    assert _tweeter_trim()['gain_db'] == trim_db < 0


def test_details_can_be_saved_after_a_change_to_a_layout_with_fewer_drivers(tmp_path, monkeypatch):
    from tests.active_speaker_fixtures import standard_design_draft

    topology, _outputs = _active_setup(tmp_path, monkeypatch, CARDIOID)
    draft = standard_design_draft(topology)
    (tmp_path / 'design_draft.json').write_text(json.dumps(draft))
    two_way = build_speaker_layout(topology, dict(zip(('layout', 'channels', 'cardioid'), TWO_WAY), crossover='active'))
    save_output_topology(two_way)
    models = {target: model for target, model in draft['operator_inputs']['target_models'].items() if target != 'main:woofer:rear'}
    sound_speaker_setup.save_details({'operator_inputs': {'target_models': models}})
    saved = load_design_draft(topology=two_way)
    assert (saved['driver_research'], saved['operator_inputs']['target_models']) == (None, models)


@pytest.mark.parametrize('fix,then,left', [('import', 'apply', ['crossover_candidate_missing']), ('save', 'research', [])])
def test_setup_opens_refused_research_where_it_is_fixed(tmp_path, monkeypatch, fix, then, left):
    setup, _topology, inputs, research, path = _stored_setup(tmp_path, monkeypatch, stereo=False)
    _store(path, stale_research=True)

    refused = setup.load_setup_view()
    assert (refused['stage'], [issue['code'] for issue in refused['issues']]) == ('research', ['unknown_driver_fields'])
    body = {'text': json.dumps(research)} if fix == 'import' else {
        'operator_inputs': inputs, 'manual_settings': refused['draft']['manual_settings']}
    with sound_server(tmp_path) as base:
        route = '/setup/research' if fix == 'import' else '/setup/details'
        fixed = json.loads(json_post_with_csrf(base, route, body).read())['setup']
    assert (fixed['stage'], [issue['code'] for issue in fixed['issues']]) == (then, left)


@pytest.mark.parametrize('stereo,row,code,cards', [
    (False, {'role': 'woofer', 'target_id': 'gone:woofer', 'gain_offset_db': -2}, 'manual_target_unknown', ['mono:woofer']),
    (False, {'role': 'mid', 'gain_offset_db': -2}, 'manual_role_unknown', ['mono:woofer']),
    (True, {'role': 'woofer', 'gain_offset_db': -2}, 'manual_target_missing', ['left:woofer', 'right:woofer']),
    (False, {'role': 'tweeter', 'recommended_highpass_hz': 3500, 'gain_offset_db': -6}, 'manual_target_missing',
     ['mono:tweeter']),
], ids=['unknown_target', 'role_unknown', 'role_only_row_for_several_outputs', 'role_only_row_for_one_output'])
def test_setup_shows_the_values_of_a_row_it_cannot_place(tmp_path, monkeypatch, stereo, row, code, cards):
    setup, topology, inputs, _research, path = _stored_setup(tmp_path, monkeypatch, stereo=stereo)
    _store(path, rows=[row])
    declared = {key: value for key, value in row.items() if key not in ('role', 'target_id')}

    refused = setup.load_setup_view()
    assert refused['stage'] == 'details'
    assert [(issue['code'], issue['declared']) for issue in refused['issues']] == [(code, declared)]
    assert refused['draft']['manual_settings']['drivers'] == []
    assert not [target for target in refused['draft']['targets']
                if any(target['values'].get(key) == value for key, value in declared.items())]
    roles = {target['target_id']: target['role'] for target in refused['draft']['targets']}
    typed = [{'target_id': target_id, 'role': roles[target_id], **declared} for target_id in cards]
    setup.save_details({'operator_inputs': inputs, 'manual_settings': {'drivers': typed}})
    assert [issue['code'] for issue in setup.load_setup_view()['issues']] == ['crossover_candidate_missing']
    saved = {saved_row['target_id']: saved_row for saved_row in load_design_draft(topology=topology)['manual_settings']['drivers']}
    assert all(saved[target_id][key] == value for target_id in cards for key, value in declared.items())


def test_setup_clears_refused_research_and_an_unplaced_row_without_losing_a_value(tmp_path, monkeypatch):
    from jasper.active_speaker.declaration.driver_safety import DriverSafetyProfileError

    setup, topology, inputs, research, path = _stored_setup(tmp_path, monkeypatch, stereo=True)
    _store(path, rows=[{'role': 'woofer', 'gain_offset_db': -2}], stale_research=True)

    refused = setup.load_setup_view()
    assert (refused['stage'], [issue['code'] for issue in refused['issues']]) == ('research', ['unknown_driver_fields'])
    with pytest.raises(DriverSafetyProfileError) as caught:
        setup.import_research({'text': json.dumps(research)})
    assert (caught.value.code, caught.value.declared) == ('manual_target_missing', {'gain_offset_db': -2})
    typed = [{'target_id': target_id, 'role': 'woofer', 'gain_offset_db': -2} for target_id in ('left:woofer', 'right:woofer')]
    setup.save_details({'operator_inputs': inputs, 'manual_settings': {'drivers': typed}})
    saved = setup.load_setup_view()
    assert (saved['stage'], saved['issues'], load_design_draft(topology=topology)['driver_research']) == ('research', [], None)
    setup.import_research({'text': json.dumps(research)})
    draft = load_design_draft(topology=topology)
    assert draft['driver_research'] is not None
    assert {row['target_id']: row['gain_offset_db'] for row in draft['manual_settings']['drivers']} == {
        'left:woofer': -2, 'right:woofer': -2}


def test_setup_offers_no_tuning_program_to_a_three_way_speaker(tmp_path, monkeypatch):
    setup, *_ = _stored_setup(tmp_path, monkeypatch, stereo=False)
    monkeypatch.setattr(setup, 'load_output_topology', lambda: mono_output_topology(mode='active_3_way'))
    assert setup.load_setup_view()['programs'] == []


def test_setup_asks_a_normal_speaker_for_its_layout_only_and_keeps_an_active_speakers_drivers(tmp_path, monkeypatch):
    setup, active, _inputs, _research, path = _stored_setup(tmp_path, monkeypatch, stereo=False)
    _store(path, rows=[{'role': 'woofer', 'target_id': 'mono:woofer', 'gain_offset_db': -2}])
    before = setup.load_setup_view()
    assert (before['kind'], [target['target_id'] for target in before['draft']['targets']]) == (
        'active', ['mono:woofer', 'mono:tweeter'])

    normal = _full_range_stereo()
    monkeypatch.setattr(setup, 'load_output_topology', lambda: normal)
    view = setup.load_setup_view()
    assert (view['kind'], view['stage'], view['issues'], view['draft'], view['base_preview']) == (
        'normal', 'tune', [], {'operator_inputs': {}, 'manual_settings': {}, 'targets': []}, {})
    assert [program['id'] for program in view['programs']] == list(programs_for_topology(normal))
    assert [program['id'] for program in view['programs'] if program['next']] == ['room']
    assert not view['applied']['has_previous']
    monkeypatch.setattr(tune_applied, 'load_applied_baseline_profile_state', lambda: {
        'recomposition_snapshot': {'room_correction': {'filters': [1]}}})
    assert not [program for program in setup.load_setup_view()['programs'] if program['next']]
    monkeypatch.setattr(tune_applied, 'load_applied_baseline_profile_state', lambda: None)
    monkeypatch.setattr(tune_applied, 'load_baseline_profile_state', lambda: {
        'status': 'applied', 'previous': {'tune': 'f' * 64, 'at': '2026-12-01T08:30:00Z'}})
    assert setup.load_setup_view()['applied']['has_previous']

    monkeypatch.setattr(setup, 'load_output_topology', lambda: mono_output_topology(mode='full_range_passive'))
    untuned = setup.load_setup_view()
    assert (untuned['kind'], untuned['stage'], untuned['programs'], [issue['code'] for issue in untuned['issues']]) == (
        'normal', 'layout', [], ['speaker_shape_unsupported'])

    monkeypatch.setattr(setup, 'load_output_topology', lambda: active)
    assert setup.load_setup_view() == before


@pytest.mark.parametrize('rows,own_cards', [
    ([], set()),
    ([{'target_id': f'{side}:tweeter', 'role': 'tweeter', 'gain_offset_db': -2} for side in ('left', 'right')], set()),
    ([{'target_id': 'left:tweeter', 'role': 'tweeter', 'gain_offset_db': -2}], {'right:tweeter'}),
    ([{'target_id': 'right:woofer', 'role': 'woofer', 'pad': {'kind': 'direct_db', 'attenuation_db': -3}}], {'right:woofer'}),
], ids=['nothing_typed', 'equal', 'left_only', 'right_only'])
def test_a_pair_shares_a_card_while_its_typed_values_are_equal(tmp_path, monkeypatch, rows, own_cards):
    from tests.active_speaker_fixtures import standard_design_draft
    from tests.web.test_measurement_endpoints import _seed_baseline_apply_environment

    _seed_baseline_apply_environment(monkeypatch, tmp_path)
    topology = build_speaker_layout(mono_output_topology(), dict(layout='stereo', crossover='active', channels=3, cardioid=True))
    save_output_topology(topology)
    (tmp_path / 'design_draft.json').write_text(json.dumps(
        {**standard_design_draft(topology), 'manual_settings': {'drivers': rows}}))
    targets = {target['target_id']: target for target in sound_speaker_setup.load_setup_view()['draft']['targets']}
    outputs = ('woofer', 'tweeter', 'woofer:rear')
    assert {target_id: target.get('same_as') for target_id, target in targets.items()} == {
        **{f'left:{output}': None for output in outputs},
        **{f'right:{output}': None if f'right:{output}' in own_cards else f'left:{output}' for output in outputs}}
    assert {target_id: target['front'] for target_id, target in targets.items() if 'front' in target} == {
        'left:woofer:rear': 'left:woofer'}


def test_a_shared_card_says_that_the_research_differs_until_a_new_import_makes_it_one_set(tmp_path, monkeypatch):
    from tests.active_speaker_fixtures import standard_design_draft
    from tests.web.test_measurement_endpoints import _seed_baseline_apply_environment

    _seed_baseline_apply_environment(monkeypatch, tmp_path)
    topology = build_speaker_layout(mono_output_topology(), dict(layout='stereo', crossover='active', channels=2, cardioid=False))
    save_output_topology(topology)
    draft = standard_design_draft(topology)
    next(row for row in draft['driver_research']['drivers'] if row['target_id'] == 'right:tweeter')['recommended_highpass_hz'] = 3000
    (tmp_path / 'design_draft.json').write_text(json.dumps(draft))

    def tweeters():
        view = sound_speaker_setup.load_setup_view()['draft']
        targets = [target for target in view['targets'] if target['role'] == 'tweeter']
        return [target['target_id'] for target in view['targets'] if 'note' in target], {
            target['values']['recommended_highpass_hz'] for target in targets}

    assert tweeters() == (['left:tweeter'], {2500, 3000})
    sound_speaker_setup.save_details({'operator_inputs': draft['operator_inputs'], 'manual_settings': {}})
    assert tweeters() == (['left:tweeter'], {2500, 3000})
    draft['driver_research']['drivers'] = [row for row in draft['driver_research']['drivers'] if row['target_id'].startswith('left:')]
    sound_speaker_setup.import_research({'text': json.dumps(draft['driver_research'])})
    assert tweeters() == ([], {2500})


@pytest.mark.parametrize('typed,key,code', [
    ({'nominal_impedance_ohm': 0}, 'nominal_impedance_ohm', 'field_not_positive'),
    ({'pad': {'kind': 'series_resistor'}}, 'series_ohm', 'field_required'),
    ({'pad': {'kind': 'direct_db', 'attenuation_db': 3}}, 'attenuation_db', 'pad_attenuation_positive'),
    ({'recommended_highpass_slope_db_per_octave': 24}, 'recommended_highpass_slope_db_per_octave', 'field_required'),
    ({'installation': {'supply_voltage_v': -1}}, 'supply_voltage_v', 'field_not_positive'),
    ({'model': ''}, 'model', 'field_required'),
    ({'driver_spacing_mm': 0}, 'driver_spacing_mm', 'field_not_positive'),
    ({'target_id': 'gone:tweeter'}, '', 'manual_target_unknown'),
], ids=lambda value: value if isinstance(value, str) else '')
def test_a_refused_value_is_named_by_its_card_and_label_and_nothing_is_stored(tmp_path, monkeypatch, typed, key, code):
    from tests.active_speaker_fixtures import standard_design_draft
    from tests.web.test_measurement_endpoints import _seed_baseline_apply_environment

    _seed_baseline_apply_environment(monkeypatch, tmp_path)
    topology = build_speaker_layout(mono_output_topology(), dict(layout='stereo', crossover='active', channels=2, cardioid=False))
    save_output_topology(topology)
    (tmp_path / 'design_draft.json').write_text(json.dumps(standard_design_draft(topology)))
    view = sound_speaker_setup.load_setup_view()
    row = {'target_id': 'right:tweeter', 'role': 'tweeter', **typed}
    models = {target['target_id']: target['model'] for target in view['draft']['targets']}
    if 'model' in typed:
        models['right:tweeter'] = typed['model']
    with pytest.raises(CodedFieldError) as refused:
        sound_speaker_setup.save_details({
            'operator_inputs': {'target_models': models}, 'driver_styles': {'left:tweeter': 'dome_tweeter'},
            'manual_settings': {'drivers': [row], 'driver_spacing_mm': typed.get('driver_spacing_mm')}})
    label = sound_speaker_setup.FIELD_LABELS.get(key, '')
    if key not in ('driver_spacing_mm', ''):
        card = next(target for target in view['draft']['targets'] if target['target_id'] == 'left:tweeter')
        label = f"{card['label']}: {label}"
    assert str(refused.value).startswith(label)
    assert refused.value.code == code
    assert sound_speaker_setup.load_setup_view() == view


def test_setup_opens_a_high_pass_without_its_owner_in_its_driver_card(tmp_path, monkeypatch):
    setup, _topology, inputs, _research, path = _stored_setup(tmp_path, monkeypatch, stereo=False)
    _store(path, rows=[{'role': 'tweeter', 'target_id': 'mono:tweeter', 'required_protection_filters': [
        {'kind': 'highpass', 'cutoff_hz': 5000.0, 'minimum_slope_db_per_octave': 24.0}]}])

    refused = setup.load_setup_view()
    assert (refused['stage'], [issue['code'] for issue in refused['issues']]) == ('details', ['recommended_highpass_missing'])
    manual = refused['draft']['manual_settings']
    assert [row['target_id'] for row in manual['drivers']] == ['mono:tweeter']
    manual['drivers'][0]['recommended_highpass_hz'] = 5000.0
    setup.save_details({'operator_inputs': inputs, 'manual_settings': manual})
    assert [issue['code'] for issue in setup.load_setup_view()['issues']] == ['crossover_candidate_missing']


def test_setup_saves_details_on_a_layout_with_a_subwoofer(tmp_path, monkeypatch):
    from jasper.web import sound_speaker_setup as setup

    topology = mono_output_topology(mode='full_range_passive', with_subwoofer=True)
    monkeypatch.setenv('JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE', str(tmp_path / 'draft.json'))
    monkeypatch.setattr(setup, 'load_output_topology', lambda: topology)
    monkeypatch.setattr(tune_applied, 'load_applied_baseline_profile_state', lambda: None)
    monkeypatch.setattr(setup.setup_steps, 'load_commissioning_view', lambda topology: {
        'programs': programs_for_topology(topology), 'applied_profile': {'stands': False},
        'driver_values': {'complete': False}, 'review': {'issues': []}})
    view = setup.load_setup_view()
    rows = [{'target_id': target['target_id'], 'role': target['role'], 'gain_offset_db': -1}
            for target in view['draft']['targets']]
    setup.save_details({'operator_inputs': {'full_range': 'Example F8'}, 'manual_settings': {'drivers': rows}})
    saved = setup.load_setup_view()['draft']['manual_settings']['drivers']
    assert [row['target_id'] for row in saved] == [row['target_id'] for row in rows]


@pytest.mark.parametrize('style', ['', 'compression_driver'])
def test_setup_partial_details_return_research_action_without_measurement_errors(tmp_path, monkeypatch, style):
    from jasper.web import sound_speaker_setup as setup
    from tests.active_speaker.declaration.test_driver_safety import _operator_inputs

    topology = mono_output_topology()
    target = topology.speaker_groups[0].channels[1].target_id(topology.speaker_groups[0].id)
    saved_layouts = []
    def save_layout(raw):
        nonlocal topology
        topology = type(topology).from_mapping(raw['output_topology'])
        saved_layouts.append(topology)
        return {'save': {'status': 'saved'}}
    monkeypatch.setattr(sound_active_speaker, '_save_output_topology_payload', save_layout)
    monkeypatch.setenv('JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE', str(tmp_path / 'draft.json'))
    monkeypatch.setattr(setup, 'load_output_topology', lambda: topology)
    monkeypatch.setattr(tune_applied, 'load_applied_baseline_profile_state', lambda: None)
    monkeypatch.setattr(setup.setup_steps, 'load_commissioning_view', lambda topology: {
        'programs': programs_for_topology(topology),
        'applied_profile': {'stands': False}, 'driver_values': {'complete': False},
        'review': {'issues': [{'severity': 'blocker', 'code': 'crossover_preview_not_ready', 'message': 'x'}]},
    })
    setup.save_details({
        'operator_inputs': _operator_inputs(), 'manual_settings': {}, 'driver_styles': {target: style},
    })
    view = setup.load_setup_view()
    assert view['stage'] == 'research'
    assert view['draft']['prompt']
    assert len(saved_layouts) == bool(style)
    assert view['draft']['targets'][1]['driver_style'] == (style or None)
    assert view['issues'] == []
    assert [p['id'] for p in view['programs']] == ['speaker', 'bass', 'room']


@pytest.mark.parametrize('shape,rear_woofer_db,steps', [
    (dict(tweeter_peak=None, sensitivities={'woofer': 84.0}), None, [('driver_sensitivity_undeclared', 'details')]),
    (dict(tweeter_peak=None, sensitivities={'woofer': 84.0, 'tweeter': 100.0}), 85.0,
     [('driver_sensitivity_undeclared', 'details')]),
    (dict(declared=False), None, [('woofer:frequency_limits_missing', 'research'), ('tweeter:required_highpass_missing', 'details')]),
], ids=['tweeter_sensitivity_undeclared', 'woofer_outputs_disagree', 'frequency_limits_missing'])
def test_a_speaker_in_use_lists_what_the_run_door_refuses(monkeypatch, shape, rear_woofer_db, steps):
    """Each step once, with the card that solves it, before a run opens (ADR-0323 §2, ADR-0382)."""
    topology, profile, _targets = _profile_and_targets(rear=True, **shape)
    if rear_woofer_db is not None:
        next(t for t in profile['targets'] if t['target_id'].endswith(':rear'))['effective_sensitivity_db_2v83_1m'] = rear_woofer_db
    monkeypatch.setattr('jasper.active_speaker.declaration.draft.load_design_draft',
                        lambda path=None, *, topology=None, computed=True: {'driver_safety_profile': profile} if computed else {})
    monkeypatch.setattr(speaker_inputs, 'ensure_crossover_preview_ready', lambda draft: None)
    monkeypatch.setattr(commission_preset, 'resolve_commission_preset', lambda topology, preview: epique_preset())
    with pytest.raises(CrossoverV2Refused) as refused:
        speaker_inputs.resolve_conductor_context(
            {'active': True, 'targets': {'drivers': active_driver_targets(topology)}}, topology=topology)
    monkeypatch.setattr(sound_speaker_setup, 'load_output_topology', lambda: topology)
    monkeypatch.setattr('jasper.active_speaker.tune.applied.load_applied_baseline_profile_state', lambda: None)
    monkeypatch.setattr(sound_speaker_setup.setup_steps, 'load_commissioning_view', lambda topology: {
        'programs': programs_for_topology(topology), 'applied_profile': {'stands': True, 'disclosures': []},
        'driver_values': {'complete': True}, 'review': {'ready': True, 'issues': []}, 'next_action': {'program': 'rear'}})
    view = sound_speaker_setup.load_setup_view()
    assert [program['id'] for program in view['programs'] if program['next']] == ['rear']
    assert (view['stage'], [(issue['code'], issue['card']) for issue in view['issues']]) == ('tune', steps)
    if refused.value.issues:
        assert all(target['label'] in view['issues'][0]['message'] for target in view['draft']['targets'])
        assert not [entry for entry in view['issues'] for target in profile['targets'] if target['target_id'] in entry['message']]
    else:
        assert view['issues'][0]['message'] == str(refused.value)


def _open_with_review(monkeypatch, applied, review, layers=(), rear_source=None):
    topology, profile, _targets = _profile_and_targets(rear=True)
    typed = {'operator_inputs': {'target_models': {target['target_id']: 'Model' for target in sound_speaker_setup.driver_research_targets(topology)}}}
    monkeypatch.setattr('jasper.active_speaker.declaration.draft.load_design_draft',
                        lambda path=None, *, topology=None, computed=True: {'driver_safety_profile': profile} if computed else typed)
    monkeypatch.setattr(sound_speaker_setup, 'load_output_topology', lambda: topology)
    monkeypatch.setattr('jasper.active_speaker.tune.applied.load_applied_baseline_profile_state', lambda: None)
    monkeypatch.setattr('jasper.active_speaker.tune.applied.applied_layers',
                        lambda profile: {name: name in layers for name in ('speaker', 'rear', 'bass', 'room')})
    monkeypatch.setattr(sound_speaker_setup, '_cardioid_view', lambda topology, profile: {'applied': {'source': rear_source}})
    monkeypatch.setattr(sound_speaker_setup.setup_steps, 'load_commissioning_view', lambda topology: {
        'applied_profile': applied, 'driver_values': {'complete': True}, 'review': review})
    view = sound_speaker_setup.load_setup_view()
    return view['stage'], [(issue['code'], issue['card']) for issue in view['issues']]


@pytest.mark.parametrize('ready,changed,layers,rear_source,asks', [
    (True, False, [], None, False), (False, True, ['speaker', 'room'], None, True), (True, True, [], None, True),
    # A save removes a measured layer, so a small change does not ask for one.
    (True, True, ['room'], None, False), (True, True, ['rear'], 'measured', False), (True, True, ['rear'], 'geometry', True),
])
def test_a_speaker_that_plays_its_earlier_setup_asks_for_a_save(monkeypatch, ready, changed, layers, rear_source, asks):
    assert _open_with_review(
        monkeypatch, {'stands': True, 'disclosures': [{'code': 'changed'}] * changed}, {'ready': ready, 'issues': []}, layers, rear_source,
    ) == ('tune', [('earlier_setup_plays', 'starting')] * asks)


def _typed_details(outputs, tweeter, minimum_hz, hz):
    values = {'mid': {'recommended_highpass_hz': 300, 'required_protection_filters': [
        {'kind': 'lowpass', 'cutoff_hz': 5000, 'minimum_slope_db_per_octave': 24}]}, 'tweeter': {'recommended_highpass_hz': minimum_hz}}
    roles = [role for role in ('woofer', 'mid', 'tweeter') if role in outputs.values()]
    return {
        'operator_inputs': {'target_models': {output: tweeter if role == 'tweeter' else 'Old' for output, role in outputs.items()}},
        'manual_settings': {
            'drivers': [{'target_id': output, 'role': role, **values.get(role, {})} for output, role in outputs.items()],
            'crossover_candidates': [
                {'between_roles': list(pair), 'frequency_hz': fc, 'filter_type': 'Linkwitz-Riley', 'slope_db_per_octave': 24}
                for pair in zip(roles, roles[1:]) if (fc := 500 if pair[1] == 'mid' else hz)]}}


@pytest.mark.parametrize('shape,research', [(TWO_WAY, ['woofer:frequency_limits_missing']), (THREE_WAY, [])], ids=['two_way', 'three_way'])
def test_the_typed_values_of_a_new_driver_ask_for_the_save_before_the_research(tmp_path, monkeypatch, shape, research):
    """The speaker plays the old crossover until the save, also below the minimum of the new driver."""
    from tests.web.test_measurement_endpoints import _FakeApplyCam

    monkeypatch.setattr(sound_active_speaker, 'trigger_reconcile', lambda **_: {'ok': True})
    _topology, outputs = _active_setup(tmp_path, monkeypatch, shape)

    def steps(tweeter, minimum_hz=None, hz=None):
        sound_speaker_setup.save_details(_typed_details(outputs, tweeter, minimum_hz, hz))
        view = sound_speaker_setup.load_setup_view()
        return view['stage'], [issue['code'] for issue in view['issues']]

    assert steps('Old', 2000, 2500) == ('apply', [])
    assert sound_speaker_setup.apply_draft(_FakeApplyCam)['status'] == 'applied'
    assert steps('Old', 2000, 2500) == ('tune', research)
    assert steps('Old', 2000, 2600) == ('tune', ['earlier_setup_plays', *research])
    for typed, lacks in [((), ['tweeter:required_highpass_missing', 'crossover_candidate_missing']),
                         ((None, 4000), ['tweeter:required_highpass_missing']),
                         ((3500, 2500), ['crossover_below_declared_protection_floor'])]:
        assert steps('New', *typed) == ('tune', [*research, *lacks, 'earlier_setup_plays'])
    assert steps('New', 3500, 4000) == ('tune', ['earlier_setup_plays', *research])


@pytest.mark.parametrize('typed', [True, False], ids=['typed', 'researched'])
@pytest.mark.parametrize('before,after', [
    (THREE_WAY, TWO_WAY), (('stereo', 3, False), PAIR), (('stereo', 3, True), PAIR), (TWO_WAY, PAIR), (PAIR, TWO_WAY)])
def test_after_a_layout_change_the_page_names_what_the_save_refuses(tmp_path, monkeypatch, before, after, typed):
    from tests.active_speaker_fixtures import research_design_draft, standard_driver_research
    from tests.web.test_measurement_endpoints import _FakeApplyCam

    def type_values(topology):
        outputs = {channel.target_id(group.id): channel.role for group in topology.speaker_groups for channel in group.channels}
        sound_speaker_setup.save_details(_typed_details(outputs, 'Old' if typed else 'F110M-8', 2000, 2500))

    def load_research(topology):
        research = standard_driver_research()
        if any(group.mode == 'active_3_way' for group in topology.speaker_groups):
            research['drivers'].insert(1, {'role': 'mid', 'model': 'M', 'recommended_highpass_hz': 300, 'required_protection_filters': [
                {'kind': 'lowpass', 'cutoff_hz': 5000, 'minimum_slope_db_per_octave': 24}]})
            research['crossover_candidates'] = [{**research['crossover_candidates'][0], 'between_roles': roles, 'frequency_hz': hz}
                                                for roles, hz in ((['woofer', 'mid'], 500), (['mid', 'tweeter'], 2500))]
        (tmp_path / 'design_draft.json').write_text(json.dumps(research_design_draft(topology, research)))

    def view_and_save():
        view = sound_speaker_setup.load_setup_view()
        try:
            saved = sound_speaker_setup.apply_draft(_FakeApplyCam)['status'] == 'applied'
        except (CodedFieldError, CommissionPresetResolutionError):
            saved = False
        return view['stage'], [issue['code'] for issue in view['issues']], saved

    monkeypatch.setattr(sound_active_speaker, 'trigger_reconcile', lambda **_: {'ok': True})
    topology, _outputs = _active_setup(tmp_path, monkeypatch, before)
    (type_values if typed else load_research)(topology)
    assert sound_speaker_setup.apply_draft(_FakeApplyCam)['status'] == 'applied'
    monkeypatch.setenv('JASPER_CAMILLA_STATEFILE', str(tmp_path / 'statefile.yml'))
    (tmp_path / 'statefile.yml').write_text(f"config_path: {tmp_path / 'active_speaker_parked.yml'}\n")
    topology = build_speaker_layout(topology, dict(zip(('layout', 'channels', 'cardioid'), after), crossover='active'))
    save_output_topology(topology)
    stage, codes, saved = view_and_save()
    assert saved == (stage == 'apply' and not codes)
    if not saved:
        type_values(topology)
        assert view_and_save() == ('apply', [], True)


@pytest.mark.parametrize('typed_hz,asks', [(2137.456, False), (2137.46, False), (2138, True)])
def test_the_page_asks_for_no_save_of_the_crossover_that_plays(monkeypatch, typed_hz, asks):
    region = {'lower_driver': 'woofer', 'upper_driver': 'tweeter', 'fc_hz': 2137.456, 'target_type': 'LinkwitzRiley', 'order': 4}
    draft = {'manual_settings': {'crossover_candidates': [
        {'between_roles': ['woofer', 'tweeter'], 'frequency_hz': typed_hz, 'filter_type': 'LR', 'slope_db_per_octave': 24}]}}
    assert sound_speaker_setup._holds_another_crossover(
        draft, {'recomposition_snapshot': {'preset': {'crossover_regions': [region]}}}) == asks


def test_outputs_with_a_gap_lead_to_the_layout_card(tmp_path, monkeypatch):
    topology, outputs = _active_setup(tmp_path, monkeypatch, TWO_WAY)
    raw = topology.to_dict()
    raw['speaker_groups'][0]['channels'][1]['physical_output_index'] = 3
    save_output_topology(OutputTopology.from_mapping(raw))
    sound_speaker_setup.save_details(_typed_details(outputs, 'Old', 2000, 2500))
    view = sound_speaker_setup.load_setup_view()
    assert (view['stage'], view['issues'][0]['code'], view['issues'][0]['card']) == ('apply', 'crossover_preview_outputs_gap', 'layout')


@pytest.mark.parametrize('stored', ['{', '[]'])
def test_an_unreadable_draft_asks_for_the_driver_details(tmp_path, monkeypatch, stored):
    from tests.web.test_measurement_endpoints import _FakeApplyCam

    monkeypatch.setattr(sound_active_speaker, 'trigger_reconcile', lambda **_: {'ok': True})
    _topology, outputs = _active_setup(tmp_path, monkeypatch, THREE_WAY)
    sound_speaker_setup.save_details(_typed_details(outputs, 'Old', 2000, 2500))
    assert sound_speaker_setup.apply_draft(_FakeApplyCam)['status'] == 'applied'
    (tmp_path / 'design_draft.json').write_text(stored)
    view = sound_speaker_setup.load_setup_view()
    assert (view['stage'], [issue['card'] for issue in view['issues']]) == ('details', ['details'])


@pytest.mark.parametrize('lacks,blocker', [
    ('minimum', 'tweeter:required_highpass_missing'), ('crossover', 'crossover_candidate_missing'),
    ('margin', 'crossover_below_declared_protection_floor'),
])
def test_the_apply_stage_says_each_blocker_once_and_names_what_is_missing(tmp_path, monkeypatch, lacks, blocker):
    from tests.active_speaker_fixtures import research_design_draft, standard_driver_research
    from tests.web.test_measurement_endpoints import _seed_baseline_apply_environment

    _seed_baseline_apply_environment(monkeypatch, tmp_path)
    topology = build_speaker_layout(mono_output_topology(), dict(layout='stereo', crossover='active', channels=2, cardioid=False))
    save_output_topology(topology)
    research = standard_driver_research()
    if lacks == 'minimum':
        del research['drivers'][1]['recommended_highpass_hz']
    elif lacks == 'margin':
        research['drivers'][1]['recommended_highpass_hz'] = 3000
    else:
        research['crossover_candidates'] = []
    (tmp_path / 'design_draft.json').write_text(json.dumps(research_design_draft(topology, research)))
    view = sound_speaker_setup.load_setup_view()
    assert view['stage'] == 'apply'
    # The page draws its crossover field from these two.
    assert [row['frequency_hz'] for row in view['draft']['researched_crossovers']] == [
        row['frequency_hz'] for row in research['crossover_candidates']]
    assert view['draft']['labels']['frequency_hz']
    # What the save refuses comes before what a measurement lacks.
    assert [(issue['code'], issue['card'], issue['severity']) for issue in view['issues']] == [
        (blocker, 'details', 'blocker'), ('woofer:frequency_limits_missing', 'research', 'blocker')]


def test_setup_apply_uses_declared_base_instead_of_the_incumbent(tmp_path, monkeypatch):
    from jasper.web import sound_speaker_setup as setup
    from tests.web.test_measurement_endpoints import _seed_baseline_apply_environment

    _seed_baseline_apply_environment(monkeypatch, tmp_path)
    seen = []
    async def apply(**kwargs):
        seen.append(kwargs['candidate'])
        return {'status': 'applied'}
    monkeypatch.setattr(sound_active_speaker, '_active_speaker_baseline_profile_apply_payload', apply)
    assert setup.apply_draft(lambda: None)['status'] == 'applied'
    assert seen[0].analysis['measurement_status'] == 'unmeasured'
    assert not seen[0].linearization


def test_speaker_setup_browser_contract():
    if _NODE is None:
        pytest.skip("node not on PATH")
    result = subprocess.run([_NODE, str(Path(__file__).parents[1] / 'js/speaker_setup_test.mjs')], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('path,writer', [('/setup/save-layout', '_save_output_topology_payload'),
                                      ('/setup/reset', '_reset_output_topology_payload')])
def test_setup_routes_call_the_existing_sync_topology_writer(tmp_path, monkeypatch, path, writer):
    """Only the reset forgets the stored run, whose failure the measure page shows."""
    from jasper.active_speaker.run import state as run_state
    from jasper.web import sound_speaker_setup as setup

    async def audio_operation():
        return {'status': 'saved'}
    def save(raw):
        return asyncio.run(audio_operation())
    monkeypatch.setattr(sound_active_speaker, writer, save)
    monkeypatch.setattr(setup, 'load_setup_view', lambda: {'stage': 'details'})
    monkeypatch.setattr(run_state, "STATE_PATH", tmp_path / 'v2_state.json')
    run_state.save({'session_id': 'old-speaker', 'failure': {'code': 'capture_timeout'}})
    with sound_server(tmp_path) as base:
        response = json.loads(json_post_with_csrf(base, path, {}).read())
    assert response['result']['status'] == 'saved'
    assert response['setup']['stage'] == 'details'
    assert (run_state.load() is None) is (path == '/setup/reset')


def test_a_refused_layout_save_reaches_the_page_with_its_code(monkeypatch, tmp_path: Path):
    register_passive_only_dac(monkeypatch)
    with sound_server(tmp_path) as base:
        resp = json_post_with_csrf(
            base,
            "/setup/save-layout",
            {"output_topology": _no_lane_topology_payload(active=True)},
            expect_status=400,
        )
        payload = json.loads(resp.read().decode("utf-8"))

    assert payload["code"] == "dac_no_active_lane"
    assert not (tmp_path / "output_topology.json").exists()


def test_a_refused_reset_keeps_the_stored_run(tmp_path, monkeypatch):
    """A reset that fails before it clears anything (audio could not stop) keeps the run."""
    from jasper.active_speaker.run import state as run_state
    from jasper.web import sound_speaker_setup as setup

    def refuse(raw):
        raise RuntimeError("audio stop failed")
    monkeypatch.setattr(sound_active_speaker, '_reset_output_topology_payload', refuse)
    monkeypatch.setattr(run_state, "STATE_PATH", tmp_path / 'v2_state.json')
    run_state.save({'session_id': 'old-speaker', 'failure': {'code': 'capture_timeout'}})
    with pytest.raises(RuntimeError):
        setup.reset({})
    assert run_state.load() is not None


def _cardioid_layout():
    return build_speaker_layout(mono_output_topology(), dict(layout='mono', crossover='active', channels=3, cardioid=True))


_CABINET = {'cabinet_width_m': 0.2, 'cabinet_height_m': 0.35, 'cabinet_depth_m': 0.22, 'toe_in_degrees': 0.0}


@pytest.mark.parametrize('stored,rear_on,missing', [
    (json.dumps(_CABINET), True, []),
    (json.dumps({**_CABINET, 'cabinet_depth_m': None}), False, ['Cabinet depth (mm)']),
    (None, False, ['Cabinet width (mm)', 'Cabinet height (mm)', 'Cabinet depth (mm)', 'Toe-in (degrees)']),
    ('{', False, []),
], ids=['sizes', 'one_size_missing', 'no_file', 'unreadable'])
def test_save_to_speaker_plays_the_computed_cardioid_or_keeps_the_rear_muted(tmp_path, monkeypatch, stored, rear_on, missing):
    """Save is never refused for the cabinet, and the page says what plays (ADR-0509)."""
    from jasper.active_speaker.tune.applied import load_applied_baseline_profile_state
    from tests.active_speaker_fixtures import standard_design_draft
    from tests.web.test_measurement_endpoints import _FakeApplyCam, _seed_baseline_apply_environment

    _seed_baseline_apply_environment(monkeypatch, tmp_path)
    topology = _cardioid_layout()
    save_output_topology(topology)
    (tmp_path / 'design_draft.json').write_text(json.dumps(standard_design_draft(topology)))
    monkeypatch.setattr(geometry_rig, 'DEFAULT_PATH', str(tmp_path / 'geometry.json'))
    if stored is not None:
        (tmp_path / 'geometry.json').write_text(stored)
    monkeypatch.setattr('jasper.active_speaker.tune.apply.candidate.validate_camilla_config',
                        lambda path: CamillaConfigValidationResult(ValidationStatus.VALID, str(path)))
    monkeypatch.setattr('jasper.sound.settings.saved_sound_layers', lambda: ([], 0.0))
    monkeypatch.setattr(sound_active_speaker, 'trigger_reconcile', lambda **_kwargs: {'ok': True})
    async def auto(command):
        return {'mode': 'auto'}
    monkeypatch.setattr(sound_active_speaker, 'mux_socket_command', auto)
    monkeypatch.setattr('jasper.camilla.client.primary_controller', _FakeApplyCam)

    before = sound_speaker_setup.load_setup_view()['cardioid']
    with sound_server(tmp_path) as base:
        answer = json.loads(json_post_with_csrf(base, '/setup/apply', {}).read())
    after = answer['setup']

    assert (answer['result']['status'], after['stage']) == ('applied', 'tune')
    assert before['declared'] == {'on': rear_on, 'missing': missing}
    assert (before['applied']['on'], after['cardioid']['applied']) == (
        False, {'on': rear_on, 'source': 'geometry' if rear_on else None, 'stale': False})
    if rear_on:
        geometry_rig.DeclaredGeometry(**{**_CABINET, 'cabinet_depth_m': 0.3}).save(tmp_path / 'geometry.json')
        assert sound_speaker_setup.load_setup_view()['cardioid']['applied']['stale']
        muted = load_applied_baseline_profile_state()
        muted['recomposition_snapshot']['rear_calibration']['rear_muted'] = True
        assert not sound_speaker_setup._cardioid_view(topology, muted)['applied']['on']


@pytest.mark.parametrize('layout,cabinet,placement,unused', [
    (lambda: mono_output_topology(mode='full_range_passive'), [], [],
     {'speaker_height_m', 'mic_height_m', 'distance_m', 'ceiling_height_m', 'cabinet_width_m', 'cabinet_height_m'}),
    (mono_output_topology, [], ['speaker_height_m', 'mic_height_m', 'distance_m'], {'cabinet_width_m', 'cabinet_height_m'}),
    (_cardioid_layout, ['cabinet_width_m', 'cabinet_height_m', 'cabinet_depth_m', 'toe_in_degrees'],
     ['speaker_height_m', 'mic_height_m', 'distance_m'], set()),
], ids=['normal', 'active', 'cardioid'])
def test_setup_placement_declares_the_rig_through_its_one_writer(tmp_path, monkeypatch, layout, cabinet, placement, unused):
    path = tmp_path / 'measurement_geometry.json'
    path.write_text(json.dumps({'speaker_height_m': 0.95, 'mic_height_m': 1.2, 'distance_m': 1.0, 'front_wall_m': 0.5}))
    monkeypatch.setattr(geometry_rig, 'DEFAULT_PATH', str(path))
    def view():
        return sound_speaker_setup._geometry_view(layout())
    monkeypatch.setattr(sound_speaker_setup, 'load_setup_view', lambda: {'geometry': view()})
    retired = view()
    assert retired['issue']['code'] == geometry_rig.DECLARED_GEOMETRY_UNREADABLE
    assert retired['values'] == {'speaker_height_m': 0.95, 'mic_height_m': 1.2, 'distance_m': 1.0}
    fields = {field.name for field in dataclass_fields(geometry_rig.DeclaredGeometry)} - unused
    assert set(retired['fields']) == fields
    typed = {'ceiling_height_m': 2.4, 'side_wall_m': 0.8,
             'cabinet_back_wall_m': 0.2, 'cabinet_depth_m': 0.33, 'cabinet_width_m': 0.2, 'cabinet_height_m': 0.35,
             'toe_in_degrees': 10.0}
    rig = {**retired['values'], **typed}
    with sound_server(tmp_path) as base:
        saved = json.loads(json_post_with_csrf(base, '/setup/geometry', typed).read())
        json_post_with_csrf(base, '/setup/geometry', {'cabinet_depth_m': 0}, expect_status=400)
        assert geometry_rig.load_declared_geometry(path).to_dict() == rig
        json_post_with_csrf(base, '/setup/geometry', {'side_wall_m': None})
    assert saved['setup']['geometry'] == {
        'fields': {name: sound_speaker_setup.GEOMETRY_FIELDS[name] for name in fields}, 'cabinet_fields': cabinet,
        'millimetre_fields': list(sound_speaker_setup.MILLIMETRE_FIELDS),
        'placement_fields': placement, 'values': rig}
    assert geometry_rig.load_declared_geometry(path).to_dict() == {k: v for k, v in rig.items() if k != 'side_wall_m'}
