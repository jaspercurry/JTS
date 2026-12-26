from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.accessories import reconcile
from jasper.accessories import status as accessory_status
from jasper.accessories.constants import WIIM_REMOTE_2_MIC_DEVICE
from jasper.accessories.mic_env import ADAPTER_PLAN_HEADER, adapter_plan_path
from jasper.bluetooth import accessory_request
from jasper.local_sources.music_sources import Source
from tests._log_events import event_field_maps, event_fields
from tests.systemd_unit_helpers import value_for as _value_for

UNITS = Path(__file__).resolve().parents[1] / "deploy/systemd"
HOST = "jasper-input.service"
VOICE, GATE = reconcile.VOICE_UNIT, reconcile.VOICE_INPUT_GATE_UNIT

# The adapters live inside the always-on HID bridge, which carries volume and
# push-to-talk: a pass may refresh that unit, never enable, disable or stop it.
REFRESH, PROBE = ("try-restart", HOST), ("is-active", HOST)
ASK_GATE = ("show", GATE, "--property=LoadState", "--property=UnitFileState")
START_GATE = ("--no-block", "start", GATE)
VOICE_IF_RUNNING, VOICE_PROBE = ("--no-block", "try-restart", VOICE), ("is-active", VOICE)
VOICE_START, VOICE_RESTART, VOICE_STOP = (
    ("--no-block", "start", VOICE), ("--no-block", "restart", VOICE), ("stop", VOICE))

ARMED = f"JASPER_MANUAL_MIC_SOURCES=wiim_remote_2={WIIM_REMOTE_2_MIC_DEVICE}\n"
STALE = "JASPER_MANUAL_MIC_SOURCES=wiim_remote_2=hw:Stale\n"
_ASLEEP = {"connected": False, "subscribed": False}
RECONCILED, HOST_FAILED, INTENT_INVALID = "reconciled", "host_refresh_failed", "intent_invalid"


def _bluez_device(name: str = "WiiM Remote 2", *, paired: bool = True) -> dict:
    values = {"Alias": name, "Name": name, "Paired": paired}
    return {"/org/bluez/hci0/dev_CA_AC_04_04_09_D7": {
        "org.bluez.Device1": {key: SimpleNamespace(value=value) for key, value in values.items()}}}


def _malformed(_source):
    raise RuntimeError("invalid intent value for bluetooth: maybe")


