# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The doctor's unit table: the failed/stuck sweep and the must-be-active rows."""
from __future__ import annotations

import pytest

from jasper.cli.doctor import _evidence, _shared, renderers, units
from jasper.cli.doctor._registry import registered_checks
from jasper.audio_control.mic_presence import MicPresence
from jasper.platform import service_units
from jasper.playback_state.music_sources import Source
from jasper.voice.provider_state import ActiveProviderState

from .doctor_test_support import _make_unit_states_fake, _seed_signal_path

# The reason each unit's down state reported before the table existed.
_DOWN_REASON = {
    "jasper-input.service": "required_unit_inactive",
    "jasper-accessory-reconcile.path": "required_unit_inactive",
    "jasper-web.socket": "required_unit_inactive",
    "jasper-mux.service": "mux_not_active",
    "nqptp.service": "nqptp_not_active",
    "shairport-sync.service": "shairport_not_active",
    "librespot.service": "librespot_not_active",
    "bluealsa.service": "bluealsa_not_active",
    "bluealsa-aplay.service": "bluealsa_not_active",
}
_ROW_OF = {u.name: u.row for u in units.UNITS if u.row is not None}


@pytest.fixture
def unit_states(monkeypatch):
    monkeypatch.setattr(units, "parked_follower_result", lambda _label: None)
    monkeypatch.setattr(units, "source_intent_enabled", lambda _source: True)

    def seed(overrides=None, **kw):
        monkeypatch.setattr(
            _evidence, "read_unit_states", _make_unit_states_fake(overrides, **kw),
        )

    return seed


@pytest.mark.parametrize(
    "overrides, status, reason",
    [
        ({}, "ok", ""),
        ({"librespot.service": {"active_state": "failed", "n_restarts": 5}},
         "fail", units.REASON_UNITS_FAILED_OR_UNSTABLE),
        # NRestarts is cumulative until reset-failed or a reboot.
        ({"jasper-voice.service": {"n_restarts": 2}},
         "ok", units.REASON_UNITS_RESTARTED),
        ({"jasper-fanin-coupling-auto.service": {"active_state": "failed"}},
         "fail", units.REASON_UNITS_FAILED_OR_UNSTABLE),
        # `activating` is a oneshot's normal mid-pass state.
        ({"jasper-grouping-reconcile.service": {"active_state": "activating"}},
         "ok", ""),
        ({"jasper-voice.service": {"active_state": "activating"}},
         "fail", units.REASON_UNITS_FAILED_OR_UNSTABLE),
        # Audio-path daemons have rows of their own: one fault, one row.
        ({"jasper-camilla.service": {"active_state": "failed"}}, "ok", ""),
        ({"jasper-outputd.service": {"active_state": "failed"}}, "ok", ""),
    ],
    ids=[
        "all-active", "failed", "restarts", "failed-oneshot",
        "oneshot-in-flight", "daemon-stuck", "camilla-not-swept",
        "outputd-not-swept",
    ],
)
def test_runtime_state_sweep(unit_states, overrides, status, reason):
    unit_states(overrides)

    result = units.check_service_runtime_state()

    assert (result.status, result.reason) == (status, reason)


def test_every_table_unit_is_on_the_batched_roster():
    """`evidence.unit_states()` reads only the roster; a unit off it is never
    in the batch and the sweep silently no-ops on it."""
    for unit in units.UNITS:
        assert unit.name in service_units.DOCTOR_UNIT_ROSTER, unit.name


def test_rows_cover_exactly_the_units_that_had_a_liveness_row():
    assert set(_ROW_OF) == set(_DOWN_REASON)


@pytest.mark.parametrize("unit", sorted(_DOWN_REASON))
@pytest.mark.parametrize("state", [
    {"active_state": "inactive"},
    {"active_state": "inactive", "load_state": "not-found"},
    {"active_state": "failed"},
    {"active_state": "activating"},
])
def test_a_down_unit_fails_its_row_with_its_reason(unit_states, unit, state):
    unit_states({unit: state})

    result = units.judge_row(_ROW_OF[unit])

    if _ROW_OF[unit].only_inactive and state["active_state"] != "inactive":
        # The sweep owns failed and stuck states.
        assert (result.status, result.reason) == ("ok", "")
    else:
        assert (result.status, result.reason) == ("fail", _DOWN_REASON[unit])


