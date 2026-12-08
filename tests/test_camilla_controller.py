# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import ast
import asyncio
import contextlib
import logging
import sys
import threading
import time
import types
from pathlib import Path

import pytest

import jasper.audio_control.camilla as camilla_module
from jasper.audio_control.camilla import (
    CAMILLA_ATTEMPT_BUDGET_S,
    CAMILLA_FAILURE_MEMORY_S,
    CAMILLA_OPERATION_TIMEOUT_S,
    CamillaController,
    CamillaUnavailable,
    crossover_controller,
    primary_controller,
)
from jasper.dsp_control.camilla_config_contract import VolumeLimitViolation
from jasper.dsp_control.dsp_apply import (
    CamillaConfigValidationResult,
    DspApplyError,
    ValidationStatus,
    apply_dsp_config,
)
from jasper.platform.volume_latch import duck_release_target_db

from ._async_wait import wait_signalled
from ._log_events import event_field_maps, event_fields, event_records


# Every controller graph door demands a declared 0 dB ceiling (NN-1,
# ADR-0313), so a test graph has to carry one to reach the fake client.
CEILING_GRAPH = "---\ndevices:\n  volume_limit: 0.0\nfilters: {}\n"
LOUD_GRAPH = "---\ndevices:\n  volume_limit: 6.0\nfilters: {}\n"


class _FakeVolume:
    def __init__(self, ops: list[str]) -> None:
        self.values: list[float] = []
        self.mutes: list[bool] = []
        self.muted = False
        self._ops = ops

    def main_volume(self) -> float:
        return self.values[-1] if self.values else 0.0

    def main_mute(self) -> bool:
        return self.muted

    def set_main_volume(self, value: float) -> None:
        self.values.append(float(value))
        self._ops.append(f"vol={value:g}")

    def set_main_mute(self, value: bool) -> None:
        self.muted = bool(value)
        self.mutes.append(bool(value))
        self._ops.append(f"mute={self.muted}")


class _FakeClient:
    def __init__(
        self,
        active_raw_value: str | None = None,
        playback_peak_value: list[float | None] | None = None,
        playback_rms_value: list[float | None] | None = None,
    ) -> None:
        self.ops: list[str] = []
        self.volume = _FakeVolume(self.ops)
        self.config = self
        self.general = self
        self.levels = self
        self.active_raw_values: list[str] = []
        self.active_raw_value = active_raw_value
        self.playback_peak_value = playback_peak_value
        self.playback_rms_value = playback_rms_value
        self.queries: list[tuple[str, object]] = []
        self.file_paths: list[str] = []
        self.reload_count = 0

    def set_active_raw(self, value: str) -> None:
        self.active_raw_values.append(value)
        self.ops.append("set_active_raw")

    def active_raw(self):
        return self.active_raw_value

    def playback_peak(self):
        return self.playback_peak_value

    def playback_rms(self):
        return self.playback_rms_value

    def set_file_path(self, path: str) -> None:
        self.file_paths.append(path)
        self.ops.append("set_file_path")

    def reload(self) -> None:
        self.reload_count += 1
        self.ops.append("reload")

    def query(self, command: str, *, arg=None):
        self.queries.append((command, arg))
        self.ops.append(f"query:{command}")
        return None


@pytest.fixture(autouse=True)
def _instant_graph_mutation_duck(monkeypatch):
    """Every graph mutation holds a duck for the Camilla volume ramp. Tests
    that are not about the fade itself should not pay that wall time."""
    monkeypatch.setattr(camilla_module, "MAIN_VOLUME_RAMP_SETTLE_S", 0.0)


def _controller(fake: _FakeClient, tmp_path: Path | None = None) -> CamillaController:
    cam = CamillaController("127.0.0.1", 1234)
    if tmp_path is not None:
        cam._graph_mutation_lock_path = tmp_path / ".dsp_apply.lock"

    async def call(fn):
        return fn(fake)

    cam._call = call  # type: ignore[method-assign]
    return cam


def test_crossover_controller_defaults_to_camilla2_port(monkeypatch):
    # No env set -> the camilla#2 (endpoint-crossover) defaults: loopback,
    # port 1235 (distinct from camilla#1's 1234).
    monkeypatch.delenv("JASPER_CAMILLA2_HOST", raising=False)
    monkeypatch.delenv("JASPER_CAMILLA2_PORT", raising=False)
    cam = crossover_controller()
    assert isinstance(cam, CamillaController)
    assert cam._host == "127.0.0.1"
    assert cam._port == 1235


def test_primary_controller_defaults_and_honors_env(monkeypatch):
    monkeypatch.delenv("JASPER_CAMILLA_HOST", raising=False)
    monkeypatch.delenv("JASPER_CAMILLA_PORT", raising=False)
    default = primary_controller()
    assert default._host == "127.0.0.1"
    assert default._port == 1234

    monkeypatch.setenv("JASPER_CAMILLA_HOST", "10.0.0.8")
    monkeypatch.setenv("JASPER_CAMILLA_PORT", "1288")
    overridden = primary_controller()
    assert overridden._host == "10.0.0.8"
    assert overridden._port == 1288


def test_crossover_controller_honors_env_overrides(monkeypatch):
    monkeypatch.setenv("JASPER_CAMILLA2_HOST", "10.0.0.9")
    monkeypatch.setenv("JASPER_CAMILLA2_PORT", "1299")
    cam = crossover_controller()
    assert cam._host == "10.0.0.9"
    assert cam._port == 1299


