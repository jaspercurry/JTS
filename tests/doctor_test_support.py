# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Narrow shared helpers for the jasper-doctor domain test modules."""

import grp
import os
import time

from jasper.cli import doctor
from jasper.cli.doctor import _evidence
from jasper.control.audio_signal_path import SIGNAL_PATH_CODES
from jasper.voice.config import Config
from jasper.output.classify import OutputCardFact, OutputHardwareState, write_state


def _make_unit_states_fake(
    overrides: dict[str, dict[str, object]] | None = None, *,
    unavailable: bool = False,
    default_active_state: str = "active",
    default_load_state: str = "loaded",
):
    """Table-driven double for ``_evidence.read_unit_states`` (also
    ``jasper.platform.service_units.read_unit_states``, the same function).
    """
    overrides = overrides or {}

    def fake(units, *, timeout):
        if unavailable:
            return None
        out = {}
        for unit in units:
            base = {
                "unit": unit,
                "load_state": default_load_state,
                "active_state": default_active_state,
                "sub_state": "running",
                "unit_file_state": "enabled",
                "result": "success",
                "n_restarts": 0,
                "main_pid": 0,
                "tasks_current": None,
                "memory_current_bytes": None,
                "cpu_usage_nsec": None,
                "control_group": "",
                "active_enter_timestamp_monotonic": None,
            }
            base.update(overrides.get(unit, {}))
            out[unit] = base
        return out

    return fake


def _stub_unit_active_states(monkeypatch, active: dict[str, str]) -> None:
    """`_evidence.read_unit_states` stand-in: units in `active` report that
    ActiveState; every other rostered unit reads inactive."""
    monkeypatch.setattr(
        _evidence, "read_unit_states",
        _make_unit_states_fake(
            {u: {"active_state": s} for u, s in active.items()},
            default_active_state="inactive",
        ),
    )


def _bootloop_marker(monkeypatch, tmp_path, payload: str | None) -> None:
    p = tmp_path / "bootloop-state.json"
    monkeypatch.setenv("JASPER_BOOTLOOP_MARKER_FILE", str(p))
    if payload is not None:
        p.write_text(payload, encoding="utf-8")


def _seed_signal_path(code: str | None, *, warmup: bool = False) -> None:
    """Seed jasper-control's /system/snapshot with one signal-path code, or
    with the transport error that means the daemon is unreachable."""
    payload = (
        None if code is None
        else {"audio_health": {
            "signal_path": {
                "code": code, "headline": "headline", "status": "issue",
                "silent": getattr(SIGNAL_PATH_CODES.get(code), "silent", None),
            },
            "technical": {"sampler": {"warmup_active": warmup}},
        }}
    )
    _evidence.evidence.seed(
        "control_system_snapshot",
        _evidence.StatusRead(payload, None if payload else OSError("refused")),
    )


def _registered_check_names() -> set[str]:
    """Return function names of every check registered via ``run_async``."""
    return {check.func.__name__ for check in doctor.registered_checks()}


def _own_group() -> str:
    return grp.getgrgid(os.getgid()).gr_name


def _pretend_group_is_jasper(monkeypatch):
    """CI has no `jasper` group; resolve every gid to it."""
    import grp
    import types

    monkeypatch.setattr(
        grp, "getgrgid", lambda _gid: types.SimpleNamespace(gr_name="jasper")
    )


def _fresh_cfg(monkeypatch, **vars_) -> Config:
    """Build a ``Config`` with only the requested provider vars set."""
    drop = [
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "XAI_API_KEY",
        "JASPER_VOICE_PROVIDER",
        "JASPER_GEMINI_MODEL",
        "SPOTIFY_CLIENT_ID",
    ]
    for variable in drop:
        monkeypatch.delenv(variable, raising=False)
    defaults = {"JASPER_VOICE_PROVIDER": "gemini"}
    for key, value in {**defaults, **vars_}.items():
        monkeypatch.setenv(key, value)
    return Config.from_env()


def _write_identity_env(
    tmp_path, monkeypatch, *, collision="0", drift="0", checked_age_sec=0.0,
    avahi="jts3.local",
):
    """Lay down a reconciler-shaped identity.env and point the doctor at it."""
    path = tmp_path / "identity.env"
    path.write_text(
        "JASPER_IDENTITY_OS_HOSTNAME=jts3\n"
        f"JASPER_IDENTITY_AVAHI_HOSTNAME={avahi}\n"
        "JASPER_IDENTITY_CONFIGURED_HOSTNAME=jts3.local\n"
        "JASPER_IDENTITY_AVAHI_AVAILABLE=1\n"
        f"JASPER_IDENTITY_COLLISION={collision}\n"
        f"JASPER_IDENTITY_DRIFT={drift}\n"
    )
    monkeypatch.setenv("JASPER_IDENTITY_FILE", str(path))
    stamp = tmp_path / "jasper-identity.checked"
    if checked_age_sec is not None:
        stamp.touch()
        checked_at = time.time() - checked_age_sec
        os.utime(stamp, (checked_at, checked_at))
    monkeypatch.setenv("JASPER_IDENTITY_CHECKED_FILE", str(stamp))
    return path


def _grouping_cfg(**overrides):
    from jasper.grouping.config import (
        DEFAULT_BUFFER_MS,
        DEFAULT_CODEC,
        GroupingConfig,
    )

    values = {
        "enabled": False,
        "role": "",
        "channel": "stereo",
        "bond_id": "",
        "leader_addr": "",
        "buffer_ms": DEFAULT_BUFFER_MS,
        "codec": DEFAULT_CODEC,
        "error": None,
    }
    values.update(overrides)
    return GroupingConfig(**values)


def record_active_dac(
    profile_id: str, *, card_id: str | None = None, status: str = "ready",
) -> None:
    """Write the reconciler's record naming ``profile_id`` at the path conftest
    isolates, so a check resolves the DAC the way a live box does."""
    children = (
        (OutputCardFact(card_id=card_id, device_id=profile_id),) if card_id else ()
    )
    write_state(
        OutputHardwareState(
            profile_id=profile_id,
            profile_label=profile_id,
            status=status,
            physical_output_count=2,
            selected_card_id=card_id or profile_id,
            child_devices=children,
        ),
        os.environ["JASPER_OUTPUT_HARDWARE_STATE_PATH"],
    )