@pytest.mark.parametrize(
    "unit, state, reason",
    [
        ("jasper-input.service", "failed", units.REASON_UNITS_FAILED_OR_UNSTABLE),
        ("jasper-input.service", "activating",
         units.REASON_UNITS_FAILED_OR_UNSTABLE),
        ("jasper-web.socket", "failed", units.REASON_UNITS_FAILED_OR_UNSTABLE),
        ("jasper-input.service", "inactive", "required_unit_inactive"),
    ],
)
def test_one_down_required_unit_is_one_core_fail_row(
    unit_states, unit, state, reason,
):
    unit_states({unit: {"active_state": state}})

    results = [
        c.func() for c in registered_checks(core_only=True, only="units")
    ]

    assert [(r.status, r.reason) for r in results if r.status == "fail"] == [
        ("fail", reason),
    ]


def test_a_row_with_no_unit_record_is_skipped(monkeypatch, unit_states):
    unit_states()
    monkeypatch.setattr(_evidence.evidence, "unit_state", lambda _unit: None)

    result = units.judge_row(units.BLUEALSA)

    assert (result.status, result.reason) == (
        "skipped", _shared.REASON_SYSTEMCTL_UNAVAILABLE,
    )


def test_a_row_judges_the_units_it_has_records_for(monkeypatch, unit_states):
    unit_states({"bluealsa.service": {"active_state": "inactive"}})
    real = _evidence.evidence.unit_state
    monkeypatch.setattr(
        _evidence.evidence, "unit_state",
        lambda unit: None if unit == "bluealsa-aplay.service" else real(unit),
    )

    result = units.judge_row(units.BLUEALSA)

    assert (result.status, result.reason) == ("fail", "bluealsa_not_active")


@pytest.mark.parametrize("unit", sorted(_DOWN_REASON))
def test_an_active_unit_passes_its_row(unit_states, unit):
    unit_states()

    assert units.judge_row(_ROW_OF[unit]).status == "ok"


@pytest.mark.parametrize(
    "row", [r for r in dict.fromkeys(_ROW_OF.values()) if r.stops_when_parked],
    ids=lambda r: r.label,
)
def test_a_parked_follower_is_ok_not_down(monkeypatch, unit_states, row):
    unit_states(default_active_state="inactive")
    monkeypatch.setattr(
        units, "parked_follower_result", _shared.parked_follower_result,
    )
    monkeypatch.setattr(
        _evidence.evidence, "parked_bonded_follower", lambda: True,
    )

    result = units.judge_row(row)

    assert (result.status, result.reason) == (
        "ok", _shared.REASON_PARKED_BONDED_FOLLOWER,
    )


@pytest.mark.parametrize(
    "row", [r for r in dict.fromkeys(_ROW_OF.values()) if r.source is not None],
    ids=lambda r: r.label,
)
def test_a_source_turned_off_is_ok_not_down(monkeypatch, unit_states, row):
    unit_states(default_active_state="inactive")
    monkeypatch.setattr(units, "source_intent_enabled", lambda _source: False)

    result = units.judge_row(row)

    assert (result.status, result.reason) == ("ok", _shared.REASON_SOURCE_OFF)


@pytest.mark.parametrize(
    "source, fails",
    # origin/main before the table: Spotify 1, AirPlay 3, Bluetooth 2. The
    # third AirPlay row was nqptp's, which kept no other half.
    [(Source.SPOTIFY, 1), (Source.AIRPLAY, 2), (Source.BLUETOOTH, 2)],
)
def test_an_unreadable_source_intent_fails_its_renderer_rows_only(
    monkeypatch, unit_states, source, fails,
):
    unit_states()
    monkeypatch.setattr(renderers, "parked_follower_result", lambda _label: None)

    def intent(asked):
        if asked == source:
            raise RuntimeError("bad source intent")
        return True

    monkeypatch.setattr(units, "source_intent_enabled", intent)
    monkeypatch.setattr(renderers, "source_intent_enabled", intent)
    rows = {
        Source.SPOTIFY: [renderers.check_librespot_binary],
        Source.AIRPLAY: [
            renderers.check_shairport_sync_ap2,
            renderers.check_airplay_advert_resolves,
        ],
        Source.BLUETOOTH: [
            renderers.check_bluetooth_radio,
            renderers.check_bluetooth_pairing_policy,
        ],
    }[source]
    results = [check() for check in rows] + [
        units.judge_row(row) for row in dict.fromkeys(_ROW_OF.values())
        if row.source == source
    ]

    invalid = [r for r in results if r.reason == _shared.REASON_SOURCE_INTENT_INVALID]
    assert [r.status for r in invalid].count("fail") == fails
    assert {r.status for r in invalid} <= {"fail", "skipped"}