async def test_set_volume_db_clamps_positive_gain_to_zero(caplog):
    """NN-1's runtime ceiling, and the greppable proof that it fired."""
    fake = _FakeClient()
    cam = _controller(fake)
    caplog.set_level("WARNING", logger=camilla_module.__name__)

    assert await cam.set_volume_db(6.0)

    assert fake.volume.values == [0.0]
    (record,) = event_records(caplog, "camilla.main_volume_clamped")
    assert record.levelno == logging.WARNING
    fields = event_fields(caplog, "camilla.main_volume_clamped")
    assert float(fields["requested_db"]) == 6.0
    assert float(fields["clamped_db"]) == 0.0


async def test_set_volume_db_rejects_non_finite_best_effort():
    fake = _FakeClient()
    cam = _controller(fake)

    assert await cam.set_volume_db(float("nan"), best_effort=True) is False

    assert fake.volume.values == []


async def test_set_volume_db_rejects_non_finite_strict():
    fake = _FakeClient()
    cam = _controller(fake)

    with pytest.raises(ValueError):
        await cam.set_volume_db(float("inf"))


async def test_set_main_mute_forwards_boolean_to_camilla():
    fake = _FakeClient()
    cam = _controller(fake)

    assert await cam.set_main_mute(True)
    assert await cam.set_main_mute(False)

    assert fake.volume.mutes == [True, False]


async def test_set_active_config_raw_uploads_without_file_path_reload(tmp_path):
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)

    assert await cam.set_active_config_raw(CEILING_GRAPH)

    assert fake.active_raw_values == [CEILING_GRAPH]
    assert fake.queries == []


async def test_set_active_config_raw_rejects_empty_config():
    fake = _FakeClient()
    cam = _controller(fake)

    assert await cam.set_active_config_raw("", best_effort=True) is False

    assert fake.active_raw_values == []


async def test_get_active_config_raw_returns_running_graph_yaml():
    fake = _FakeClient(active_raw_value="---\nfilters: {}\n")
    cam = _controller(fake)

    # Reads the RUNNING graph (active_raw), the read-back counterpart to
    # set_active_config_raw — distinct from the persisted config file path.
    assert await cam.get_active_config_raw() == "---\nfilters: {}\n"


async def test_get_active_config_raw_none_when_no_active_config():
    fake = _FakeClient(active_raw_value=None)
    cam = _controller(fake)

    assert await cam.get_active_config_raw() is None


async def test_get_playback_peak_all_returns_full_channel_list_untruncated():
    # Every channel Camilla reports passes through in order, unlike the
    # stereo-pair truncation `_level_pair` does for `get_playback_rms`.
    fake = _FakeClient(playback_peak_value=[-3.0, -6.0, -9.0, -12.0])
    cam = _controller(fake)

    assert await cam.get_playback_peak_all() == [-3.0, -6.0, -9.0, -12.0]


async def test_get_playback_rms_all_returns_full_channel_list_untruncated():
    # Same contract as get_playback_peak_all — and the reason /state can show
    # all four drivers of an active-crossover box instead of the front pair.
    fake = _FakeClient(playback_rms_value=[-108.03, -1000.0, -108.03, -1000.0])
    cam = _controller(fake)

    assert await cam.get_playback_rms_all() == [-108.03, -1000.0, -108.03, -1000.0]


async def test_get_playback_rms_all_missing_data_returns_empty_list():
    fake = _FakeClient(playback_rms_value=None)
    cam = _controller(fake)

    assert await cam.get_playback_rms_all() == []


async def test_get_playback_rms_all_best_effort_returns_none_when_unavailable():
    fake = _FakeClient()
    cam = _controller(fake)

    async def call(fn):
        raise CamillaUnavailable("offline")

    cam._call = call  # type: ignore[method-assign]

    assert await cam.get_playback_rms_all(best_effort=True) is None


async def test_get_playback_peak_all_missing_data_returns_empty_list():
    # List analog of _level_pair's (-inf, -inf) sentinel pair.
    fake = _FakeClient(playback_peak_value=None)
    cam = _controller(fake)

    assert await cam.get_playback_peak_all() == []


async def test_get_playback_peak_all_normalizes_per_channel_none_to_negative_infinity():
    fake = _FakeClient(playback_peak_value=[-3.0, None, -9.0])
    cam = _controller(fake)

    assert await cam.get_playback_peak_all() == [-3.0, float("-inf"), -9.0]


async def test_get_playback_peak_all_best_effort_returns_none_when_unavailable():
    fake = _FakeClient()
    cam = _controller(fake)

    async def call(fn):
        raise CamillaUnavailable("offline")

    cam._call = call  # type: ignore[method-assign]

    assert await cam.get_playback_peak_all(best_effort=True) is None


async def test_get_playback_peak_all_raises_when_not_best_effort():
    fake = _FakeClient()
    cam = _controller(fake)

    async def call(fn):
        raise CamillaUnavailable("offline")

    cam._call = call  # type: ignore[method-assign]

    with pytest.raises(CamillaUnavailable):
        await cam.get_playback_peak_all()


async def test_patch_config_uses_camilla_query_escape_hatch(tmp_path):
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)

    patch = {"filters": {"sound_simple_bass": {"parameters": {"gain": 1.5}}}}

    assert await cam.patch_config(patch)

    assert fake.queries == [("PatchConfig", patch)]


async def test_every_graph_door_refuses_a_config_above_the_hearing_ceiling(
    tmp_path: Path, caplog,
) -> None:
    """NN-1 holds at the controller, not only inside ``apply_dsp_config``'s
    file transaction: each door asks the one rule before it mutates anything,
    and the refusal is a ValueError so no ``except CamillaUnavailable`` site
    swallows it. See ADR-0313."""
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)
    loud = tmp_path / "loud.yml"
    loud.write_text(LOUD_GRAPH, encoding="utf-8")
    caplog.set_level(logging.ERROR, logger=camilla_module.__name__)

    for door in (
        lambda: cam.set_active_config_raw(LOUD_GRAPH),
        lambda: cam.set_config_file_path(str(loud)),
        lambda: cam.patch_config({"devices": {"volume_limit": 6.0}}),
    ):
        with pytest.raises(VolumeLimitViolation):
            await door()

    assert fake.ops == []
    assert [
        (fields["source"], fields["code"])
        for fields in event_field_maps(caplog, "camilla.graph_refused")
    ] == [
        ("camilla.set_active_config_raw", "volume_limit_positive"),
        ("camilla.set_config_file_path", "volume_limit_positive"),
        ("camilla.patch_config", "patch_touches_devices"),
    ]