def _run_pass(monkeypatch, tmp_path, *flags, armed=None, planned=None, profile="full", intent=lambda _source: True,
              verdict=(True, None), devices=None, link=_ASLEEP, host_active=True, voice_active=False,
              gate="LoadState=not-found\n", refused=()) -> SimpleNamespace:
    """``main`` over one box: the two files an earlier pass left, the install
    profile, the intent and role verdicts, BlueZ, jasper-input's status (a
    ``link`` of None is no adapter) and systemd."""
    env_file = tmp_path / "accessory-mics.env"
    plan_file = Path(adapter_plan_path(str(env_file)))
    for path, text in ((env_file, armed), (plan_file, planned)):
        if text is not None:
            path.write_text(text, encoding="utf-8")
    calls, armed_early, asked_bluez = [], [], []

    def run(args, **_kwargs):
        command = tuple(args[1:])
        calls.append(command)
        if command == REFRESH:
            armed_early.append(env_file.exists())
        if command[0] == "is-active":
            up = voice_active if command[1] == VOICE else host_active
            return SimpleNamespace(returncode=0, stdout="active\n" if up else "inactive\n", stderr="")
        if command in refused:
            return SimpleNamespace(returncode=1, stdout="", stderr="Access denied")
        return SimpleNamespace(returncode=0, stdout=gate if command[0] == "show" else "", stderr="")

    def adapter_status(*_args):
        armed_early.append(env_file.exists() and armed_early != [])
        bridges = {} if link is None else {"wiim_remote_2": {"restarts": 0, "last_error": None, "link": link}}
        return {"published": True, "bridges": bridges}

    async def bluez():
        asked_bluez.append(True)
        return _bluez_device() if devices is None else devices

    monkeypatch.setattr("jasper.platform.systemd_probe.subprocess.run", run)
    monkeypatch.setattr(accessory_status, "snapshot", adapter_status)
    monkeypatch.setattr(reconcile, "read_install_profile", lambda: profile)
    monkeypatch.setattr(reconcile, "bluez_managed_objects", bluez)
    monkeypatch.setattr(reconcile, "source_intent_enabled", intent)
    monkeypatch.setattr(reconcile, "local_sources_allowed", lambda: verdict)
    monkeypatch.setattr(reconcile, "_ADAPTER_VERIFY_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(reconcile, "_ADAPTER_VERIFY_POLL_SEC", 0.01)
    rc = reconcile.main(["--env-file", str(env_file), "--reason", "test",
                         "--reason-file", str(tmp_path / "no-request"), *flags])
    return SimpleNamespace(
        rc=rc, calls=calls, armed_early=armed_early, asked_bluez=bool(asked_bluez),
        armed=env_file.read_text(encoding="utf-8") if env_file.exists() else None,
        planned=plan_file.read_text(encoding="utf-8") if plan_file.exists() else None)


STEADY = {"armed": ARMED, "planned": ADAPTER_PLAN_HEADER + ARMED}
# An older release left the armed file alone.
UPGRADE = {"armed": ARMED}
OFF = {"intent": lambda _source: False}
FOLLOWER = {"verdict": (False, "bonded_follower")}
BOX = {"profile": "streambox"}


@pytest.mark.parametrize(("box", "calls", "armed", "event", "voice"), [
    # An unchanged plan applies nothing, but it still looks at the host: a
    # bridge that died after the last change stays dead and unreported else.
    pytest.param(STEADY, [PROBE], True, RECONCILED, "none", id="steady"),
    pytest.param({**STEADY, "host_active": False}, [PROBE], True, HOST_FAILED, "none", id="steady-dead-host"),
    pytest.param({**STEADY, "flags": ["--restart-hosts"]}, [REFRESH, PROBE], True, RECONCILED, "none", id="install"),
    pytest.param(UPGRADE, [REFRESH, PROBE], True, RECONCILED, "none", id="upgrade"),
    pytest.param({}, [REFRESH, PROBE, ASK_GATE, VOICE_IF_RUNNING], True, RECONCILED, "voice_try_restart", id="pair"),
    pytest.param({"refused": (REFRESH,)}, [REFRESH], False, HOST_FAILED, "none", id="pair-refresh-refused"),
    # try-restart succeeds against a stopped unit: on its own it would report
    # a microphone that never streams.
    pytest.param({"host_active": False}, [REFRESH, PROBE], False, HOST_FAILED, "none", id="pair-dead-host"),
    pytest.param({"link": {"connected": None, "subscribed": False}}, [REFRESH, PROBE], False, HOST_FAILED, "none",
                 id="pair-no-bluez-answer"),
    pytest.param({**STEADY, "devices": {}}, [REFRESH, ASK_GATE, VOICE_IF_RUNNING], False, RECONCILED,
                 "voice_try_restart", id="forget"),
    # Off and a role that parks win over a paired record. With no source there
    # is no producer to miss, so a stopped bridge stays quiet.
    pytest.param({**STEADY, **OFF, "host_active": False}, [REFRESH, ASK_GATE, VOICE_IF_RUNNING], False, RECONCILED,
                 "voice_try_restart", id="bluetooth-off"),
    pytest.param({**STEADY, **FOLLOWER}, [REFRESH, ASK_GATE, VOICE_IF_RUNNING], False, RECONCILED,
                 "voice_try_restart", id="follower"),
    pytest.param({**STEADY, **OFF, "refused": (REFRESH,)}, [REFRESH, ASK_GATE, VOICE_IF_RUNNING], False, HOST_FAILED,
                 "voice_try_restart", id="bluetooth-off-refresh-refused"),
    pytest.param({**STEADY, "intent": _malformed}, [REFRESH, ASK_GATE, VOICE_IF_RUNNING], False, INTENT_INVALID,
                 "voice_try_restart", id="intent-malformed"),
    pytest.param({**STEADY, "intent": _malformed, "refused": (REFRESH,)}, [REFRESH, ASK_GATE, VOICE_IF_RUNNING],
                 False, INTENT_INVALID, "voice_try_restart", id="intent-malformed-refresh-refused"),

    # Without wake detection the remote is the only microphone, and voice runs
    # for as long as it is armed. See ADR-0217.
    pytest.param(BOX, [REFRESH, PROBE, VOICE_PROBE, VOICE_START], True, RECONCILED, "start", id="streambox-pair"),
    pytest.param({**BOX, **STEADY, "voice_active": True}, [PROBE, VOICE_START], True, RECONCILED, "start",
                 id="streambox-steady"),
    pytest.param({**BOX, "armed": STALE, "voice_active": True}, [REFRESH, PROBE, VOICE_PROBE, VOICE_RESTART], True,
                 RECONCILED, "restart", id="streambox-sources-moved"),
    pytest.param({**BOX, "refused": (VOICE_START,)}, [REFRESH, PROBE, VOICE_PROBE, VOICE_START], True, HOST_FAILED,
                 "none", id="streambox-start-refused"),
    pytest.param({**BOX, "link": None}, [REFRESH, PROBE, VOICE_STOP], False, HOST_FAILED, "stop",
                 id="streambox-no-adapter"),
    pytest.param({**BOX, **UPGRADE, "link": None}, [REFRESH, PROBE, VOICE_STOP], False, HOST_FAILED, "stop",
                 id="streambox-upgrade-no-adapter"),
    pytest.param({**BOX, "devices": {}}, [VOICE_STOP], False, RECONCILED, "stop", id="streambox-no-remote"),
    pytest.param({**BOX, "devices": _bluez_device("Anticater VK-01")}, [VOICE_STOP], False, RECONCILED, "stop",
                 id="streambox-other-remote"),
    pytest.param({**BOX, "devices": _bluez_device("Desk Keyboard")}, [VOICE_STOP], False, RECONCILED, "stop",
                 id="streambox-unknown-device"),
    pytest.param({**BOX, "devices": _bluez_device(paired=False)}, [VOICE_STOP], False, RECONCILED, "stop",
                 id="streambox-scan-result"),
])
def test_one_pass_arms_a_source_only_while_its_adapter_runs(
        monkeypatch, tmp_path, caplog, box, calls, armed, event, voice):
    """Withdraw, instruct the host, then arm. See ADR-0372."""
    box = dict(box)
    flags, before = box.pop("flags", []), box.get("armed")
    with caplog.at_level(logging.INFO):
        done = _run_pass(monkeypatch, tmp_path, *flags, **box)

    assert done.calls == calls
    assert not any(done.armed_early)
    assert done.armed == (ARMED if armed else None)
    wanted = not {"intent", "verdict", "devices"} & set(box)
    assert done.planned == (ADAPTER_PLAN_HEADER + ARMED if wanted else None)
    assert done.asked_bluez is not bool({"intent", "verdict"} & set(box))
    for unit_calls, budget in ((sum(HOST in call for call in calls), reconcile._ADAPTER_SYSTEMCTL_CALLS),
                               (sum(bool({VOICE, GATE} & set(call)) for call in calls),
                                reconcile._VOICE_REFRESH_SYSTEMCTL_CALLS)):
        assert unit_calls <= budget

    assert done.rc == (0 if event == RECONCILED else 1)
    fields = event_fields(caplog, f"accessory_mic.{event}")
    moved = str(int(done.armed != before))
    assert (fields["reason"], fields["voice"], fields["env_changed"]) == ("test", voice, moved)
    assert len(event_field_maps(caplog, "accessory_mic.reconcile_failed")) == done.rc
    refused = [" ".join(("systemctl", *call)) for call in box.get("refused", ())]
    assert [(row["command"], row["returncode"]) for row in event_field_maps(
        caplog, "accessory_mic.systemctl_failed")] == [(command, "1") for command in refused]
    if event == RECONCILED:
        named = "wiim_remote_2" if armed else "(none)"
        assert (fields["profiles"], fields["sources"], fields["armed"]) == (named, named, named)
        assert fields["host_restarted"] == str(int(REFRESH in calls))
        assert fields["bluetooth_intent"] == ("disabled" if "intent" in box else "enabled")
    assert len(event_field_maps(caplog, "accessory_mic.intent_invalid")) == int(event == INTENT_INVALID)
    if event == INTENT_INVALID:
        assert fields["action"] == "parked"
        assert fields["err"].endswith("invalid intent value for bluetooth: maybe")
    if refused:
        (failed,) = event_field_maps(caplog, "accessory_mic.host_refresh_failed")
        assert failed["failures"].endswith("Access denied")


def test_a_direct_pass_answers_its_plan_and_restarts_no_host(monkeypatch, tmp_path):
    asked = []
    done = _run_pass(monkeypatch, tmp_path, intent=lambda source: asked.append(source) or True)
    assert asked == [Source.BLUETOOTH]

    done.calls.clear()
    plan = asyncio.run(reconcile.reconcile_once(env_file=str(tmp_path / "accessory-mics.env")))
    assert plan.sources == {"wiim_remote_2": WIIM_REMOTE_2_MIC_DEVICE}
    assert done.calls == [PROBE]


@pytest.mark.parametrize(("load_state", "unit_file_state", "answer", "state"), [
    # A stopped jasper-voice may be GATED off, and only the marker's single
    # writer can open that gate: start it (#2205).
    ("loaded", "enabled", "gate_reconcile", None),
    # Starting a parked owner would un-park voice.
    ("loaded", "disabled", "voice_try_restart", "parked"),
    # Masked is an operator's act: the remedy is `unmask`, not the installer.
    ("masked", "masked", "voice_try_restart", "masked"),
    ("not-found", "", "voice_try_restart", "absent"),
])
def test_refresh_voice_input_starts_only_an_enabled_gate_owner(
        monkeypatch, tmp_path, caplog, load_state, unit_file_state, answer, state):
    """``try-restart`` for every other box: it never STARTS a stopped voice daemon."""
    with caplog.at_level(logging.INFO):
        done = _run_pass(monkeypatch, tmp_path,
                         gate=f"LoadState={load_state}\nUnitFileState={unit_file_state}\n")

    assert done.calls[2:] == [ASK_GATE, START_GATE if state is None else VOICE_IF_RUNNING]
    assert event_fields(caplog, "accessory_mic.reconciled")["voice"] == answer
    assert event_field_maps(caplog, "accessory_mic.gate_owner_unavailable") == (
        [] if state is None else [{"unit": GATE, "state": state}])


def test_bluez_discovery_timeout_is_bounded_and_observable(monkeypatch, tmp_path, caplog):
    cancelled = []

    async def hanging_bluez():
        try:
            await asyncio.Future()
        finally:
            cancelled.append(True)

    monkeypatch.setattr(reconcile, "bluez_managed_objects", hanging_bluez)
    monkeypatch.setattr(reconcile, "source_intent_enabled", lambda _source: True)
    monkeypatch.setattr(reconcile, "local_sources_allowed", lambda: (True, None))
    monkeypatch.setattr(reconcile, "BLUEZ_DISCOVERY_TIMEOUT_SEC", 0.01)

    with pytest.raises(reconcile.AccessoryReconcileError):
        asyncio.run(reconcile.reconcile_once(
            env_file=str(tmp_path / "accessory-mics.env"), reason="test",
            systemctl=lambda _args: pytest.fail("timed-out discovery must not mutate adapter units")))

    assert cancelled == [True]
    assert event_fields(caplog, "accessory_mic.bluez_discovery_failed") == {
        "reason": "test", "error": "timeout", "timeout_sec": "0.01"}


def test_write_manual_mic_env_publishes_and_removes_file(tmp_path):
    path = tmp_path / "accessory-mics.env"
    sources = {"wiim_remote_2": WIIM_REMOTE_2_MIC_DEVICE}

    assert [reconcile.write_manual_mic_env(sources, path=str(path)) for _ in range(2)] == [True, False]
    assert path.read_text() == ARMED
    assert path.stat().st_mode & 0o777 == 0o644

    assert [reconcile.write_manual_mic_env({}, path=str(path)) for _ in range(2)] == [True, False]
    assert not path.exists()


def test_a_failed_publish_is_authoritative_not_fail_soft(monkeypatch):
    """An unwritable env file leaves the previous plan running: under Bluetooth
    Off that is an adapter that still streams."""
    def unwritable(*_args, **_kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(reconcile, "write_manual_mic_env", unwritable)
    monkeypatch.setattr(reconcile, "source_intent_enabled", lambda _source: False)
    assert reconcile.main(["--reason", "test", "--reason-file", "/nonexistent"]) == 1


@pytest.mark.parametrize(("failure", "code"), [
    (reconcile.AccessoryReconcileError("stop here"), 1),
    (reconcile.AdapterHostRefreshError("stop here"), 1),
    (reconcile.BluetoothSourceIntentError("stop here"), 1),
    (RuntimeError("transient"), 0),
], ids=lambda value: type(value).__name__ if isinstance(value, Exception) else None)
@pytest.mark.parametrize("requested", ["bluetooth-forget", None])
def test_main_names_the_requester_and_fails_only_on_an_authoritative_error(
        monkeypatch, caplog, tmp_path, failure, code, requested):
    """ExecStart carries ``--reason boot`` for the direct start; a waiting
    request names its own requester and wins."""
    request = tmp_path / "accessory-reconcile.request"
    if requested:
        accessory_request.request_reconcile(requested, path=str(request))

    def fail_run(awaitable):
        awaitable.close()
        raise failure

    monkeypatch.setattr(reconcile.asyncio, "run", fail_run)

    assert reconcile.main(["--reason", "boot", "--reason-file", str(request)]) == code

    assert event_fields(caplog, "accessory_mic.reconcile_failed") == {
        "reason": requested or "boot", "err": str(failure)}
    # PathExists is level-triggered: a request left on disk re-starts the
    # oneshot forever.
    assert not request.exists()


def test_a_request_is_published_readably_and_claimed_exactly_once(tmp_path):
    """0664 because the reconciler runs as root with an empty
    CapabilityBoundingSet: no DAC override, so it reads this file on the
    ordinary group/other bits like anyone else."""
    request = tmp_path / "accessory-reconcile.request"
    accessory_request.request_reconcile("bluetooth-pair", path=str(request))

    assert request.read_text(encoding="utf-8") == "bluetooth-pair"
    assert request.stat().st_mode & 0o777 == 0o664
    assert [accessory_request.claim_reconcile_request(str(request)) for _ in range(2)] == ["bluetooth-pair", None]
    assert list(tmp_path.iterdir()) == []


def test_a_request_written_during_a_pass_survives_its_claim(tmp_path, monkeypatch):
    """The whole point of claiming by rename. A requester whose change landed
    after the pass read BlueZ must get its own pass, not this one's verdict."""
    request = tmp_path / "accessory-reconcile.request"
    accessory_request.request_reconcile("source-intent", path=str(request))
    real_replace = accessory_request.os.replace

    def replace_then_race(src, dst):
        real_replace(src, dst)
        # Keyed on the claim's own source: os.replace is global here, and
        # request_reconcile publishes through it too (tmp -> request).
        if str(src) == str(request):
            accessory_request.request_reconcile("bluetooth-forget", path=str(request))

    with monkeypatch.context() as patch:
        patch.setattr(accessory_request.os, "replace", replace_then_race)
        assert accessory_request.claim_reconcile_request(str(request)) == "source-intent"

    assert accessory_request.claim_reconcile_request(str(request)) == "bluetooth-forget"


def test_every_systemctl_call_is_synchronous_and_bounded(monkeypatch):
    seen = []
    monkeypatch.setattr(reconcile.subprocess, "run", lambda args, **kwargs: seen.append(
        (args, kwargs["timeout"], kwargs["check"])) or SimpleNamespace(returncode=0, stdout="", stderr=""))

    reconcile._systemctl(VOICE_IF_RUNNING)

    assert seen == [(["systemctl", *VOICE_IF_RUNNING], reconcile.SYSTEMCTL_TIMEOUT_SEC, False)]


@pytest.mark.parametrize(
    ("state", "returncode", "expected"),
    [("active", 0, True), ("active", 1, False), ("reloading", 0, False),
     ("activating", 3, False), ("deactivating", 3, False), ("inactive", 3, False)],
)
def test_active_probe_preserves_strict_readiness(monkeypatch, state, returncode, expected):
    def run(args, **kwargs):
        assert args == ["systemctl", "is-active", HOST]
        assert kwargs["timeout"] == reconcile.SYSTEMCTL_TIMEOUT_SEC
        return SimpleNamespace(returncode=returncode, stdout=state, stderr="")

    monkeypatch.setattr("jasper.platform.systemd_probe.subprocess.run", run)
    assert reconcile._unit_active(HOST) is expected


def test_the_path_unit_watches_the_request_file_this_module_publishes():
    """A drift here drops every request silently, with the reconciler still
    reporting healthy."""
    body = (UNITS / "jasper-accessory-reconcile.path").read_text(encoding="utf-8")
    assert [_value_for(body, key) for key in ("PathExists", "Unit", "WantedBy")] == [
        accessory_request.DEFAULT_RECONCILE_REQUEST_FILE, "jasper-accessory-reconcile.service", "multi-user.target"]


def test_accessory_units_order_themselves_without_pulling_bluetooth_up():
    for name in ("jasper-accessory-reconcile.service", HOST):
        lines = (UNITS / name).read_text(encoding="utf-8").splitlines()
        assert not any("bluetooth.service" in line for line in lines if line.startswith(("Wants=", "Requires=")))
        assert any("bluetooth.service" in line for line in lines if line.startswith("After="))
        if name != HOST:
            # A blocking restart of a unit it orders before would deadlock.
            before = next(line for line in lines if line.startswith("Before="))
            assert VOICE in before and HOST not in before