@pytest.mark.parametrize("row", list(dict.fromkeys(_ROW_OF.values())),
                         ids=lambda r: r.label)
def test_no_systemctl_skips_the_row(unit_states, row):
    unit_states(unavailable=True)

    result = units.judge_row(row)

    assert (result.status, result.reason) == (
        "skipped", _shared.REASON_SYSTEMCTL_UNAVAILABLE,
    )


def test_the_deploy_gate_judges_exactly_these_units_down():
    """`--core` fails on these units being down, and only these; every unit
    in the table fails it when `failed` or stuck (the sweep is core)."""
    core = {c.label for c in registered_checks(core_only=True)}
    assert {
        name for name, row in _ROW_OF.items() if row.label in core
    } == {
        "jasper-input.service", "jasper-accessory-reconcile.path",
        "jasper-web.socket", "jasper-mux.service",
    }
    assert "check_service_runtime_state" in {
        c.func.__name__ for c in registered_checks(core_only=True)
    }


# ----------------------------------------------------- check_accessory_bridges


def test_check_accessory_bridges_warns_on_restart_loop(monkeypatch):
    monkeypatch.setattr(
        units.accessory_status, "snapshot",
        lambda: {
            "published": True,
            "bridges": {
                "hid": {"restarts": 3, "last_error": "ConnectionError"},
                "wiim_remote_mic": {"restarts": 0, "last_error": None},
            },
        },
    )

    result = units.check_accessory_bridges()

    assert (result.status, result.reason) == (
        "warn", units.REASON_ACCESSORY_BRIDGE_RESTART_LOOP,
    )


@pytest.mark.parametrize(
    ("armed", "link", "status", "reason"),
    [
        (True, {"connected": True, "subscribed": True}, "ok", ""),
        # Asleep is a remote's normal idle; the next press wakes it.
        (True, {"connected": False, "subscribed": False}, "ok", ""),
        (
            True, {"connected": True, "subscribed": False}, "warn",
            units.REASON_ACCESSORY_MIC_NOT_READY,
        ),
        (True, None, "warn", units.REASON_ACCESSORY_MIC_NOT_READY),
        # The reconciler's plan registers a paired remote it has not armed:
        # here its adapter never saw a BlueZ answer (ADR-0372) ...
        (
            False, {"connected": None, "subscribed": False}, "warn",
            units.REASON_ACCESSORY_MIC_NOT_ARMED,
        ),
        # ... and here jasper-input, which would run that adapter, is down.
        (False, "unpublished", "warn", units.REASON_ACCESSORY_MIC_NOT_ARMED),
    ],
    ids=[
        "ready", "asleep", "unsubscribed", "no_adapter", "not_armed",
        "not_armed_jasper_input_down",
    ],
)
def test_check_accessory_bridges_reports_each_registered_mics_readiness(
    monkeypatch, tmp_path, armed, link, status, reason,
):
    monkeypatch.setenv(
        "JASPER_ACCESSORY_MIC_ENV_FILE", str(tmp_path / "accessory-mics.env"),
    )
    (tmp_path / "accessory-adapters.env").write_text(
        "JASPER_MANUAL_MIC_SOURCES=wiim_remote_2=udp:9892\n",
    )
    bridges = {"hid": {"restarts": 0, "last_error": None}}
    if isinstance(link, dict):
        bridges["wiim_remote_2"] = {"restarts": 0, "last_error": None, "link": link}
    snap = (
        {"published": False, "bridges": {}} if link == "unpublished"
        else {"published": True, "bridges": bridges}
    )
    monkeypatch.setattr(units.accessory_status, "snapshot", lambda: snap)
    _evidence.evidence.seed(
        "mic_presence",
        MicPresence(
            present=True, accessory_sources=("wiim_remote_2",) if armed else (),
        ),
    )

    result = units.check_accessory_bridges()

    assert (result.status, result.reason) == (status, reason)


# --------------------------------------------------- check_voice_unit_running


def _stub_provider_state(monkeypatch, status: str) -> None:
    """Stub the SSOT provider reader at the doctor's own call site."""
    state = ActiveProviderState(
        "gemini" if status == "configured" else "", status,
        "/var/lib/jasper/voice_provider.env",
    )
    monkeypatch.setattr(
        units, "read_active_provider_state", lambda: state,
    )