async def test_a_best_effort_graph_door_refuses_without_raising(
    tmp_path: Path,
) -> None:
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)
    loud = tmp_path / "loud.yml"
    loud.write_text(LOUD_GRAPH, encoding="utf-8")

    assert await cam.set_active_config_raw(LOUD_GRAPH, best_effort=True) is False
    assert await cam.set_config_file_path(str(loud), best_effort=True) is False
    assert await cam.patch_config({"devices": {}}, best_effort=True) is False

    assert fake.ops == []


async def test_every_graph_door_admits_a_declared_ceiling(tmp_path: Path) -> None:
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)
    compliant = tmp_path / "ceiling.yml"
    compliant.write_text(CEILING_GRAPH, encoding="utf-8")
    patch = {"filters": {"gain": {"type": "Gain"}}}

    assert await cam.set_active_config_raw(CEILING_GRAPH)
    assert await cam.set_config_file_path(str(compliant))
    assert await cam.patch_config(patch)

    assert fake.active_raw_values == [CEILING_GRAPH]
    assert fake.file_paths == [str(compliant)]
    assert fake.queries == [("PatchConfig", patch)]


@pytest.mark.parametrize(("raw", "code", "unreadable"), [
    (None, "volume_limit_missing", True),
    (b"devices:\n  device: \xff\xfe\n", "volume_limit_missing", True),
    (b"devices: [unclosed\n  :{\n", "volume_limit_missing", False),
    (LOUD_GRAPH.encode(), "volume_limit_positive", False),
])
async def test_the_path_door_refuses_a_graph_it_cannot_prove(
    tmp_path: Path, caplog, raw: bytes | None, code: str, unreadable: bool,
) -> None:
    """Non-negotiable 1: a graph whose limit the door cannot prove never loads,
    and only a read or decode failure logs as unreadable (ADR-0452)."""
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)
    caplog.set_level(logging.WARNING, logger=camilla_module.__name__)
    path = tmp_path / "graph.yml"
    if raw is not None:
        path.write_bytes(raw)

    with pytest.raises(VolumeLimitViolation) as refused:
        await cam.set_config_file_path(str(path))

    assert refused.value.code == code
    assert fake.ops == []
    assert len(event_records(caplog, "camilla.graph_admission_unreadable")) == int(unreadable)


async def test_all_graph_mutations_enter_the_lowest_admission_context(
    tmp_path: Path,
    monkeypatch,
) -> None:
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)
    sources: list[str] = []

    @contextlib.asynccontextmanager
    async def admit(*, source: str, **_kwargs):
        sources.append(source)
        yield

    monkeypatch.setattr("jasper.dsp_control.dsp_apply.camilla_graph_mutation", admit)
    candidate = tmp_path / "candidate.yml"
    candidate.write_text(CEILING_GRAPH, encoding="utf-8")

    assert await cam.set_config_file_path(str(candidate))
    assert await cam.set_active_config_raw(CEILING_GRAPH)
    assert await cam.patch_config({"filters": {"gain": {"type": "Gain"}}})

    assert sources == [
        "camilla.set_config_file_path",
        "camilla.set_active_config_raw",
        "camilla.patch_config",
    ]
    assert fake.file_paths == [str(tmp_path / "candidate.yml")]
    assert fake.reload_count == 1


async def test_every_pipeline_replacement_is_bracketed_by_a_duck(
    tmp_path: Path,
) -> None:
    """The headroom gain can move tens of dB across a swap at an unchanged
    volume; each mutation that REPLACES the pipeline must duck the fader
    before it and restore after.

    ``patch_config`` is deliberately absent and is pinned separately below:
    it writes one declared parameter of an already-running filter, so there is
    no new graph whose headroom could step. Its exclusion is the claim, so it
    gets its own assertion rather than a silent gap in this one.
    """
    fake = _FakeClient()
    duck = -camilla_module.GRAPH_SWAP_DUCK_DB

    cam = _controller(fake, tmp_path)
    (tmp_path / "candidate.yml").write_text(CEILING_GRAPH, encoding="utf-8")
    assert await cam.set_config_file_path(str(tmp_path / "candidate.yml"))
    assert fake.ops == [f"vol={duck:g}", "set_file_path", "reload", "vol=0"]

    fake.ops.clear()
    assert await cam.set_active_config_raw(CEILING_GRAPH)
    assert fake.ops == [f"vol={duck:g}", "set_active_raw", "vol=0"]


async def test_patch_config_is_serialized_but_never_ducked(tmp_path: Path) -> None:
    """Parameter patches keep the fader steady and retain the DSP writer lock."""
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)

    assert await cam.patch_config({"filters": {"gain": {"type": "Gain"}}})

    assert fake.ops == ["query:PatchConfig"]
    assert not [op for op in fake.ops if op.startswith("vol=")]


async def test_graph_swap_never_touches_main_mute(tmp_path: Path) -> None:
    """The duck rides main_volume on purpose: the release algebra is stated in
    dB and a mute has none, and it keeps the coordinator and the floor-tone
    audition the only two ``main_mute`` writers."""
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)

    assert await cam.set_active_config_raw(CEILING_GRAPH)

    assert fake.volume.mutes == []


