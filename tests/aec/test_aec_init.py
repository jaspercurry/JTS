# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import types
from dataclasses import replace
from pathlib import Path

import pytest

from jasper.chip_aec import alignment as alignment
from jasper.chip_aec import shipped as shipped_alignment
from jasper.chip_aec import health as chip_aec_health
from jasper.output import classify as output_hardware
from jasper.chip_aec.alignment import AlignmentArtifact, AlignmentIdentity
from jasper.chip_aec.health import AlignmentHealth, alignment_health
from jasper.aec import chip_init as aec_init
from jasper.platform.env_load import parse_env_file
from jasper.mics import xvf3800
from tests._status_contract import contract_at
from tests.systemd_unit_helpers import seconds_for
from tests._log_events import event_fields, event_records


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def alignment_record(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "alignment"
    monkeypatch.setenv("JASPER_AEC_ALIGNMENT_RECORD_FILE", str(path))
    return path


def _published(path: Path) -> AlignmentHealth:
    return AlignmentHealth.from_env(parse_env_file(str(path)))


class _Closeable:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeXvfDevice:
    def __init__(
        self,
        *,
        fail_on: set[str] | None = None,
        readback_overrides: dict[str, list[int | float]] | None = None,
    ) -> None:
        self.dev = _Closeable()
        self.fail_on = fail_on or set()
        self.readback_overrides = readback_overrides or {}
        self.values: dict[str, tuple[int | float, ...]] = {"VERSION": (2, 0, 8)}
        self.writes: list[tuple[str, list[int | float]]] = []
        self.serial = "XVF3800-001"

    def factory_serial(self) -> str:
        return self.serial

    def write(self, name: str, values: list[int | float]) -> None:
        if name in self.fail_on:
            raise RuntimeError(f"{name} failed")
        self.writes.append((name, list(values)))
        self.values[name] = tuple(self.readback_overrides.get(name, values))

    def read(self, name: str) -> tuple[int | float, ...]:
        return self.values[name]


def _install_fake_xvf(monkeypatch, dev: _FakeXvfDevice) -> None:
    fake_xvf = types.ModuleType("jasper.xvf")
    fake_xvf.xvf_host = types.SimpleNamespace(
        find=lambda: dev,
        XvfControlError=RuntimeError,
    )
    monkeypatch.setitem(sys.modules, "jasper.xvf", fake_xvf)


def _stub_amixer(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(args, **_kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stderr="",
            stdout=(
                "Limits: Playback 0 - 60\n"
                "Front Left: Playback 60 [0.00dB] [on]\n"
            ),
        )

    monkeypatch.setattr(aec_init.subprocess, "run", fake_run)
    return calls


def _write_map(dev: _FakeXvfDevice) -> dict[str, list[int | float]]:
    return {name: values for name, values in dev.writes}


def _output_state(
    *,
    profile_id: str = "apple_usb_c_dongle",
    card_id: str = "A",
    serial: str | None = "DWH00000000000002",
) -> output_hardware.OutputHardwareState:
    child = output_hardware.OutputCardFact(
        card_id=card_id,
        device_id=profile_id,
        serial=serial,
    )
    return output_hardware.OutputHardwareState(
        profile_id=profile_id,
        profile_label=profile_id,
        status="ready",
        physical_output_count=2 if profile_id == "apple_usb_c_dongle" else 8,
        selected_card_id=card_id,
        selected_pcm=f"hw:CARD={card_id},DEV=0",
        child_devices=(child,),
    )


def test_production_chip_profile_uses_chip_flag_and_delay(
    monkeypatch, alignment_record
) -> None:
    dev = _FakeXvfDevice()
    _install_fake_xvf(monkeypatch, dev)
    _stub_amixer(monkeypatch)
    monkeypatch.setenv("JASPER_AEC_CHIP_AEC_ENABLED", "1")
    identity = AlignmentIdentity(
        "xvf3800_legacy_square_6ch",
        "XVF3800-001",
        "firmware",
        xvf3800.SQUARE_FIXED_150_210_PLAN.plan_id,
        xvf3800.chip_aec_fixed_profile_fingerprint(
            xvf3800.SQUARE_FIXED_150_210_PLAN
        ),
        "apple_usb_c_dongle",
        "usb-serial:DWH00000000000002",
        "single:outputd_dac",
        "S16_LE",
        48_000,
        2,
        128,
        384,
    )
    monkeypatch.setattr(
        aec_init, "load_artifact", lambda: AlignmentArtifact(identity, 245, -38)
    )
    monkeypatch.setattr(
        aec_init,
        "collect_reference_queue",
        lambda _pcm: ({"reference_outputs": {}}, (283,) * 8),
    )
    monkeypatch.setattr(
        aec_init, "build_identity", lambda *_args, **_kwargs: identity
    )

    assert aec_init.main() == 0

    writes = _write_map(dev)
    assert writes["SHF_BYPASS"] == [0]
    assert writes["AUDIO_MGR_SYS_DELAY"] == [-38]
    assert writes["AEC_ASROUTONOFF"] == [1]
    assert writes["AEC_FIXEDBEAMSONOFF"] == [1]
    assert writes["AEC_FIXEDBEAMSGATING"] == [1]
    assert writes["AUDIO_MGR_OP_L"] == [7, 0]
    assert writes["AUDIO_MGR_OP_R"] == [7, 1]
    assert dev.dev.closed is True
    assert _published(alignment_record) == alignment_health(chip_aec_health.APPLIED)


def _live_identity() -> AlignmentIdentity:
    plan = xvf3800.SQUARE_FIXED_150_210_PLAN
    return AlignmentIdentity(
        "xvf3800_legacy_square_6ch", "XVF3800-001", "firmware", plan.plan_id,
        xvf3800.chip_aec_fixed_profile_fingerprint(plan),
        "apple_usb_c_dongle", "usb-serial:DWH00000000000002",
        "single:outputd_dac", "S16_LE", 48_000, 2, 128, 384,
    )


def _arm_chip_aec(monkeypatch, dev, *, artifact, live=None) -> None:
    _install_fake_xvf(monkeypatch, dev)
    _stub_amixer(monkeypatch)
    monkeypatch.setenv("JASPER_AEC_CHIP_AEC_ENABLED", "1")
    monkeypatch.setattr(aec_init, "load_artifact", artifact)
    monkeypatch.setattr(
        aec_init, "collect_reference_queue",
        lambda _pcm: ({"reference_outputs": {}}, (283,) * 8),
    )
    monkeypatch.setattr(
        aec_init, "build_identity",
        lambda *_a, **_k: _live_identity() if live is None else live,
    )


@pytest.mark.parametrize(
    "changes, discloses",
    [
        ({"xvf_serial": "replacement"}, True),
        ({"output_hardware_key": "usb-serial:replacement"}, True),
        # The DAC is part of the hardware class K was measured on.
        ({"output_id": "different_dac"}, True),
        # These fields carry no timing (ADR-0190), so nothing is disclosed.
        (
            {
                "xvf_variant": "other_variant",
                "beam_plan": "other_plan",
                "output_format": "S32_LE",
            },
            False,
        ),
    ],
)
def test_a_commissioned_identity_that_moved_is_applied_and_disclosed(
    monkeypatch, alignment_record, changes, discloses
) -> None:
    # ADR-0101: apply the banked K and disclose; never park the chip.
    dev = _FakeXvfDevice()
    commissioned = replace(_live_identity(), **changes)
    _arm_chip_aec(
        monkeypatch, dev, artifact=lambda: AlignmentArtifact(commissioned, 245, -38)
    )

    assert aec_init.main() == 0

    writes = _write_map(dev)
    assert writes["SHF_BYPASS"] == [0]
    assert writes["AUDIO_MGR_SYS_DELAY"] == [-38]
    assert (
        _published(alignment_record).status
        == chip_aec_health.STATUS_DISCLOSED_STALE
    ) is discloses


def test_an_older_schema_artifact_is_treated_as_nothing_banked(
    monkeypatch, alignment_record, tmp_path
) -> None:
    banked = AlignmentArtifact(_live_identity(), 245, -38).to_dict() | {"schema": 1}
    path = tmp_path / "chip-aec-alignment.json"
    path.write_text(json.dumps(banked), encoding="utf-8")
    with pytest.raises(ValueError):
        alignment.load_artifact(path)

    dev = _FakeXvfDevice()
    _arm_chip_aec(monkeypatch, dev, artifact=lambda: alignment.load_artifact(path))
    row = _shipped_row()
    monkeypatch.setattr(shipped_alignment, "REGISTRY", (row,))

    assert aec_init.main() == 0

    assert _write_map(dev)["AUDIO_MGR_SYS_DELAY"] == [row.sys_delay]


def _shipped_row(
    *, k_samples: int = 245, sys_delay: int = -38, **identity_overrides
) -> shipped_alignment.ShippedAlignment:
    identity = _live_identity()
    fields = {
        name: getattr(identity, name)
        for name in alignment.HARDWARE_CLASS_IDENTITY_FIELDS
    }
    return shipped_alignment.ShippedAlignment(
        label="lab class",
        identity=fields | identity_overrides,
        k_samples=k_samples,
        sys_delay=sys_delay,
    )


def test_a_fresh_install_on_a_shipped_hardware_class_arms_and_discloses(
    monkeypatch, alignment_record
) -> None:
    # ADR-0101: a box that was never commissioned runs on its hardware class's proof.
    dev = _FakeXvfDevice()
    _arm_chip_aec(
        monkeypatch, dev, artifact=lambda: (_ for _ in ()).throw(ValueError("missing"))
    )
    row = _shipped_row()
    monkeypatch.setattr(shipped_alignment, "REGISTRY", (row,))

    assert aec_init.main() == 0

    writes = _write_map(dev)
    assert writes["SHF_BYPASS"] == [0]
    assert writes["AUDIO_MGR_SYS_DELAY"] == [row.sys_delay]
    assert _published(alignment_record).status == chip_aec_health.STATUS_DISCLOSED_STALE


def _no_artifact():
    raise ValueError("missing")


def _queue_raises(exc):
    def collect(_pcm):
        raise exc
    return collect


@pytest.mark.parametrize(
    "registry, collect, exit_code, sys_delay, disposition",
    [
        (
            lambda: (),
            lambda _pcm: pytest.fail("collected the queue with nothing to match"),
            0, xvf3800.CHIP_AEC_SYS_DELAY_DEFAULT, chip_aec_health.COMMISSION_REQUIRED,
        ),
        (
            lambda: (_shipped_row(output_id="different_dac"),),
            None,
            0, xvf3800.CHIP_AEC_SYS_DELAY_DEFAULT, chip_aec_health.COMMISSION_REQUIRED,
        ),
        (
            lambda: (_shipped_row(),),
            _queue_raises(aec_init.ChipInitError("queue never settled")),
            0, xvf3800.CHIP_AEC_SYS_DELAY_DEFAULT, chip_aec_health.COMMISSION_REQUIRED,
        ),
        # Non-negotiable #2: the driver cap refuses the shipped K's delay.
        (
            lambda: (
                _shipped_row(
                    k_samples=283 + xvf3800.CHIP_AEC_SYS_DELAY_MAX + 1,
                    sys_delay=xvf3800.CHIP_AEC_SYS_DELAY_MAX,
                ),
            ),
            None,
            0, xvf3800.CHIP_AEC_SYS_DELAY_DEFAULT, chip_aec_health.COMMISSION_REQUIRED,
        ),
        # The chip stays bypassed; the reconciler keeps the beam lane.
        (
            lambda: (_shipped_row(),),
            _queue_raises(aec_init.OutputdEnvStale("declaration not loaded")),
            aec_init.OUTPUTD_ENV_STALE_EXIT, None, chip_aec_health.OUTPUTD_ENV_STALE,
        ),
    ],
    ids=["empty_table", "unrecognized_class", "queue_unstable", "driver_cap", "outputd_stale"],
)
def test_an_unproven_delay_arms_the_chip_on_the_default_and_discloses(
    monkeypatch, alignment_record, registry, collect, exit_code, sys_delay, disposition
) -> None:
    # See ADR-0450.
    dev = _FakeXvfDevice()
    _arm_chip_aec(monkeypatch, dev, artifact=_no_artifact)
    monkeypatch.setattr(shipped_alignment, "REGISTRY", registry())
    if collect is not None:
        monkeypatch.setattr(aec_init, "collect_reference_queue", collect)

    assert aec_init.main() == exit_code

    writes = _write_map(dev)
    if sys_delay is None:
        assert writes["SHF_BYPASS"] == [1]
    else:
        assert writes["SHF_BYPASS"] == [0]
        assert writes["AUDIO_MGR_SYS_DELAY"] == [sys_delay]
    published = _published(alignment_record)
    assert published == alignment_health(disposition)
    assert published.status == chip_aec_health.STATUS_DISCLOSED_STALE


def test_a_commissioned_artifact_outranks_the_row_shipped_for_its_class(
    monkeypatch, alignment_record
) -> None:
    dev = _FakeXvfDevice()
    _arm_chip_aec(
        monkeypatch,
        dev,
        artifact=lambda: AlignmentArtifact(_live_identity(), 245, -38),
    )
    monkeypatch.setattr(
        shipped_alignment, "REGISTRY", (_shipped_row(k_samples=300, sys_delay=17),)
    )

    assert aec_init.main() == 0

    assert _write_map(dev)["AUDIO_MGR_SYS_DELAY"] == [-38]
    assert _published(alignment_record) == alignment_health(chip_aec_health.APPLIED)


def test_build_identity_binds_physical_xvf_and_usb_output() -> None:
    dev = _FakeXvfDevice()
    dev.values["BLD_REPO_HASH"] = (ord("f"), ord("w"), 0)
    identity = aec_init.build_identity(
        dev,
        xvf3800.SQUARE_FIXED_150_210_PLAN,
        {
            "sink_mode": "single_alsa",
            "dac": {
                "pcm": "outputd_dac",
                "format": "S32_LE",
                "sample_rate": 48_000,
                "period_frames": 128,
                "buffer_frames": 256,
            },
        },
        env={
            "JASPER_XVF_VARIANT": "xvf3800_legacy_square_6ch",
            "JASPER_AUDIO_DAC_ID": "apple_usb_c_dongle",
            "JASPER_OUTPUTD_ACTIVE_CHANNELS": "",
        },
        output_state=_output_state(),
    )

    assert identity.output_channels == 2
    assert identity.xvf_serial == "XVF3800-001"
    assert identity.output_hardware_key == "usb-serial:DWH00000000000002"
    assert identity.output_format == "S32_LE"


def test_the_chip_aec_class_identity_is_one_across_the_dac8x_overlays() -> None:
    """See ADR-0448."""

    def identity(dac_id: str, card_id: str) -> AlignmentIdentity:
        dev = _FakeXvfDevice()
        dev.values["BLD_REPO_HASH"] = (ord("f"), ord("w"), 0)
        return aec_init.build_identity(
            dev,
            xvf3800.SQUARE_FIXED_150_210_PLAN,
            {
                "sink_mode": "single_alsa",
                "dac": {
                    "pcm": "outputd_dac",
                    "format": "S32_LE",
                    "sample_rate": 48_000,
                    "period_frames": 128,
                    "buffer_frames": 256,
                },
            },
            env={
                "JASPER_XVF_VARIANT": "xvf3800_legacy_square_6ch",
                "JASPER_AUDIO_DAC_ID": dac_id,
                "JASPER_OUTPUTD_ACTIVE_CHANNELS": "2",
            },
            output_state=_output_state(profile_id=dac_id, card_id=card_id, serial=None),
        )

    base = identity("hifiberry_dac8x", "sndrpihifiberry")
    studio = identity("hifiberry_dac8x_studio", "HiFiBerryStudio")

    assert base.output_id == studio.output_id == "hifiberry_dac8x"
    assert alignment.hardware_class_key(base) == alignment.hardware_class_key(studio)
    assert (
        set(alignment.identity_divergence(base, studio))
        <= chip_aec_health.PER_UNIT_IDENTITY_FIELDS
    )


def test_build_identity_refuses_status_without_a_final_edge_format() -> None:
    # A default would certify an artifact against an unverified edge.
    dev = _FakeXvfDevice()
    dev.values["BLD_REPO_HASH"] = (ord("f"), ord("w"), 0)
    with pytest.raises(aec_init.ChipInitError) as excinfo:
        aec_init.build_identity(
            dev,
            xvf3800.SQUARE_FIXED_150_210_PLAN,
            {
                "sink_mode": "single_alsa",
                "dac": {
                    "pcm": "outputd_dac",
                    "sample_rate": 48_000,
                    "period_frames": 128,
                    "buffer_frames": 256,
                },
            },
            env={
                "JASPER_XVF_VARIANT": "xvf3800_legacy_square_6ch",
                "JASPER_AUDIO_DAC_ID": "apple_usb_c_dongle",
            },
            output_state=_output_state(),
        )

    assert "dac.format" in str(excinfo.value)


# A literal instant: the guard compares two recorded instants, never an age.
_ENV_WRITTEN_AT = 1_786_127_844.0


def _outputd_env(tmp_path, monkeypatch, *, mtime: float = _ENV_WRITTEN_AT):
    path = tmp_path / "outputd.env"
    path.write_text("JASPER_OUTPUTD_DAC_FORMAT=S16_LE\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    monkeypatch.setenv("JASPER_OUTPUTD_ENV_FILE", str(path))
    return path


def _stub_start_instant(monkeypatch, instant: float | None) -> None:
    monkeypatch.setattr(
        aec_init, "outputd_main_start_realtime", lambda **_kwargs: instant
    )


def _stub_systemctl_show(monkeypatch, stdout: str, *, returncode: int = 0):
    calls: list[list[str]] = []

    def fake_run(args, **_kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(
            args=args, returncode=returncode, stdout=stdout, stderr=""
        )

    monkeypatch.setattr(aec_init.subprocess, "run", fake_run)
    return calls


def test_outputd_start_instant_is_read_from_the_realtime_systemd_property(
    monkeypatch,
) -> None:
    # Pin the argv: the REALTIME property shares a clock with the env file's mtime
    # (the monotonic one does not), and without --timestamp=unix systemd prints a
    # locale string. On systemd 257 a running unit prints `@1786127844`; a unit
    # that never ran this boot prints nothing. Both exit 0.
    seen: list[tuple[list[str], dict]] = []

    def fake_run(args, **kwargs):
        seen.append((list(args), kwargs))
        return subprocess.CompletedProcess(
            args=args, returncode=0, stdout="@1786127844\n", stderr=""
        )

    monkeypatch.setattr(aec_init.subprocess, "run", fake_run)
    monkeypatch.setenv("JASPER_SYSTEMCTL", "/fake/systemctl")

    assert aec_init.outputd_main_start_realtime() == pytest.approx(1_786_127_844.0)
    assert [args for args, _ in seen] == [
        [
            "/fake/systemctl",
            "show",
            "--timestamp=unix",
            "-p",
            "ExecMainStartTimestamp",
            "--value",
            "jasper-outputd.service",
        ]
    ]
    assert seen[0][1]["timeout"] == aec_init.SYSTEMCTL_QUERY_TIMEOUT_SEC


@pytest.mark.parametrize(
    ("answer", "expected", "warning"),
    [
        (("", 0), None, None),
        (("@0\n", 0), 0.0, None),
        # The guard fails open here, so it must warn.
        (("[not set]\n", 0), None, {"outcome": "unparseable", "returncode": "0"}),
        (("@1786127844\n", 1), None,
         {"outcome": "systemctl_failed", "returncode": "1"}),
        (("Unit not loaded.\n", 1), None,
         {"outcome": "systemctl_failed", "returncode": "1"}),
        # Not a systemd host: nothing to warn about.
        (FileNotFoundError("systemctl"), None, None),
        (PermissionError("systemctl"), None, {"outcome": "systemctl_oserror"}),
    ],
    ids=("never-ran", "literal-zero", "unparseable", "failed-with-a-value",
         "failed", "no-systemctl", "exec-oserror"),
)
def test_outputd_start_instant_is_unknown_rather_than_guessed(
    monkeypatch, caplog, answer, expected, warning
) -> None:
    if isinstance(answer, OSError):
        def fake_run(_args, **_kwargs):
            raise answer

        monkeypatch.setattr(aec_init.subprocess, "run", fake_run)
    else:
        _stub_systemctl_show(monkeypatch, answer[0], returncode=answer[1])
    caplog.set_level("WARNING", logger="jasper.aec_init")

    assert aec_init.outputd_main_start_realtime() == expected

    if warning is None:
        assert event_records(caplog, "chip_aec_init.ordering_probe") == []
    else:
        fields = event_fields(caplog, "chip_aec_init.ordering_probe")
        assert fields["unit"] == aec_init.OUTPUTD_UNIT
        assert {key: fields[key] for key in warning} == warning


def test_staleness_fails_closed_when_the_systemctl_probe_times_out(
    tmp_path, monkeypatch
) -> None:
    # A wedged systemd is no evidence that outputd is current.
    _outputd_env(tmp_path, monkeypatch)

    def fake_run(args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=args, timeout=5.0)

    monkeypatch.setattr(aec_init.subprocess, "run", fake_run)

    reason = aec_init.outputd_env_staleness()

    assert "did not answer within" in reason
    assert "cannot be confirmed" in reason
    assert "has not loaded the current output declaration" not in reason


def test_staleness_reports_an_outputd_older_than_its_own_declaration(
    tmp_path, monkeypatch
) -> None:
    path = _outputd_env(tmp_path, monkeypatch)
    _stub_start_instant(monkeypatch, _ENV_WRITTEN_AT - 10.0)

    reason = aec_init.outputd_env_staleness()

    assert str(path) in reason
    assert "has not loaded the current output declaration" in reason
    assert "jasper-outputd.service started 10.0s before" in reason


@pytest.mark.parametrize(
    ("start_offset_sec", "expect_stale"),
    [
        (2.0, False),
        (0.0, True),
        (None, False),
        (-600.0, True),
    ],
    ids=[
        "started-after-declaration-accepted",
        "tie-fails-closed",
        "never-started-is-inert",
        "stopped-before-write-is-stale",
    ],
)
def test_staleness_verdict_from_start_instant(
    tmp_path, monkeypatch, start_offset_sec, expect_stale
) -> None:
    """systemd reads EnvironmentFile= just before it forks, and
    --timestamp=unix truncates to seconds, so a tie counts as stale."""
    _outputd_env(tmp_path, monkeypatch)
    start_instant = (
        None if start_offset_sec is None else _ENV_WRITTEN_AT + start_offset_sec
    )
    _stub_start_instant(monkeypatch, start_instant)

    reason = aec_init.outputd_env_staleness()

    if expect_stale:
        assert "has not loaded the current output declaration" in reason
    else:
        assert reason == ""


@pytest.mark.parametrize(
    "now_realtime,now_monotonic",
    [
        (_ENV_WRITTEN_AT + 1.0, 1_000.0),
        (_ENV_WRITTEN_AT + 86_400.0, 2_000.0),
        (_ENV_WRITTEN_AT + 3_600.0, 5.0),        # forward NTP step
        (1_000.0, 900.0),
        (_ENV_WRITTEN_AT - 3_600.0, 900.0),      # backward step
        (_ENV_WRITTEN_AT + 30 * 86_400.0, 12.0),
    ],
)
def test_staleness_verdict_never_depends_on_the_current_clock(
    tmp_path, monkeypatch, now_realtime: float, now_monotonic: float
) -> None:
    # The Pi has no RTC, so a forward NTP step at boot is routine. A comparison of
    # a realtime age with a monotonic age fails open on it.
    _outputd_env(tmp_path, monkeypatch)
    _stub_start_instant(monkeypatch, _ENV_WRITTEN_AT - 10.0)
    monkeypatch.setattr(
        aec_init,
        "time",
        types.SimpleNamespace(
            monotonic=lambda: now_monotonic,
            time=lambda: now_realtime,
            sleep=lambda _s: None,
        ),
    )

    assert "has not loaded the current output declaration" in (
        aec_init.outputd_env_staleness()
    )


def test_staleness_is_inert_without_a_declaration_on_this_box(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JASPER_OUTPUTD_ENV_FILE", str(tmp_path / "absent.env"))
    calls = _stub_systemctl_show(monkeypatch, "@1786127844\n")

    assert aec_init.outputd_env_staleness() == ""
    assert calls == []


def test_require_outputd_env_loaded_hands_the_staleness_reason_to_the_caller(
    monkeypatch,
) -> None:
    # main() logs this text as the park reason, and /state shows it.
    monkeypatch.setattr(
        aec_init,
        "outputd_env_staleness",
        lambda _env=None: "jasper-outputd.service started 4.0s before /x.env",
    )

    with pytest.raises(aec_init.OutputdEnvStale) as excinfo:
        aec_init.require_outputd_env_loaded(timeout=0.0)

    assert str(excinfo.value) == (
        "jasper-outputd.service started 4.0s before /x.env"
    )


def test_require_outputd_env_loaded_returns_when_the_restart_lands(
    monkeypatch,
) -> None:
    verdicts = ["outputd is stale", "outputd is stale", ""]
    monkeypatch.setattr(
        aec_init, "outputd_env_staleness", lambda _env=None: verdicts.pop(0)
    )

    aec_init.require_outputd_env_loaded(timeout=30.0, interval=0.0)

    assert verdicts == []


def test_require_outputd_env_loaded_is_bounded_and_does_not_spin_forever(
    monkeypatch,
) -> None:
    polls = 0

    def always_stale(_env=None):
        nonlocal polls
        polls += 1
        return "outputd is stale"

    monkeypatch.setattr(aec_init, "outputd_env_staleness", always_stale)

    with pytest.raises(aec_init.OutputdEnvStale):
        aec_init.require_outputd_env_loaded(timeout=0.05, interval=0.01)

    assert 0 < polls < 100


def test_collect_reference_queue_checks_ordering_before_reading_status(
    monkeypatch,
) -> None:
    # Raised inside the poll, an OutputdEnvStale would be swallowed by the loop's
    # own ChipInitError handler.
    reads: list[str] = []
    monkeypatch.setattr(
        aec_init, "read_status_socket", lambda path: reads.append(path) or {}
    )
    monkeypatch.setattr(
        aec_init,
        "require_outputd_env_loaded",
        lambda **_kwargs: (_ for _ in ()).throw(aec_init.OutputdEnvStale("stale")),
    )

    with pytest.raises(aec_init.OutputdEnvStale):
        aec_init.collect_reference_queue("hw:CARD=Array,DEV=0")

    assert reads == []


def test_production_chip_profile_defers_when_outputd_predates_its_declaration(
    tmp_path, monkeypatch, caplog
) -> None:
    dev = _FakeXvfDevice()
    _install_fake_xvf(monkeypatch, dev)
    monkeypatch.setenv("JASPER_AEC_CHIP_AEC_ENABLED", "1")
    plan = xvf3800.SQUARE_FIXED_150_210_PLAN
    identity = AlignmentIdentity(
        "xvf3800_legacy_square_6ch", "XVF3800-001", "firmware", plan.plan_id,
        xvf3800.chip_aec_fixed_profile_fingerprint(plan),
        "apple_usb_c_dongle", "usb-serial:DWH00000000000002",
        "single:outputd_dac", "S16_LE", 48_000, 2, 128, 384,
    )
    monkeypatch.setattr(
        aec_init, "load_artifact", lambda: AlignmentArtifact(identity, 245, -38)
    )
    _outputd_env(tmp_path, monkeypatch)
    _stub_start_instant(monkeypatch, _ENV_WRITTEN_AT - 20.0)
    reads: list[str] = []
    monkeypatch.setattr(
        aec_init, "read_status_socket", lambda path: reads.append(path) or {}
    )
    real_guard = aec_init.require_outputd_env_loaded
    monkeypatch.setattr(
        aec_init,
        "require_outputd_env_loaded",
        lambda **kwargs: real_guard(timeout=0.0, **kwargs),
    )
    caplog.set_level("ERROR", logger="jasper.aec_init")

    assert aec_init.main() == aec_init.OUTPUTD_ENV_STALE_EXIT

    assert _write_map(dev) == {"SHF_BYPASS": [1]}
    assert reads == []
    fields = event_fields(caplog, "chip_aec_init.result")
    # `deferred`: the remedy is to wait for outputd, not to commission.
    assert fields["outcome"] == "deferred"
    assert aec_init.OUTPUTD_UNIT in fields["action"]


def test_guard_watches_the_same_env_file_the_outputd_unit_loads() -> None:
    # The guard fails open on an unreadable path, so a drift between these two
    # paths would disable it in silence.
    unit = (
        ROOT / "deploy" / "systemd" / "jasper-outputd.service"
    ).read_text(encoding="utf-8")

    assert f"EnvironmentFile=-{aec_init.OUTPUTD_ENV_PATH}\n" in unit


def test_a_hung_amixer_is_a_chip_profile_fault(monkeypatch) -> None:
    def hang(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(aec_init.subprocess, "run", hang)
    with pytest.raises(aec_init.ChipProfileError):
        aec_init.set_uac_unity("Array")


def test_settle_wait_fits_inside_the_calling_reconcilers_start_budget() -> None:
    # After an outputd_env_stale exit the bridge restart runs aec-init once more,
    # so two runs must fit inside the reconciler's TimeoutStartSec. A SIGTERM there
    # leaves voice stopped behind the validating marker.
    systemd = ROOT / "deploy" / "systemd"
    budget = seconds_for(
        (systemd / "jasper-aec-reconcile.service").read_text(encoding="utf-8"),
        "TimeoutStartSec",
    )
    init_timeout = seconds_for(
        (systemd / "jasper-aec-init.service").read_text(encoding="utf-8"),
        "TimeoutStartSec",
    )

    find_device_worst = 10.0        # _find_device: 10 attempts, 1 s apart
    queue_worst = 30.0              # collect_reference_queue's default timeout
    # The settle deadline is checked after a poll, so one systemctl probe can
    # overrun it.
    settle_worst = aec_init.OUTPUTD_ENV_SETTLE_SEC + aec_init.SYSTEMCTL_QUERY_TIMEOUT_SEC
    mixer_worst = 4 * aec_init.AMIXER_TIMEOUT_SEC
    inner_worst = find_device_worst + settle_worst + queue_worst + mixer_worst

    assert inner_worst == 59.0, "re-derive the budget comment if this moves"
    assert init_timeout > inner_worst
    # Run 1 exits within inner_worst; the re-run may hang to init's timeout.
    # 60 s is the headroom for the rest of the reconciler.
    assert budget - (inner_worst + init_timeout) >= 60.0
    # The installer runs the reconciler directly under its own bound.
    install = (ROOT / "deploy" / "lib" / "install" / "systemd-units.sh").read_text(
        encoding="utf-8"
    )
    (install_bound,) = re.findall(
        r"install_run_bounded (\d+) -- /usr/local/sbin/jasper-aec-reconcile ", install
    )
    assert float(install_bound) > budget


def test_a_parked_init_hands_the_box_to_the_reconciler() -> None:
    # A failure outside a reconcile pass must start the reconciler, which
    # publishes the disposition (ADR-0450).
    unit = (
        ROOT / "deploy" / "systemd" / "jasper-aec-init.service"
    ).read_text(encoding="utf-8")

    assert "OnFailure=jasper-aec-reconcile.service\n" in unit


def test_output_hardware_key_uses_deterministic_i2s_profile_and_card() -> None:
    assert aec_init.output_hardware_key(
        {"JASPER_AUDIO_DAC_ID": "hifiberry_dac8x"},
        _output_state(profile_id="hifiberry_dac8x", card_id="DAC8X", serial=None),
    ) == "i2s:hifiberry_dac8x:DAC8X"


@pytest.mark.parametrize(
    ("device", "linear", "writes_ok"),
    [
        ({}, True, lambda writes: "AEC_FIXEDBEAMSAZIMUTH_VALUES" not in writes),
        ({"fail_on": {"AUDIO_MGR_OP_L"}}, False,
         lambda writes: "AUDIO_MGR_OP_L" not in writes),
        ({"readback_overrides": {"AUDIO_MGR_OP_R": [0, 0]}}, False,
         lambda writes: writes["SHF_BYPASS"] == [1]),
    ],
    ids=("linear-without-beam-plan", "critical-write-fails", "readback-mismatch"),
)
def test_a_chip_profile_that_cannot_apply_fails_and_releases_the_device(
    monkeypatch, device, linear, writes_ok
) -> None:
    dev = _FakeXvfDevice(**device)
    if linear:
        _install_fake_xvf(monkeypatch, dev)
        monkeypatch.setenv("JASPER_AEC_CHIP_AEC_ENABLED", "1")
        monkeypatch.setenv("JASPER_XVF_VARIANT", "xvf3800_flex_linear_6ch")
    else:
        _arm_chip_aec(
            monkeypatch, dev, artifact=lambda: AlignmentArtifact(_live_identity(), 245, -38)
        )
    amixer_calls = _stub_amixer(monkeypatch)

    assert aec_init.main() == 1
    assert writes_ok(_write_map(dev))
    assert amixer_calls == []
    assert dev.dev.closed is True


def test_init_reports_missing_xvf_control_dependency(monkeypatch, caplog) -> None:
    class MissingXvfControlError(RuntimeError):
        pass

    def fail_find():
        raise MissingXvfControlError("XVF3800 USB control dependencies missing")

    fake_xvf = types.ModuleType("jasper.xvf")
    fake_xvf.xvf_host = types.SimpleNamespace(
        find=fail_find,
        XvfControlError=MissingXvfControlError,
    )
    monkeypatch.setitem(sys.modules, "jasper.xvf", fake_xvf)
    caplog.set_level("ERROR", logger="jasper.aec_init")

    assert aec_init.main() == 1

    assert event_fields(caplog, "chip_aec_init.result")["outcome"] == "failed"


# Chip-reference queue collection (#2253). A STATUS poll is too slow to assemble
# a window, so outputd publishes a ring of its recent writes and the collector
# folds them in. The fixtures carry each box's measured spread and cadence.

REFERENCE_PCM = "hw:CARD=Array,DEV=0"
DAC_RATE = 48_000
# outputd's chip_ref_writer.recent_writes_capacity; tests/platform/test_wire_contracts.py
# pins it to the STATUS snapshot outputd's own test commits.
RING_CAPACITY = 256


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.0)


class _WriterStream:
    def __init__(
        self,
        clock: _FakeClock,
        *,
        mix_period_frames: int,
        delays,
        lag: int = 0,
        stall_after: int | None = None,
        capacity: int = RING_CAPACITY,
        accept_wait: float = 0.25,
        reply_latency: float = 0.004,
    ) -> None:
        self.clock = clock
        self.mix_period_frames = mix_period_frames
        self.period_seconds = mix_period_frames / DAC_RATE
        self.burst = round(
            mix_period_frames * xvf3800.CHIP_AEC_REFERENCE_SAMPLE_RATE_HZ / DAC_RATE
        )
        self.delays = tuple(delays)
        self.lag = lag
        self.stall_after = stall_after
        self.capacity = capacity
        self.accept_wait = accept_wait
        self.reply_latency = reply_latency
        self.reads = 0
        self.snapshot_instants: list[float] = []
        self.writes_at_snapshot: list[int] = []
        self.counters = dict.fromkeys(aec_init.REFERENCE_WRITER_COUNTER_NAMES, 0)

    def _writes_completed(self) -> int:
        elapsed = int(self.clock.now / self.period_seconds) + 1
        return elapsed if self.stall_after is None else min(elapsed, self.stall_after)

    def _recent_writes(self, writes: int) -> list[dict]:
        first = max(writes - self.capacity, 0)
        return [
            {
                "frames_written": (index + 1) * self.burst,
                "snd_pcm_delay_frames": self.delays[index % len(self.delays)],
                "reference_sequence": index + 1 if index else None,
                "age_ms": int(
                    (self.clock.now - index * self.period_seconds) * 1_000
                ),
            }
            for index in range(first, writes)
        ]

    def __call__(self, _path: str) -> dict:
        self.reads += 1
        # The server's accept poll runs before the snapshot is taken.
        self.clock.now += self.accept_wait
        self.snapshot_instants.append(self.clock.now)
        writes = self._writes_completed()
        self.writes_at_snapshot.append(writes)
        age_ms = int((self.clock.now - (writes - 1) * self.period_seconds) * 1_000)
        writer = {
            "desired": True,
            "active": True,
            "status": "active",
            "reference_sequence_lag": self.lag,
            "snd_pcm_delay_sample_age_ms": age_ms,
            "last_write_age_ms": age_ms,
            "snd_pcm_delay_frames": self.delays[(writes - 1) % len(self.delays)],
            "frames_written": writes * self.burst,
            "recent_writes_capacity": self.capacity,
            "recent_writes": self._recent_writes(writes),
        }
        writer.update(self.counters)
        # The reply comes after it: the only gap between the snapshot and `now`.
        self.clock.now += self.reply_latency
        return {
            "backend": "alsa",
            "sink_mode": "single_alsa",
            "dac": {
                "pcm": "hw:CARD=DAC8x,DEV=0",
                "format": "S32_LE",
                "sample_rate": DAC_RATE,
                "period_frames": self.mix_period_frames,
                "buffer_frames": self.mix_period_frames * 3,
            },
            "mix": {"reference_sequence": writes},
            "reference_outputs": {
                "speaker_reference_source": "outputd_final_electrical",
                "speaker_reference_is_fallback": False,
                "speaker_reference_channels": xvf3800.CHIP_AEC_REFERENCE_CHANNELS,
                "chip_ref_pcm": REFERENCE_PCM,
                "chip_ref_sample_rate": xvf3800.CHIP_AEC_REFERENCE_SAMPLE_RATE_HZ,
                "chip_ref_period_frames": xvf3800.CHIP_AEC_REFERENCE_PERIOD_FRAMES,
                "chip_ref_buffer_frames": xvf3800.CHIP_AEC_REFERENCE_BUFFER_FRAMES,
                "chip_ref_transform": xvf3800.CHIP_AEC_REFERENCE_TRANSFORM,
                "chip_ref_writer": writer,
            },
        }


# jts.local: 128-frame mix period, 11-frame spread, commissioned median 285.
FINE_CADENCE_DELAYS = (285, 284, 286, 290, 279, 288, 283, 287, 281, 285)
# jts3: 1024-frame mix period, 86-frame spread (362..448). A 342-frame burst does
# not fit the writer's 256-frame ALSA ring, so every write blocks.
COARSE_CADENCE_DELAYS = (448, 445, 448, 362, 447, 401, 448, 430, 448, 419)


def test_the_fake_reply_has_only_keys_outputd_publishes() -> None:
    # aec-init reads these in loops, which test_wire_contracts' path walk cannot see.
    stream = _WriterStream(_FakeClock(), mix_period_frames=128, delays=FINE_CADENCE_DELAYS)
    reference = stream("")["reference_outputs"]
    contract = contract_at("outputd", ("reference_outputs",))
    assert reference.keys() <= contract.keys()
    assert reference["chip_ref_writer"].keys() <= contract["chip_ref_writer"].keys()


def _install_queue_stream(monkeypatch, stream, clock: _FakeClock) -> None:
    monkeypatch.setattr(aec_init, "read_status_socket", stream)
    monkeypatch.setattr(aec_init, "require_outputd_env_loaded", lambda **_kwargs: None)
    monkeypatch.setattr(aec_init, "time", clock)


def test_fine_cadence_box_still_settles_in_the_reference_window(monkeypatch) -> None:
    # K was measured with this window, so the coarse-cadence rule must not loosen it.
    clock = _FakeClock()
    stream = _WriterStream(clock, mix_period_frames=128, delays=FINE_CADENCE_DELAYS)
    _install_queue_stream(monkeypatch, stream, clock)

    _status, queue = aec_init.collect_reference_queue(REFERENCE_PCM)

    assert len(queue) >= alignment.QUEUE_SAMPLE_COUNT
    assert max(queue) - min(queue) <= alignment.QUEUE_MAX_SPREAD
    assert aec_init.QUEUE_MIN_WINDOW_SEC <= clock.now < aec_init.QUEUE_MIN_WINDOW_SEC + 1


def test_coarse_cadence_box_settles_inside_the_collection_budget(monkeypatch) -> None:
    # #2253. The blocking write makes this spread unavoidable, and aec-init's caller
    # allows 30 s.
    clock = _FakeClock()
    stream = _WriterStream(
        clock, mix_period_frames=1024, delays=COARSE_CADENCE_DELAYS, lag=1
    )
    _install_queue_stream(monkeypatch, stream, clock)

    _status, queue = aec_init.collect_reference_queue(REFERENCE_PCM)

    spread = max(queue) - min(queue)
    assert spread == 86, "the fixture carries jts3's measured spread"
    assert spread > alignment.QUEUE_MAX_SPREAD, "the old rule rejected this outright"
    assert stream.lag == 1, "the old rule rejected a lag of one outright"
    assert len(queue) >= alignment.required_queue_samples(spread)
    assert clock.now < 30.0
    assert stream.reads < len(queue)


def test_the_collected_window_is_one_runtime_sys_delay_accepts(monkeypatch) -> None:
    # An acceptance rule looser than runtime_sys_delay's would park every
    # coarse-cadence box after the poll passed. A window it rejects raises.
    clock = _FakeClock()
    stream = _WriterStream(
        clock, mix_period_frames=1024, delays=COARSE_CADENCE_DELAYS, lag=1
    )
    _install_queue_stream(monkeypatch, stream, clock)

    _status, queue = aec_init.collect_reference_queue(REFERENCE_PCM)

    assert alignment.runtime_sys_delay(400, queue) == 400 - alignment.median_samples(
        queue
    )


def test_an_outputd_without_the_sample_ring_is_named_not_guessed(
    monkeypatch, caplog
) -> None:
    # One reading per STATUS read cannot assemble a window inside the budget.
    caplog.set_level("WARNING", logger="jasper.aec_init")
    clock = _FakeClock()
    stream = _WriterStream(clock, mix_period_frames=1024, delays=(448,))

    def without_ring(path: str) -> dict:
        status = stream(path)
        del status["reference_outputs"]["chip_ref_writer"]["recent_writes"]
        return status

    _install_queue_stream(monkeypatch, without_ring, clock)

    with pytest.raises(aec_init.ChipInitError) as excinfo:
        aec_init.collect_reference_queue(REFERENCE_PCM)

    # ChipInitError carries no code, so only the message tells refusals apart.
    reason = str(excinfo.value)
    assert "no chip-ref sample ring" in reason
    assert "deploy an outputd that reports it" in reason
    fields = event_fields(caplog, "chip_aec_init.reference_queue")
    assert fields["outcome"] == "unstable"
    assert int(fields["samples"]) == 0
    assert int(fields["spread"]) == 0
    assert fields["reason"] and reason.endswith(fields["reason"])


def test_an_empty_sample_ring_is_a_writer_that_has_not_written_yet(
    monkeypatch,
) -> None:
    # A writer that has just opened its PCM has nothing to report yet.
    clock = _FakeClock()
    stream = _WriterStream(clock, mix_period_frames=1024, delays=(448,))
    status = stream(REFERENCE_PCM)
    status["reference_outputs"]["chip_ref_writer"]["recent_writes"] = []

    assert (
        aec_init.validate_reference_status(status, expected_pcm=REFERENCE_PCM).writes
        == ()
    )


def test_a_stalled_writer_still_fails_loudly(monkeypatch) -> None:
    # A stalled writer publishes the same ring forever; only the writer-level ages
    # show it.
    clock = _FakeClock()
    stream = _WriterStream(
        clock,
        mix_period_frames=1024,
        delays=COARSE_CADENCE_DELAYS,
        stall_after=4,
    )
    _install_queue_stream(monkeypatch, stream, clock)

    with pytest.raises(aec_init.ChipInitError) as excinfo:
        aec_init.collect_reference_queue(REFERENCE_PCM)

    assert "not ready" in str(excinfo.value)
    assert "age_ms is stale" in str(excinfo.value)
    assert clock.now >= 30.0, "a stall consumes the budget rather than short-circuiting"


def test_a_queue_that_never_holds_still_fails_with_its_own_numbers(
    monkeypatch, caplog
) -> None:
    caplog.set_level("WARNING", logger="jasper.aec_init")
    clock = _FakeClock()
    # The median walks 22 frames a second: past the 17 that the drift bound admits,
    # slow enough that the count rule and the retention ceiling do not refuse it
    # first. The spread grows without limit, so the budget is trimmed.
    stream = _WriterStream(
        clock,
        mix_period_frames=1024,
        delays=tuple(300 + (index * 22 * 1024) // DAC_RATE for index in range(4_096)),
    )
    _install_queue_stream(monkeypatch, stream, clock)

    with pytest.raises(aec_init.ChipInitError) as excinfo:
        aec_init.collect_reference_queue(REFERENCE_PCM, timeout=5.0)

    reason = str(excinfo.value)
    assert "chip-reference queue spread" in reason
    assert "halves" in reason and "held" in reason
    assert "retention window" not in reason, (
        "a closable-looking shortfall and an unclosable ceiling must stay "
        "distinguishable in the message"
    )
    fields = event_fields(caplog, "chip_aec_init.reference_queue")
    assert fields["outcome"] == "unstable"
    assert stream.reads > 1
    assert int(fields["status_reads"]) == stream.reads
    assert float(fields["poll_interval_ms"]) == round(
        aec_init.QUEUE_POLL_INTERVAL_SEC * 1_000, 1
    )
    assert int(fields["samples"]) > alignment.QUEUE_SAMPLE_COUNT
    assert int(fields["spread"]) > alignment.QUEUE_MAX_SPREAD
    assert int(fields["required"]) == alignment.required_queue_samples(
        int(fields["spread"])
    )
    assert int(fields["median"]) >= 300, "the fixture's readings start at 300"
    assert int(fields["median_drift"]) > alignment.QUEUE_MAX_MEDIAN_DRIFT, (
        "this queue was refused BECAUSE its halves disagreed; the field has to "
        "say so"
    )
    assert float(fields["held_sec"]) >= aec_init.QUEUE_MIN_WINDOW_SEC
    assert fields["reason"] and reason.endswith(fields["reason"])


def test_a_window_whose_median_walked_is_rejected_on_both_sides_of_the_edge() -> None:
    # The count rule cannot see drift: a walking queue satisfies any count in time.
    def window(step: int) -> tuple[int, ...]:
        # 400 readings at jts3's 86-frame spread clear the count rule at both
        # steps, so only drift differs.
        half = [362 + (index * 86) // 199 for index in range(200)]
        return tuple(half + [value + step for value in half])

    at_limit = window(alignment.QUEUE_MAX_MEDIAN_DRIFT)
    past_limit = window(alignment.QUEUE_MAX_MEDIAN_DRIFT + 1)
    for candidate in (at_limit, past_limit):
        spread = max(candidate) - min(candidate)
        assert len(candidate) >= alignment.required_queue_samples(spread)

    assert alignment.queue_median_drift(at_limit) == alignment.QUEUE_MAX_MEDIAN_DRIFT
    assert alignment.queue_window_is_stable(at_limit)
    assert (
        alignment.queue_median_drift(past_limit)
        == alignment.QUEUE_MAX_MEDIAN_DRIFT + 1
    )
    assert not alignment.queue_window_is_stable(past_limit)


def test_an_unperturbed_stream_closes_a_window(monkeypatch) -> None:
    # The control for the perturbation tests below.
    clock = _FakeClock()
    stream = _WriterStream(clock, mix_period_frames=1024, delays=(448,))
    _install_queue_stream(monkeypatch, stream, clock)

    _status, queue = aec_init.collect_reference_queue(REFERENCE_PCM)

    assert len(queue) >= alignment.QUEUE_SAMPLE_COUNT


def test_moving_error_counters_are_not_one_window(monkeypatch) -> None:
    # A median taken across an xrun, a reopen or a dropped period mixes two
    # pipeline states.
    clock = _FakeClock()
    stream = _WriterStream(clock, mix_period_frames=1024, delays=(448,))

    def tick(path: str) -> dict:
        status = stream(path)
        status["reference_outputs"]["chip_ref_writer"]["write_xrun_count"] = (
            stream.reads
        )
        return status

    _install_queue_stream(monkeypatch, tick, clock)

    with pytest.raises(aec_init.ReferenceCountersMovedError):
        aec_init.collect_reference_queue(REFERENCE_PCM)


def test_the_ring_cannot_rebuild_a_window_across_a_seam(monkeypatch) -> None:
    # The next read hands the discarded pre-seam readings straight back, so the
    # window also needs an admission floor.
    clock = _FakeClock()
    stream = _WriterStream(clock, mix_period_frames=1024, delays=(448,))
    clock.now = 6.0  # a full ring of history exists before the seam

    def tick_once(path: str) -> dict:
        status = stream(path)
        if stream.reads > 1:
            status["reference_outputs"]["chip_ref_writer"]["write_xrun_count"] = 1
        return status

    _install_queue_stream(monkeypatch, tick_once, clock)
    seam_at = 6.0 + aec_init.QUEUE_POLL_INTERVAL_SEC

    _status, queue = aec_init.collect_reference_queue(REFERENCE_PCM)

    # Every reading in the accepted window was written after the seam.
    assert clock.now - seam_at >= aec_init.QUEUE_MIN_WINDOW_SEC
    assert len(queue) <= (clock.now - seam_at) / (1024 / DAC_RATE) + 1


def test_an_intermittent_counter_tick_still_closes_inside_the_budget(
    monkeypatch,
) -> None:
    clock = _FakeClock()
    stream = _WriterStream(
        clock, mix_period_frames=1024, delays=COARSE_CADENCE_DELAYS, lag=1
    )

    def one_tick(path: str) -> dict:
        status = stream(path)
        if stream.reads > 1:
            status["reference_outputs"]["chip_ref_writer"]["write_xrun_count"] = 1
        return status

    _install_queue_stream(monkeypatch, one_tick, clock)

    _status, queue = aec_init.collect_reference_queue(REFERENCE_PCM)

    assert len(queue) >= alignment.required_queue_samples(max(queue) - min(queue))
    assert clock.now < 30.0


def test_a_rewound_write_counter_splits_the_window(monkeypatch) -> None:
    # An outputd restart resets the writer's cumulative frame counter, which is the
    # ring entries' identity.
    held = [aec_init.ReferenceWrite(delay=448, frames=4_096, sequence=9, age_ms=0)]
    window = aec_init._merge_writes([], held, now=10.0, floor=0.0)
    assert len(window) == 1, "the control: an ordinary fold keeps the reading"

    forward = [aec_init.ReferenceWrite(delay=448, frames=4_437, sequence=10, age_ms=0)]
    assert len(aec_init._merge_writes(window, forward, now=10.5, floor=0.0)) == 2

    restarted = [aec_init.ReferenceWrite(delay=448, frames=341, sequence=1, age_ms=0)]
    with pytest.raises(aec_init.ChipInitError, match="did not progress cleanly"):
        aec_init._merge_writes(window, restarted, now=10.5, floor=0.0)


def test_a_ring_out_of_write_order_is_refused(monkeypatch) -> None:
    # Entries are deduplicated by their cumulative frame count.
    clock = _FakeClock()
    stream = _WriterStream(clock, mix_period_frames=1024, delays=(448, 449, 450))
    clock.now = 1.0
    status = stream(REFERENCE_PCM)
    writes = status["reference_outputs"]["chip_ref_writer"]["recent_writes"]
    assert len(writes) >= 3
    writes[1]["frames_written"] = writes[0]["frames_written"]

    with pytest.raises(aec_init.ChipInitError, match="not in write order"):
        aec_init.validate_reference_status(status, expected_pcm=REFERENCE_PCM)


def test_overlapping_reads_are_folded_in_once(monkeypatch) -> None:
    # Consecutive reads overlap by design. Assert on the window's contents, not on
    # elapsed time: duplicates scale with the number of reads, not with the clock.
    clock = _FakeClock()
    stream = _WriterStream(clock, mix_period_frames=1024, delays=(400,))
    _install_queue_stream(monkeypatch, stream, clock)

    placed: list[list[tuple[float, aec_init.ReferenceWrite]]] = []
    real_merge = aec_init._merge_writes
    monkeypatch.setattr(
        aec_init,
        "_merge_writes",
        lambda w, r, now, floor: placed.append(real_merge(w, r, now, floor))
        or placed[-1],
    )

    _status, queue = aec_init.collect_reference_queue(REFERENCE_PCM)

    frames = [write.frames for _at, write in placed[-1]]
    assert len(frames) == len(queue)
    assert len(set(frames)) == len(frames), "the same write was folded in twice"
    assert frames == sorted(frames)
    produced = stream.writes_at_snapshot[-1] - stream.writes_at_snapshot[0]
    assert len(queue) <= produced, (
        f"{len(queue)} readings from {produced} writes the writer made"
    )
    # The reads did overlap, or nothing above is exercised.
    assert stream.reads * RING_CAPACITY > len(queue)


def test_the_window_slides_so_one_outlier_ages_out(monkeypatch) -> None:
    # One wild write inflates the spread, and the spread inflates the required count.
    clock = _FakeClock()
    # The outlier sits past write 12, after the counter baseline; before it, the
    # floor would exclude it and the horizon would go untested.
    delays = (448,) * 14 + (4_400,) + (448,) * 4_095
    stream = _WriterStream(clock, mix_period_frames=1024, delays=delays)
    _install_queue_stream(monkeypatch, stream, clock)

    _status, queue = aec_init.collect_reference_queue(REFERENCE_PCM)

    assert max(queue) - min(queue) == 0, "the outlier left the window"
    # A spread of 3952 needs more readings than the window retains.
    assert clock.now > aec_init.QUEUE_WINDOW_MAX_SEC
    assert clock.now < 30.0


def test_a_writer_further_behind_than_the_pipelining_ceiling_is_rejected() -> None:
    # Two periods: one being written, one published before the writer dequeued it.
    clock = _FakeClock()
    behind = _WriterStream(
        clock,
        mix_period_frames=1024,
        delays=(448,),
        lag=aec_init.MAX_REFERENCE_PERIODS_IN_FLIGHT + 1,
    )(REFERENCE_PCM)

    with pytest.raises(aec_init.ChipInitError, match="mix periods behind"):
        aec_init.validate_reference_status(behind, expected_pcm=REFERENCE_PCM)

    at_ceiling = _WriterStream(
        clock,
        mix_period_frames=1024,
        delays=(448,),
        lag=aec_init.MAX_REFERENCE_PERIODS_IN_FLIGHT,
    )(REFERENCE_PCM)

    assert aec_init.validate_reference_status(
        at_ceiling, expected_pcm=REFERENCE_PCM
    ).writes


def test_the_placement_bias_is_the_reply_not_the_accept_wait(monkeypatch) -> None:
    # outputd's state server waits in its accept poll before it takes the snapshot,
    # so only the reply separates the snapshot from the collector's `now`.
    biases: list[float] = []
    for accept_wait in (0.25, 0.5):
        clock = _FakeClock()
        stream = _WriterStream(
            clock,
            mix_period_frames=1024,
            delays=(448,),
            accept_wait=accept_wait,
            reply_latency=0.004,
        )
        _install_queue_stream(monkeypatch, stream, clock)

        placed: list[list[tuple[float, aec_init.ReferenceWrite]]] = []
        real_merge = aec_init._merge_writes

        def capture(window, writes, now, floor, _real=real_merge, _out=placed):
            merged = _real(window, writes, now, floor)
            _out.append(merged)
            return merged

        monkeypatch.setattr(aec_init, "_merge_writes", capture)
        aec_init.collect_reference_queue(REFERENCE_PCM)
        monkeypatch.setattr(aec_init, "_merge_writes", real_merge)

        # The true instant is that read's snapshot minus the reading's own age.
        window = placed[-1]
        newest_at, newest = max(window, key=lambda item: item[0])
        snapshot_at = stream.snapshot_instants[-1]
        biases.append(newest_at - (snapshot_at - newest.age_ms / 1_000))

    assert all(abs(bias - 0.004) < 1e-6 for bias in biases), biases
    assert biases[0] == pytest.approx(biases[1]), (
        "the accept wait doubled and the placement bias did not move: it "
        "precedes the snapshot, so it is not part of the bias"
    )
    # Sampling `now` before the read would move the floor earlier, the loosening
    # direction.
    assert max(biases) < aec_init.QUEUE_MIN_WINDOW_SEC / 100


def test_the_window_never_reaches_back_before_its_counter_baseline(
    monkeypatch,
) -> None:
    # The counters were never observed before the baseline, so a seam there is
    # invisible, and the split-half drift bound cannot see a leading-edge step.
    clock = _FakeClock()
    clock.now = 6.0  # a full ring of history exists before the first read
    stream = _WriterStream(clock, mix_period_frames=1024, delays=(448,))
    _install_queue_stream(monkeypatch, stream, clock)

    placed: list[list[tuple[float, aec_init.ReferenceWrite]]] = []
    real_merge = aec_init._merge_writes
    monkeypatch.setattr(
        aec_init,
        "_merge_writes",
        lambda w, r, now, floor: placed.append(real_merge(w, r, now, floor))
        or placed[-1],
    )

    aec_init.collect_reference_queue(REFERENCE_PCM)

    baseline_at = stream.snapshot_instants[0] + stream.reply_latency
    earliest = min(at for at, _write in placed[-1])
    assert earliest >= baseline_at, (
        "a reading from before the counter baseline was admitted; no instant "
        "in the window's lower half was ever checked for a seam"
    )
    # The ring did offer older readings, or this proves nothing.
    assert stream.snapshot_instants[0] > aec_init.QUEUE_WINDOW_MAX_SEC / 4


def test_the_horizon_is_what_caps_the_spread_a_cadence_can_answer_for() -> None:
    # The retained count is cadence x horizon, so the horizon, not the 30 s budget,
    # caps the spread. The comment on QUEUE_WINDOW_MAX_SEC states both caps.
    for writes_per_sec, stated_cap in ((DAC_RATE / 1024, 109), (DAC_RATE / 128, 309)):
        retained = int(writes_per_sec * aec_init.QUEUE_WINDOW_MAX_SEC)
        assert alignment.required_queue_samples(stated_cap) <= retained
        assert alignment.required_queue_samples(stated_cap + 1) > retained
    # jts3 measures 86 against its cap of 109.
    assert alignment.required_queue_samples(86) <= int(
        DAC_RATE / 1024 * aec_init.QUEUE_WINDOW_MAX_SEC
    )


def test_a_spread_past_the_horizon_names_the_ceiling_not_a_shortfall(
    monkeypatch,
) -> None:
    # A shortfall message would send an operator after a longer budget that can
    # never close it.
    clock = _FakeClock()
    # 220 frames of spread needs ~1512 readings; the horizon retains 375.
    stream = _WriterStream(
        clock, mix_period_frames=1024, delays=(448, 668) * 2_048
    )
    _install_queue_stream(monkeypatch, stream, clock)

    with pytest.raises(aec_init.ChipInitError) as excinfo:
        aec_init.collect_reference_queue(REFERENCE_PCM)

    reason = str(excinfo.value)
    assert "retention window" in reason
    assert "wider than this output cadence can carry K at" in reason
    assert "held" not in reason, "a closable shortfall would misattribute this"


def test_a_moved_live_queue_arms_the_delay_k_resolves_without_disclosure(
    monkeypatch, alignment_record
) -> None:
    # Every outputd restart re-opens the chip-reference PCM at a different fill, and
    # K - live median absorbs it (ADR-0223).
    dev = _FakeXvfDevice()
    _arm_chip_aec(
        monkeypatch, dev, artifact=lambda: AlignmentArtifact(_live_identity(), 245, 45)
    )
    monkeypatch.setattr(
        aec_init, "collect_reference_queue",
        lambda _pcm: ({"reference_outputs": {}}, (266,) * 8),
    )

    assert aec_init.main() == 0

    writes = _write_map(dev)
    assert writes["SHF_BYPASS"] == [0]
    assert writes["AUDIO_MGR_SYS_DELAY"] == [245 - 266]
    assert _published(alignment_record) == alignment_health(chip_aec_health.APPLIED)


def test_a_queue_that_resolves_past_the_driver_cap_leaves_the_chip_bypassed(
    monkeypatch, alignment_record
) -> None:
    # Driver cap: outside CHIP_AEC_SYS_DELAY_MIN..MAX no delay is written, not even
    # a clamped one.
    dev = _FakeXvfDevice()
    _arm_chip_aec(
        monkeypatch, dev, artifact=lambda: AlignmentArtifact(_live_identity(), 245, -38)
    )
    monkeypatch.setattr(
        aec_init, "collect_reference_queue",
        lambda _pcm: (
            {"reference_outputs": {}},
            (245 - xvf3800.CHIP_AEC_SYS_DELAY_MIN + 1,) * 8,
        ),
    )

    assert aec_init.main() == 1

    writes = _write_map(dev)
    assert writes["SHF_BYPASS"] == [1]
    assert "AUDIO_MGR_SYS_DELAY" not in writes


def test_the_load_bearing_queue_literals_are_what_the_derivations_assume() -> None:
    # The fixtures are built from these, so they cannot catch a change. The minimum
    # window is seven 0.25 s intervals (1.75 s), rounded up.
    assert aec_init.MAX_REFERENCE_PERIODS_IN_FLIGHT == 2
    assert aec_init.QUEUE_MIN_WINDOW_SEC == 2.0
    assert alignment.QUEUE_MAX_MEDIAN_DRIFT == 17
    assert alignment.QUEUE_DRIFT_NOISE_SIGMAS == 3
    # Commissioning side only (ADR-0223).
    assert alignment.MIN_EDGE_MARGIN == 8
    assert (
        aec_init.QUEUE_MIN_WINDOW_SEC
        >= (alignment.QUEUE_SAMPLE_COUNT - 1) * aec_init.QUEUE_POLL_INTERVAL_SEC
    )
    # The sliding horizon must leave room for the minimum window several times
    # over, or an outlier ageing out would take the whole window with it.
    assert aec_init.QUEUE_WINDOW_MAX_SEC >= 4 * aec_init.QUEUE_MIN_WINDOW_SEC