@pytest.mark.parametrize(
    "profile, unit, marker, remote, status, reason",
    [
        # The gap: `inactive` is neither failed nor unstable, so
        # check_service_runtime_state sees nothing while no wake gets an
        # answer.
        (
            "full", {"active_state": "inactive", "sub_state": "dead"}, False,
            False, "fail", units.REASON_VOICE_UNIT_INACTIVE,
        ),
        # ConditionPathExists=!/var/lib/jasper/voice-input-absent parks the
        # unit on a box with neither a local nor an accessory mic: hardware,
        # not a fault.
        (
            "full", {"active_state": "inactive", "sub_state": "dead"}, True,
            False, "skipped", units.REASON_VOICE_UNIT_PARKED_NO_INPUT,
        ),
        (
            "full", {"active_state": "active", "sub_state": "running"}, False,
            False, "ok", "",
        ),
        # A streambox runs the assistant only while a mic-bearing remote is
        # paired (ADR-0217): with none paired, inactive is the correct state.
        (
            "streambox", {"active_state": "inactive", "sub_state": "dead"},
            False, False, "skipped",
            units.REASON_VOICE_UNIT_NOT_FULL_PROFILE,
        ),
        # With one paired, the remote's talk button gets no answer — a warn,
        # because the reconciler that owns the lifecycle may still be mid-pass.
        (
            "streambox", {"active_state": "inactive", "sub_state": "dead"},
            False, True, "warn",
            units.REASON_VOICE_UNIT_INACTIVE_PAIRED_REMOTE,
        ),
        (
            "streambox", {"active_state": "active", "sub_state": "running"},
            False, True, "ok", "",
        ),
        # A unit systemd cannot load is not an inactive one.
        (
            "full",
            {"active_state": "inactive", "load_state": "not-found"},
            False, False, "skipped", units.REASON_VOICE_UNIT_UNOBSERVED,
        ),
    ],
    ids=[
        "full-inactive", "parked-no-mic", "active", "streambox-no-remote",
        "streambox-remote-paired", "streambox-remote-answered", "not-found",
    ],
)
def test_check_voice_unit_running_verdicts(
    monkeypatch, tmp_path, profile, unit, marker, remote, status, reason,
):
    monkeypatch.setattr(_shared, "read_install_profile", lambda: profile)
    absent = tmp_path / "voice-input-absent"
    if marker:
        absent.write_text("")
    monkeypatch.setenv("JASPER_VOICE_INPUT_ABSENT_MARKER", str(absent))
    # The accessory owner's published file is the one "a mic-bearing remote is
    # paired" fact; write a real one so the real reader answers.
    mic_env = tmp_path / "accessory-mics.env"
    if remote:
        mic_env.write_text("JASPER_MANUAL_MIC_SOURCES=wiim_remote_2=hw:WiiM\n")
    monkeypatch.setenv("JASPER_ACCESSORY_MIC_ENV_FILE", str(mic_env))
    _stub_provider_state(monkeypatch, "configured")
    monkeypatch.setattr(
        _evidence, "read_unit_states",
        _make_unit_states_fake({"jasper-voice.service": unit}),
    )

    result = units.check_voice_unit_running()

    assert (result.status, result.reason) == (status, reason)


def test_an_inactive_voice_unit_does_not_claim_playback_silence(
    monkeypatch, tmp_path,
):
    """`speaker_silent` means the speaker emits NOTHING. Music keeps playing
    with the voice daemon down — what is silent is the assistant."""
    monkeypatch.setattr(_shared, "read_install_profile", lambda: "full")
    monkeypatch.setenv(
        "JASPER_VOICE_INPUT_ABSENT_MARKER", str(tmp_path / "absent"),
    )
    _stub_provider_state(monkeypatch, "configured")
    monkeypatch.setattr(
        _evidence, "read_unit_states",
        _make_unit_states_fake(
            {"jasper-voice.service": {"active_state": "inactive"}},
        ),
    )

    result = units.check_voice_unit_running()

    assert result.status == "fail"
    assert result.speaker_silent is False