async def test_graph_swap_holds_the_duck_for_the_camilla_volume_ramp(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Camilla ramps the volume change; the swap waits for that fade."""
    monkeypatch.setattr(camilla_module, "MAIN_VOLUME_RAMP_SETTLE_S", 0.2)
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)
    duck = -camilla_module.GRAPH_SWAP_DUCK_DB

    started = time.monotonic()
    assert await cam.set_active_config_raw(CEILING_GRAPH)

    assert time.monotonic() - started >= 0.2
    assert fake.ops == [f"vol={duck:g}", "set_active_raw", "vol=0"]


async def test_dsp_apply_ducks_both_the_load_and_its_rollback(
    tmp_path: Path,
) -> None:
    """The restore direction is the loud one — undoing a boosted correction
    gives the attenuation back. Its rollback load ducks like the first."""
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)
    duck = -camilla_module.GRAPH_SWAP_DUCK_DB
    candidate = tmp_path / "candidate.yml"
    candidate.write_text(CEILING_GRAPH, encoding="utf-8")
    prior = tmp_path / "prior.yml"
    prior.write_text(CEILING_GRAPH, encoding="utf-8")

    async def confirm_never_matches() -> str:
        return str(prior)

    with pytest.raises(DspApplyError):
        await apply_dsp_config(
            source="test_apply",
            candidate_path=candidate,
            load_config=lambda path: cam.set_config_file_path(
                path, best_effort=False,
            ),
            prior_config_path=prior,
            get_current_config_path=confirm_never_matches,
            validate=lambda path: CamillaConfigValidationResult(
                status=ValidationStatus.VALID,
                path=str(path),
            ),
            state_path=tmp_path / "state.json",
        )

    assert fake.file_paths == [str(candidate), str(prior)]
    assert fake.ops == [
        f"vol={duck:g}", "set_file_path", "reload", "vol=0",
        f"vol={duck:g}", "set_file_path", "reload", "vol=0",
    ]


async def test_failed_graph_mutation_restores_the_pre_swap_volume(
    tmp_path: Path,
) -> None:
    fake = _FakeClient()
    fake.volume.values.append(-18.0)
    fake.ops.clear()
    cam = _controller(fake, tmp_path)

    def boom(path: str) -> None:
        raise CamillaUnavailable("websocket closed mid-swap")

    fake.set_file_path = boom  # type: ignore[method-assign]
    (tmp_path / "candidate.yml").write_text(CEILING_GRAPH, encoding="utf-8")

    with pytest.raises(CamillaUnavailable):
        await cam.set_config_file_path(str(tmp_path / "candidate.yml"))

    assert fake.file_paths == []
    ducked = -18.0 - camilla_module.GRAPH_SWAP_DUCK_DB
    assert fake.ops == [f"vol={ducked:g}", "vol=-18"]
    assert fake.volume.main_volume() == pytest.approx(-18.0)


@pytest.mark.parametrize(
    "canonical_db,readable,expected_db",
    [
        (-21.212121, True, -21.212121),
        # Unreadable at release: the canonical target, never above the -12.5 dB
        # entry level.
        (-10.0, False, -12.5),
        (-30.0, False, -30.0),
        # A provider that fails releases against the entry snapshot instead.
        (OSError("provider down"), True, -12.5),
    ],
)
async def test_every_ducking_swap_releases_against_the_canonical_target(
    tmp_path: Path, monkeypatch, canonical_db, readable, expected_db,
) -> None:
    """Every swap that ducks releases against the canonical target (ADR-0004)."""
    async def household() -> float:
        if isinstance(canonical_db, Exception):
            raise canonical_db
        return canonical_db

    monkeypatch.setattr(camilla_module, "_canonical_target_db_provider", household)
    (tmp_path / "c.yml").write_text(CEILING_GRAPH, encoding="utf-8")

    for mutate in (
        lambda cam: cam.set_config_file_path(str(tmp_path / "c.yml")),
        lambda cam: cam.set_active_config_raw(CEILING_GRAPH),
    ):
        fake = _FakeClient()
        fake.volume.values.append(-12.5)
        fake.ops.clear()
        if not readable:
            reads = [fake.volume.main_volume]

            def main_volume() -> float:
                if not reads:
                    raise CamillaUnavailable("fader unreadable at release")
                return reads.pop()()

            fake.volume.main_volume = main_volume  # type: ignore[method-assign]
        cam = _controller(fake, tmp_path)
        assert await mutate(cam)
        assert fake.volume.values[-1] == pytest.approx(expected_db)


@pytest.mark.parametrize(
    "reference,current,entry,expected",
    [
        # Readable: the holder gives back its own 40 dB (-60 -> -20) and
        # nothing else, never above the reference; the entry level is moot.
        (-10.0, -60.0, -50.0, -20.0),
        (-30.0, -60.0, -50.0, -30.0),
        # Unreadable: the reference, never above the entry level.
        (-10.0, None, -25.0, -25.0),
        (-30.0, None, -25.0, -30.0),
    ],
)
def test_the_duck_release_gives_back_its_own_depth_and_no_more(
    reference, current, entry, expected,
):
    assert duck_release_target_db(
        reference_db=reference, current_db=current, depth_db=40.0,
        entry_db=entry,
    ) == pytest.approx(expected)


async def test_swap_below_the_duck_clamp_boundary_skips_the_duck(
    tmp_path: Path,
) -> None:
    """Guards the clamp boundary only. A fader within GRAPH_SWAP_DUCK_DB of
    MIN_MAIN_VOLUME_DB cannot be ducked further without clamping, so the swap
    runs without one. It is unreachable from the product fader range — 0-1%%
    listening is around -60 dB and the duck still applies there."""
    fake = _FakeClient()
    fake.volume.values.append(camilla_module.MIN_MAIN_VOLUME_DB + 1.0)
    fake.ops.clear()
    cam = _controller(fake, tmp_path)

    assert await cam.set_active_config_raw(CEILING_GRAPH)

    assert fake.ops == ["set_active_raw"]


class _FakeWebSocket:
    def __init__(self, timeout: float | None) -> None:
        self.timeout = timeout
        self.abort_count = 0

    def abort(self) -> None:
        self.abort_count += 1


def _install_transport_fakes(
    monkeypatch: pytest.MonkeyPatch,
    client_type: type,
    *,
    initial_timeout: float | None = 17.0,
) -> types.ModuleType:
    websocket = types.ModuleType("websocket")
    websocket.default_timeout = initial_timeout
    websocket.getdefaulttimeout = lambda: websocket.default_timeout
    websocket.setdefaulttimeout = lambda value: setattr(
        websocket, "default_timeout", value,
    )
    camilladsp = types.ModuleType("camilladsp")
    camilladsp.CamillaClient = client_type
    monkeypatch.setitem(sys.modules, "websocket", websocket)
    monkeypatch.setitem(sys.modules, "camilladsp", camilladsp)
    return websocket


def test_pinned_transport_exposes_cross_thread_abort_seam():
    from camilladsp import CamillaClient
    from websocket import WebSocket

    client = CamillaClient("127.0.0.1", 1234)

    assert hasattr(client, "_ws")
    assert callable(WebSocket.abort)


def test_connect_timeout_override_is_serialized_and_globally_restored(monkeypatch):
    first_entered = threading.Event()
    release_first = threading.Event()
    connect_timeouts: list[float | None] = []
    connect_lock = threading.Lock()

    class Client:
        def __init__(self, _host: str, _port: int) -> None:
            self._ws = None

        def connect(self) -> None:
            with connect_lock:
                connect_timeouts.append(websocket.default_timeout)
                ordinal = len(connect_timeouts)
            self._ws = _FakeWebSocket(websocket.default_timeout)
            if ordinal == 1:
                first_entered.set()
                assert release_first.wait(2.0)

    websocket = _install_transport_fakes(monkeypatch, Client)
    first = CamillaController("127.0.0.1", 1234)
    second = CamillaController("127.0.0.1", 1235)
    def ensure(controller: CamillaController) -> None:
        controller._ensure()

    thread_one = threading.Thread(target=ensure, args=(first,))
    thread_two = threading.Thread(target=ensure, args=(second,))
    thread_one.start()
    assert first_entered.wait(2.0)
    thread_two.start()
    thread_two.join(0.05)
    assert thread_two.is_alive()
    release_first.set()
    thread_one.join(2.0)
    thread_two.join(2.0)

    assert connect_timeouts == [
        CAMILLA_OPERATION_TIMEOUT_S,
        CAMILLA_OPERATION_TIMEOUT_S,
    ]
    assert websocket.default_timeout == 17.0
    assert first._client._ws.timeout == CAMILLA_OPERATION_TIMEOUT_S
    assert second._client._ws.timeout == CAMILLA_OPERATION_TIMEOUT_S


def test_connect_failure_restores_global_timeout_and_discards_client(monkeypatch):
    class Client:
        def __init__(self, _host: str, _port: int) -> None:
            self._ws = None

        def connect(self) -> None:
            assert websocket.default_timeout == CAMILLA_OPERATION_TIMEOUT_S
            raise OSError("handshake failed")

    websocket = _install_transport_fakes(monkeypatch, Client)
    controller = CamillaController("127.0.0.1", 1234)

    with pytest.raises(OSError):
        controller._ensure()

    assert controller._client is None
    assert websocket.default_timeout == 17.0


async def test_silent_recv_uses_socket_timeout_and_keeps_one_retry(monkeypatch):
    clients: list[object] = []

    class Client:
        def __init__(self, _host: str, _port: int) -> None:
            self._ws = None
            clients.append(self)

        def connect(self) -> None:
            self._ws = _FakeWebSocket(websocket.default_timeout)

        def silent_read(self) -> None:
            assert self._ws.timeout == CAMILLA_OPERATION_TIMEOUT_S
            raise TimeoutError("silent recv")

    websocket = _install_transport_fakes(monkeypatch, Client)
    controller = CamillaController("127.0.0.1", 1234)

    with pytest.raises(CamillaUnavailable):
        await controller._call(lambda client: client.silent_read())

    assert len(clients) == 2
    assert websocket.default_timeout == 17.0
    assert controller._client is None


@pytest.mark.parametrize(
    ("gap_s", "recovers", "clients_after"),
    [
        (0.0, False, 3),
        (CAMILLA_FAILURE_MEMORY_S + 1.0, False, 4),
        (0.0, True, 4),
        (0.0, "retry", 3),
    ],
)
async def test_failure_memory_skips_the_retry_only_inside_the_window(
    monkeypatch, gap_s: float, recovers: bool | str, clients_after: int,
):
    """A wedged websocket must not charge every caller two connect timeouts.
    Each attempt burns CAMILLA_OPERATION_TIMEOUT_S, so the window is judged
    from before the attempt; a reachable daemon disarms the memory. When
    ``recovers`` is the string ``"retry"``, the disarming call itself only
    succeeds on its retry (its first attempt is config-rejected, which
    bypasses stale memory rather than a real transport failure) -- pinning
    that a retry that succeeds disarms the memory too, not only a first
    attempt that does."""
    from camilladsp.exceptions import ConfigValidationError

    clock = types.SimpleNamespace(now=0.0, healthy=False)
    clients: list[object] = []
    reject_first_of = 0 if recovers == "retry" else None

    class Client:
        def __init__(self, _host: str, _port: int) -> None:
            self._ws = None
            self._index = len(clients)
            clients.append(self)

        def connect(self) -> None:
            clock.now += CAMILLA_OPERATION_TIMEOUT_S
            if self._index == reject_first_of:
                raise ConfigValidationError(message="bad config", value=None)
            if not clock.healthy:
                raise TimeoutError("wedged handshake")

        def main_volume(self) -> float:
            if not clock.healthy:
                raise TimeoutError("wedged read")
            return -20.0

    _install_transport_fakes(monkeypatch, Client)
    monkeypatch.setattr(
        camilla_module, "time", types.SimpleNamespace(monotonic=lambda: clock.now),
    )
    controller = CamillaController("127.0.0.1", 1234)
    call = lambda: controller._call(lambda client: client.main_volume())

    if recovers == "retry":
        # Arm the memory as an unrelated abandonment would have, moments
        # before a call whose first attempt is config-rejected (so this
        # stale memory can't itself cause an abandon) and whose retry
        # succeeds. That retry-success must clear the memory: the next
        # call reuses the still-cached client and fails once more (1 new
        # client so far), and that failure must get its own retry (a 2nd
        # new client) rather than an instant abandon off the stale
        # timestamp -- which is what leaves only Call A's 2 clients behind.
        controller._failed_at = (
            2 * CAMILLA_OPERATION_TIMEOUT_S - CAMILLA_FAILURE_MEMORY_S / 2
        )
        controller._abandon_logged = True
        clock.healthy = True
        await call()
        clock.healthy = False
        with pytest.raises(CamillaUnavailable):
            await call()
        assert len(clients) == clients_after
        return

    with pytest.raises(CamillaUnavailable):
        await call()
    assert len(clients) == 2

    clock.now += gap_s
    if recovers:
        clock.healthy = True
        await call()
        clock.healthy = False
    with pytest.raises(CamillaUnavailable):
        await call()
    assert len(clients) == clients_after


async def test_call_classifies_config_validation_error_as_config_rejected(monkeypatch):
    """W6 hardware run 4 finding J: a healthy CamillaDSP that REJECTED a config
    (e.g. "Use of missing mixer 'split_active_2way'") used to be folded into
    the same ``CamillaUnavailable`` a dead/unreachable daemon raises, so the
    journal logged ``reason=CamillaUnavailable`` while Camilla was up and
    answering. Exercised directly against the REAL
    ``camilladsp.exceptions.ConfigValidationError`` (the pip package is a real
    project dependency, not a fake stand-in) via ``_call``'s own retry/classify
    boundary -- bypassing transport with a stubbed ``_ensure`` the same way
    ``test_wall_budget_aborts_each_attempt_and_bounds_retry`` does above."""
    from camilladsp.exceptions import ConfigValidationError

    from jasper.audio_control.camilla import CamillaConfigRejected

    controller = CamillaController("127.0.0.1", 1234)
    monkeypatch.setattr(controller, "_ensure", lambda _cancelled=None: object())

    def operation(_client) -> None:
        raise ConfigValidationError(
            message="Use of missing mixer 'split_active_2way'", value=None,
        )

    with pytest.raises(CamillaConfigRejected) as exc_info:
        await controller._call(operation)
    # A CamillaUnavailable subclass: every existing `except CamillaUnavailable`
    # call site keeps catching it unchanged.
    assert isinstance(exc_info.value, CamillaUnavailable)


async def test_call_still_raises_bare_camilla_unavailable_for_other_errors(monkeypatch):
    """The new classification is SPECIFIC to ConfigValidationError -- an
    unrelated failure (e.g. a genuinely unreachable daemon) still raises the
    bare CamillaUnavailable, not the config-rejected subclass."""
    from jasper.audio_control.camilla import CamillaConfigRejected

    controller = CamillaController("127.0.0.1", 1234)
    monkeypatch.setattr(controller, "_ensure", lambda _cancelled=None: object())

    def operation(_client) -> None:
        raise OSError("connection reset")

    with pytest.raises(CamillaUnavailable) as exc_info:
        await controller._call(operation)
    assert not isinstance(exc_info.value, CamillaConfigRejected)


class _BlockingWebSocket(_FakeWebSocket):
    def __init__(
        self,
        release: threading.Event,
        *,
        release_after_aborts: int = 1,
    ) -> None:
        super().__init__(CAMILLA_OPERATION_TIMEOUT_S)
        self._release = release
        self._release_after_aborts = release_after_aborts

    def abort(self) -> None:
        super().abort()
        if self.abort_count >= self._release_after_aborts:
            self._release.set()


async def test_cancellation_aborts_drains_clears_and_never_retries():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    calls = 0
    client = types.SimpleNamespace(_ws=_BlockingWebSocket(release))
    controller = CamillaController("127.0.0.1", 1234)
    controller._client = client

    def operation(_client) -> None:
        nonlocal calls
        calls += 1
        started.set()
        assert release.wait(2.0)
        finished.set()
        raise OSError("aborted recv")

    task = asyncio.create_task(controller._call(operation))
    assert await asyncio.to_thread(started.wait, 2.0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert finished.is_set()
    assert client._ws.abort_count == 1
    assert calls == 1
    assert controller._client is None


async def test_cancellation_cancels_worker_still_queued_in_executor(monkeypatch):
    queued = asyncio.Event()
    release = asyncio.Event()
    invoked = 0

    async def queued_to_thread(fn, *args):
        queued.set()
        await release.wait()
        return fn(*args)

    monkeypatch.setattr(asyncio, "to_thread", queued_to_thread)
    controller = CamillaController("127.0.0.1", 1234)
    controller._client = types.SimpleNamespace(_ws=None)

    def operation(_client) -> None:
        nonlocal invoked
        invoked += 1

    task = asyncio.create_task(controller._call(operation))
    await wait_signalled(queued, "worker queued in executor", producer=task)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    release.set()
    await asyncio.sleep(0)
    assert invoked == 0
    assert controller._client is None


async def test_cancellation_during_connect_aborts_and_restores_global_timeout(
    monkeypatch,
):
    started = threading.Event()
    release = threading.Event()
    clients: list[object] = []

    class Client:
        def __init__(self, _host: str, _port: int) -> None:
            self._ws = None
            clients.append(self)

        def connect(self) -> None:
            self._ws = _BlockingWebSocket(release)
            started.set()
            assert release.wait(2.0)
            raise OSError("aborted GetVersion")

    websocket = _install_transport_fakes(monkeypatch, Client)
    controller = CamillaController("127.0.0.1", 1234)
    mutations = 0

    def mutate(_client) -> None:
        nonlocal mutations
        mutations += 1

    task = asyncio.create_task(controller._call(mutate))
    assert await asyncio.to_thread(started.wait, 2.0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert clients[0]._ws.abort_count == 1
    assert mutations == 0
    assert controller._client is None
    assert websocket.default_timeout == 17.0


async def test_repeated_cancellation_reaborts_but_still_drains_worker():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    websocket = _BlockingWebSocket(release, release_after_aborts=2)
    client = types.SimpleNamespace(_ws=websocket)
    controller = CamillaController("127.0.0.1", 1234)
    controller._client = client

    def operation(_client) -> None:
        started.set()
        assert release.wait(2.0)
        finished.set()
        raise OSError("aborted recv")

    task = asyncio.create_task(controller._call(operation))
    assert await asyncio.to_thread(started.wait, 2.0)
    task.cancel()
    while websocket.abort_count < 1:
        await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert websocket.abort_count == 2
    assert finished.is_set()
    assert controller._client is None


async def test_ordinary_failure_retries_once_with_a_fresh_client(monkeypatch):
    first = object()
    second = object()
    ensured = 0
    called: list[object] = []
    controller = CamillaController("127.0.0.1", 1234)

    def ensure(_cancelled=None):
        nonlocal ensured
        ensured += 1
        client = first if ensured == 1 else second
        controller._client = client
        return client

    def operation(client):
        called.append(client)
        if client is first:
            raise OSError("transient")
        return "recovered"

    monkeypatch.setattr(controller, "_ensure", ensure)

    assert await controller._call(operation) == "recovered"
    assert called == [first, second]
    assert ensured == 2


async def test_close_disconnects_ephemeral_client_without_reconnect():
    disconnects = 0

    class Client:
        _ws = None

        def disconnect(self) -> None:
            nonlocal disconnects
            disconnects += 1

    controller = CamillaController("127.0.0.1", 1234)
    controller._client = Client()

    await controller.close()
    await controller.close()

    assert disconnects == 1
    assert controller._client is None


# Real OS threads (Event.wait/join) back this retry loop, so the wall-clock
# bound must absorb scheduler jitter on a loaded CI runner, not just the
# nominal budget (#3919).
_CI_SCHEDULING_JITTER_ALLOWANCE_S = 1.0


async def test_wall_budget_aborts_each_attempt_and_bounds_retry(monkeypatch):
    monkeypatch.setattr(camilla_module, "CAMILLA_ATTEMPT_BUDGET_S", 0.05)
    clients: list[types.SimpleNamespace] = []
    calls = 0
    controller = CamillaController("127.0.0.1", 1234)

    def ensure(_cancelled=None):
        release = threading.Event()
        client = types.SimpleNamespace(_ws=_BlockingWebSocket(release))
        client.release = release
        clients.append(client)
        controller._client = client
        return client

    def operation(client) -> None:
        nonlocal calls
        calls += 1
        assert client.release.wait(2.0)
        raise OSError("aborted by watchdog")

    monkeypatch.setattr(controller, "_ensure", ensure)
    started = asyncio.get_running_loop().time()
    with pytest.raises(CamillaUnavailable):
        await controller._call(operation)
    elapsed = asyncio.get_running_loop().time() - started

    assert calls == 2
    assert len(clients) == 2
    assert [client._ws.abort_count for client in clients] == [1, 1]
    assert (
        elapsed
        < camilla_module.CAMILLA_ATTEMPT_BUDGET_S * 2 + _CI_SCHEDULING_JITTER_ALLOWANCE_S
    )
    assert CAMILLA_ATTEMPT_BUDGET_S * 2 == 10.0


async def test_cancelled_connect_queued_on_global_lock_never_runs_mutation(
    monkeypatch,
):
    first_entered = threading.Event()
    release_first = threading.Event()
    connection_count = 0
    connection_lock = threading.Lock()

    class Client:
        def __init__(self, _host: str, _port: int) -> None:
            self._ws = None

        def connect(self) -> None:
            nonlocal connection_count
            with connection_lock:
                connection_count += 1
                ordinal = connection_count
            self._ws = _FakeWebSocket(websocket.default_timeout)
            if ordinal == 1:
                first_entered.set()
                assert release_first.wait(2.0)

    websocket = _install_transport_fakes(monkeypatch, Client)
    first = CamillaController("127.0.0.1", 1234)
    second = CamillaController("127.0.0.1", 1235)
    second_mutations = 0
    first_task = asyncio.create_task(first._call(lambda _client: "first"))
    assert await asyncio.to_thread(first_entered.wait, 2.0)

    def mutate(_client) -> None:
        nonlocal second_mutations
        second_mutations += 1

    second_task = asyncio.create_task(second._call(mutate))
    await asyncio.sleep(0.02)
    second_task.cancel()
    await asyncio.sleep(0.02)
    release_first.set()

    assert await first_task == "first"
    with pytest.raises(asyncio.CancelledError):
        await second_task
    assert second_mutations == 0
    assert connection_count == 1
    assert websocket.default_timeout == 17.0


def test_normalize_config_raw_never_takes_the_graph_mutation_lock() -> None:
    """The canonicalizer must stay lock-free, or live commissioning times out.

    ``graph.bass_extension.classify_active_bass_extension_graph`` calls
    ``normalize_config_raw`` from INSIDE the DSP writer lock — among them
    ``multiroom.follower_config``'s
    ``apply_prebuilt_follower_config`` / ``restore_active_camilla_solo``; those
    are examples, not an exhaustive set. Its neighbours
    ``set_active_config_raw`` and ``patch_config`` both take the lock through
    ``CamillaController._graph_mutation``, so making this one "consistent"
    with them is a plausible one-line edit.

    NOT a deadlock, and this docstring said so until it was measured: the
    writer lock is re-entrant per *task*, and the boundary reaches this method
    through an ``asyncio.gather`` child (a new task), so it contends on the
    underlying flock rather than re-entering. That is bounded by
    ``dsp_apply.DEFAULT_DSP_WRITER_LOCK_TIMEOUT_S`` (10 s) and ends in a
    ``DspWriterLockTimeout`` logged at WARNING. So the cost is a ~10 s stall
    mid-commissioning followed by a spurious canonicalization failure on a box
    that is healthy — bounded and loud, but still a working re-proof turned
    into a failure. The method's docstring states the invariant; this is what
    makes the statement true.

    Checks the body AND the decorators, and separately forbids a module-scope
    import of the lock. ``camilla_graph_mutation`` is an
    ``asynccontextmanager``, so its result inherits ``AsyncContextDecorator`` —
    ``@camilla_graph_mutation(...)`` is valid Python that takes the lock
    without the body ever mentioning it. ``_graph_mutation`` is the module's
    only local importer of it, so a module-scope import is itself the smell.
    The body check matches the ``_graph_mutation`` suffix so it catches the
    wrapper as well as the lock it wraps.
    """

    source = (
        Path(__file__).resolve().parent.parent / "jasper" / "audio_control" / "camilla.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)

    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            assert not any(
                alias.name == "camilla_graph_mutation" for alias in node.names
            ), (
                "jasper/audio_control/camilla.py must not import camilla_graph_mutation at "
                "module scope — an alias would hide it from the body check "
                "below, and every method that legitimately takes the lock "
                "imports it locally"
            )

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.AsyncFunctionDef)
            and node.name == "normalize_config_raw"
        ):
            # Docstring excluded: it names the lock in order to forbid it.
            considered = list(node.decorator_list) + [
                stmt
                for stmt in node.body
                if not (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )
            ]
            code = "\n".join(ast.unparse(part) for part in considered)
            assert "_graph_mutation" not in code, (
                "normalize_config_raw must not take the graph-mutation lock — "
                "the live-graph boundary calls it from inside that lock"
            )
            break
    else:  # pragma: no cover - the method exists
        raise AssertionError("normalize_config_raw not found in jasper/audio_control/camilla.py")


async def test_failed_duck_release_logs_a_named_event(
    tmp_path: Path,
    caplog,
) -> None:
    """A release the websocket drops leaves the speaker quiet in a band the
    reconciler will not heal, so it has to be visible in the journal."""
    fake = _FakeClient()
    cam = _controller(fake, tmp_path)
    real_set_main_volume = fake.volume.set_main_volume

    def fail_on_release(value: float) -> None:
        if fake.volume.values:
            raise CamillaUnavailable("websocket closed before the release")
        real_set_main_volume(value)

    fake.volume.set_main_volume = fail_on_release  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING, logger="jasper.camilla"):
        assert await cam.set_active_config_raw(CEILING_GRAPH)

    fields = event_fields(caplog, "camilla.graph_swap_duck_restore_failed")
    assert fields["target_db"] == "0.0"


@pytest.mark.parametrize("door", ["set_active_config_raw", "set_config_file_path"])
@pytest.mark.parametrize("case", ["applied", "rejected", "other_endpoint", "duck_release_failed", "audition_write"])
async def test_graph_replacement_retires_only_its_audition(tmp_path, monkeypatch, door, case):
    import json
    from jasper.active_speaker import audition, audition_claim

    record = tmp_path / "audition.json"
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_AUDITION_STATE", str(record))
    state = {"kind": audition.AUDITION_STATE_KIND, "schema_version": 1,
             "layer": "rear_compare", "token": "owned", "deadline_at": 1800.0}
    record.write_text(json.dumps(state))
    cam = _controller(_FakeClient(), tmp_path)
    if case == "other_endpoint":
        cam._port = 1235
    elif case == "duck_release_failed":
        async def failed(_before):
            raise RuntimeError("release failed")
        monkeypatch.setattr(cam, "_release_graph_swap_duck", failed)
    text = CEILING_GRAPH.replace("volume_limit: 0.0", "volume_limit: 1.0") if case == "rejected" else CEILING_GRAPH
    candidate = tmp_path / "candidate.yml"
    candidate.write_text(text)
    arg = text if door == "set_active_config_raw" else str(candidate)
    token = audition_claim.AUDITION_WRITE.set(case == "audition_write")
    try:
        if case in {"rejected", "duck_release_failed"}:
            with pytest.raises((ValueError, RuntimeError)):
                await getattr(cam, door)(arg)
        else:
            assert await getattr(cam, door)(arg)
    finally:
        audition_claim.AUDITION_WRITE.reset(token)
    assert record.exists() is (case not in {"applied", "duck_release_failed"})


def test_secondary_graph_write_does_not_import_audition(tmp_path, monkeypatch):
    import builtins
    from unittest.mock import Mock

    cam = _controller(_FakeClient(), tmp_path)
    cam._port = 1235
    imports = Mock(wraps=builtins.__import__)
    monkeypatch.setattr(builtins, "__import__", imports)
    cam._graph_replaced()
    assert not any("audition" in call.args[0] for call in imports.call_args_list)