@pytest.mark.parametrize(
    "profile, provider_status, status, reason",
    [
        ("full", "unset", "skipped", units.REASON_VOICE_UNIT_NO_PROVIDER),
        # The same box on the other tier: nothing about an unchosen provider
        # is the accessory reconciler's fault, so the paired-remote warn —
        # which points the operator at that reconciler — must not win here.
        (
            "streambox", "missing", "skipped",
            units.REASON_VOICE_UNIT_NO_PROVIDER,
        ),
        ("full", "configured", "fail", units.REASON_VOICE_UNIT_INACTIVE),
        # A bad READ is not a box that has yet to choose: demoting it would
        # hide a real 66-park behind an unprivileged doctor run.
        ("full", "unreadable", "fail", units.REASON_VOICE_UNIT_INACTIVE),
    ],
    ids=["full-unset", "streambox-missing", "configured", "unreadable"],
)
def test_voice_unit_parked_for_want_of_a_provider_is_not_a_failure(
    monkeypatch, tmp_path, profile, provider_status, status, reason,
):
    """A box with a mic and no provider parks jasper-voice on EX_CONFIG by
    design (RestartPreventExitStatus), so the state is configuration, not
    breakage — the last row ADR-0173's removal condition named for --core."""
    monkeypatch.setattr(_shared, "read_install_profile", lambda: profile)
    monkeypatch.setenv(
        "JASPER_VOICE_INPUT_ABSENT_MARKER", str(tmp_path / "absent"),
    )
    mic_env = tmp_path / "accessory-mics.env"
    mic_env.write_text("JASPER_MANUAL_MIC_SOURCES=wiim_remote_2=hw:WiiM\n")
    monkeypatch.setenv("JASPER_ACCESSORY_MIC_ENV_FILE", str(mic_env))
    _stub_provider_state(monkeypatch, provider_status)
    monkeypatch.setattr(
        _evidence, "read_unit_states",
        _make_unit_states_fake(
            {"jasper-voice.service": {"active_state": "inactive"}},
        ),
    )

    result = units.check_voice_unit_running()

    assert (result.status, result.reason) == (status, reason)


def test_check_voice_unit_running_skips_without_systemctl(monkeypatch, tmp_path):
    monkeypatch.setattr(_shared, "read_install_profile", lambda: "full")
    monkeypatch.setenv(
        "JASPER_VOICE_INPUT_ABSENT_MARKER", str(tmp_path / "absent"),
    )
    monkeypatch.setattr(
        _evidence, "read_unit_states", _make_unit_states_fake(unavailable=True),
    )

    result = units.check_voice_unit_running()

    assert result.status == "skipped"
    assert result.reason == units.REASON_VOICE_UNIT_UNOBSERVED


# ------------------------------------------------------------ speaker silence


@pytest.mark.parametrize(
    "code, warmup, status, reason, silent",
    [
        ("camilla_stopped", False, "warn", "camilla_stopped", True),
        ("clean", False, "ok", "clean", False),
        (
            "path_unreported", False, "skipped",
            units.REASON_SIGNAL_PATH_UNOBSERVED, False,
        ),
        (None, False, "skipped", units.REASON_SIGNAL_PATH_UNOBSERVED, False),
        (
            "a_code_from_a_newer_control", False, "skipped",
            units.REASON_SIGNAL_PATH_UNOBSERVED, False,
        ),
        ("clean", True, "skipped", units.REASON_SIGNAL_PATH_UNOBSERVED, False),
    ],
    ids=["silent", "playing", "cannot-tell", "unreachable", "off-vocabulary", "warming"],
)
def test_speaker_silence_projects_the_control_signal_path(
    code, warmup, status, reason, silent,
):
    """The doctor's silence lead IS jasper-control's signal-path verdict, so
    the /system dashboard headline and the doctor cannot disagree."""
    _seed_signal_path(code, warmup=warmup)

    result = units.check_speaker_silence()

    assert (result.status, result.reason, result.speaker_silent) == (
        status, reason, silent,
    )


@pytest.mark.parametrize(
    "code, warmup, silent",
    [
        (None, False, True),
        ("path_unreported", False, True),
        ("clean", True, True),
        ("clean", False, False),
        ("output_deaf", False, False),
    ],
    ids=["unreachable", "cannot-tell", "warming", "playing", "already-led"],
)
def test_a_down_audio_unit_leads_with_silence_only_without_a_control_verdict(
    monkeypatch, code, warmup, silent,
):
    """The fallback: with no usable verdict from jasper-control — including its
    warmup window, where it reports `clean` for a dead CamillaDSP — the
    doctor's own unit-state rows are the only evidence of silence there is."""
    _seed_signal_path(code, warmup=warmup)
    monkeypatch.setattr(
        _evidence, "read_unit_states",
        _make_unit_states_fake({"jasper-outputd.service": {
            "active_state": "inactive", "result": "success",
        }}),
    )

    result = _shared.service_state_failure(
        "jasper-outputd", "jasper-outputd.service",
        missing="m", not_enabled="n", inactive="i",
    )

    assert result is not None
    assert (result.reason, result.speaker_silent) == ("i", silent)
