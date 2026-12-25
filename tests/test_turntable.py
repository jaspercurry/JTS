# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Hardware-free coverage for the USB-turntable adapter."""

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "jasper" / "turntable"
SCRIPT = PACKAGE / "jts_turntable.py"
VENDOR = PACKAGE / "vendor"


def load_script():
    spec = importlib.util.spec_from_file_location("jts_turntable_adapter", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def turntable(tmp_path, monkeypatch):
    module = load_script()
    monkeypatch.setattr(module, "PORT_LOCK_PATH", tmp_path / "turntable.lock")
    monkeypatch.setattr(module, "PORT_LOCK_FALLBACK_PATH", tmp_path / "fallback.lock")
    return module


def test_help_lists_internal_hotplug_stop_without_argparse_placeholder(turntable):
    help_text = turntable.build_parser().format_help()

    assert "hotplug-stop" in help_text
    assert argparse.SUPPRESS not in help_text


def test_json_flag_is_accepted_before_or_after_the_subcommand(turntable):
    """``--json`` after the subcommand used to be an argparse "unrecognized
    arguments" error, easy to misread as a tool fault mid-incident."""
    parser = turntable.build_parser()

    assert parser.parse_args(["--json", "left", "5"]).json is True
    assert parser.parse_args(["left", "5", "--json"]).json is True
    assert parser.parse_args(["left", "5"]).json is False


class FakeProtocolError(Exception):
    """Stand-in for the vendored ``usb_turntable.ProtocolError``."""


def command_result(stdout: str, *, returncode: int = 0, stderr: str = ""):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def record_and_queue(controller, name, *outcomes):
    """A fake method that records ``(name, *args)`` in ``controller.calls``
    and returns or raises ``outcomes`` in call order."""

    remaining = list(outcomes)

    def _next(*args, **_kwargs):
        controller.calls.append((name, *args))
        if not remaining:
            raise AssertionError("queued fake invoked more times than expected")
        outcome = remaining.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return _next


def healthy_power(*args, **kwargs):
    return command_result("throttled=0x0\n")


class FakeController:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.probe_result = SimpleNamespace(connected=True, firmware="1.2.3")
        self.operation_result = SimpleNamespace(acknowledged=True, completed=True)
        self.offset_result = SimpleNamespace(
            acknowledged=True, degrees=Decimal("0.0"), frames=("OA=0.0\N{DEGREE SIGN}",)
        )
        self.close_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close_calls += 1

    def probe(self):
        self.calls.append(("probe",))
        return self.probe_result

    def turn_relative(self, direction: str, degrees: float):
        self.calls.append(("turn_relative", direction, degrees))
        return self.operation_result

    def set_zero(self):
        self.calls.append(("set_zero",))
        return self.operation_result

    def offset_angle(self):
        self.calls.append(("offset_angle",))
        return self.offset_result

    def return_to_zero(self):
        self.calls.append(("return_to_zero",))
        return self.operation_result

    def stop(self):
        self.calls.append(("stop",))
        return self.operation_result


class FakeControllerFactory:
    """Stand-in for ``TurntableApi.controller``."""

    def __init__(
        self, controller: "FakeController | list[FakeController | BaseException]"
    ) -> None:
        self._controllers = (
            controller if isinstance(controller, list) else [controller]
        )
        self.instance = self._controllers[0]
        self.open_calls: list[dict[str, object]] = []

    def open(self, **kwargs):
        self.open_calls.append(kwargs)
        index = min(len(self.open_calls) - 1, len(self._controllers) - 1)
        item = self._controllers[index]
        if isinstance(item, BaseException):
            raise item
        return item


def fake_api(turntable, *, devices=None):
    controller = FakeController()
    factory = FakeControllerFactory(controller)
    api = turntable.TurntableApi(
        discover_devices=lambda: list(devices or []),
        controller=factory,
        protocol_error=FakeProtocolError,
    )
    return api, factory, controller


def parse_output(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def parse_json_lines(capsys) -> list[dict]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


@pytest.mark.parametrize("metadata", [None, "", "{", "null"])
def test_a_second_invocation_fails_fast_while_the_first_holds_the_port(
    turntable, monkeypatch, tmp_path, capsys, metadata
) -> None:
    lock_path = tmp_path / "turntable.lock"
    lock_path.write_text("stale" * 100)
    api, factory, controller = fake_api(turntable)
    holder = {"pid": os.getpid(), "argv": [sys.argv[0], "--json", "stop"]}
    second_result = []

    def nested_stop():
        controller.calls.append(("stop",))
        assert json.loads(lock_path.read_text()) == holder
        if metadata is not None:
            lock_path.write_text(metadata)
        second_result.append(turntable.main(["--json", "offset"], api=api))
        return controller.operation_result

    controller.stop = nested_stop
    assert turntable.main(["--json", "stop"], api=api) == 0
    assert second_result == [1]
    busy = next(row for row in parse_json_lines(capsys) if row.get("code") == "port_busy")
    assert busy["ok"] is False
    assert busy["lock_path"] == str(lock_path)
    assert busy["holder"] == (holder if metadata is None else "unknown")
    assert factory.open_calls == [{"port": None}]


def test_fallback_lock_path_is_visible_in_json(turntable, monkeypatch, tmp_path, capsys):
    fallback = tmp_path / "fallback.lock"
    monkeypatch.setattr(turntable, "PORT_LOCK_PATH", tmp_path / "missing" / "lock")
    api, _factory, _controller = fake_api(turntable)

    assert turntable.main(["--json", "stop"], api=api) == 0
    assert parse_output(capsys)["lock_path"] == str(fallback)


def test_vendored_snapshot_provenance_is_current() -> None:
    manifest = json.loads((VENDOR / "UPSTREAM.json").read_text())
    assert manifest == {
        "repository": "https://github.com/jaspercurry/USB-Turntable",
        "commit": "1fc3bd72094f7ed919e8d95a000bb7c7eefd9a8e",
        "version": "0.1.0",
        "aggregate_sha256": (
            "800a4af7103ecf43707e23c9f69d07e32b068bd7973b2420f80a86522c37eb35"
        ),
        "license": "Apache-2.0",
    }

    sources = sorted((VENDOR / "usb_turntable").glob("*.py"))
    assert len(sources) == 9
    digest_lines = [
        f"{hashlib.sha256(source.read_bytes()).hexdigest()}  "
        f"usb_turntable/{source.name}\n"
        for source in sources
    ]
    assert hashlib.sha256("".join(digest_lines).encode("ascii")).hexdigest() == (
        manifest["aggregate_sha256"]
    )
    assert all((VENDOR / name).is_file() for name in ("LICENSE", "NOTICE.md"))


@pytest.mark.parametrize(
    ("raw", "safe", "current", "history"),
    [
        ("0x0", True, (), ()),
        ("0x50005", False, ("under_voltage", "throttled"), ("under_voltage", "throttled")),
        ("0x50000", True, (), ("under_voltage", "throttled")),
    ],
)
def test_power_preflight_decodes_current_and_historical_flags(
    turntable,
    raw: str,
    safe: bool,
    current: tuple[str, ...],
    history: tuple[str, ...],
) -> None:
    status = turntable.read_power_status(
        lambda *args, **kwargs: command_result(f"throttled={raw}\n")
    )

    assert status.available is True
    assert status.safe_for_motion is safe
    assert status.current_flags == current
    assert status.history_flags == history


def test_power_preflight_call_is_bounded(turntable) -> None:
    calls = []

    def record_call(*args, **kwargs):
        calls.append((args, kwargs))
        return command_result("throttled=0x0\n")

    assert turntable.read_power_status(record_call).safe_for_motion is True
    assert calls == [
        (
            (["vcgencmd", "get_throttled"],),
            {"capture_output": True, "text": True, "timeout": 2.0},
        )
    ]


@pytest.mark.parametrize(
    "run_command",
    [
        lambda *args, **kwargs: command_result("garbage\n"),
        lambda *args, **kwargs: command_result("", returncode=1),
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(["vcgencmd", "get_throttled"], 2.0)
        ),
    ],
)
def test_power_preflight_fails_closed_when_unknown(turntable, run_command) -> None:
    status = turntable.read_power_status(run_command)

    assert status.available is False
    assert status.safe_for_motion is False


@pytest.mark.parametrize("devices, expected_exit", [([], 1), ([{"path": "/dev/ttyUSB0"}], 0)])
def test_detect_returns_structured_discovery(
    turntable,
    capsys,
    devices,
    expected_exit: int,
) -> None:
    api, factory, _controller = fake_api(turntable, devices=devices)

    assert turntable.main(["--json", "detect"], api=api) == expected_exit
    assert parse_output(capsys) == {"devices": devices, "ok": bool(devices)}
    assert factory.open_calls == []


def test_probe_uses_optional_port_without_power_preflight(turntable, capsys) -> None:
    api, factory, controller = fake_api(turntable)

    def unexpected_power_probe(*args, **kwargs):
        raise AssertionError("probe must not run the power preflight")

    assert turntable.main(
        ["--json", "--port", "/dev/serial/by-id/example", "probe"],
        api=api,
        run_command=unexpected_power_probe,
    ) == 0
    assert parse_output(capsys)["result"]["firmware"] == "1.2.3"
    assert factory.open_calls == [{"port": "/dev/serial/by-id/example"}]
    assert controller.calls == [("probe",)]


@pytest.mark.parametrize(("command", "direction"), [("left", "cw"), ("right", "ccw")])
def test_vendor_labels_map_to_upstream_directions(
    turntable,
    capsys,
    command: str,
    direction: str,
) -> None:
    api, _factory, controller = fake_api(turntable)

    assert turntable.main(
        ["--json", command, "12.5"], api=api, run_command=healthy_power
    ) == 0
    assert parse_output(capsys)["power"]["motion_allowed"] is True
    assert ("turn_relative", direction, 12.5) in controller.calls


@pytest.mark.parametrize(
    ("target", "expected_move"),
    [
        ("-45", ("turn_relative", "cw", 45.0)),
        ("-10", ("turn_relative", "cw", 10.0)),
        ("0", None),
        ("10", ("turn_relative", "ccw", 10.0)),
        ("45", ("turn_relative", "ccw", 45.0)),
    ],
)
def test_guarded_position_homes_then_moves_in_one_open(
    turntable,
    capsys,
    target: str,
    expected_move,
) -> None:
    api, factory, controller = fake_api(turntable)

    assert turntable.main(
        [
            "--json",
            "position",
            target,
            "--confirm-rig-clear",
            "--confirm-zero-valid",
        ],
        api=api,
        run_command=healthy_power,
    ) == 0

    output = parse_output(capsys)
    assert output["ok"] is True
    assert output["result"]["target_degrees"] == float(target)
    assert factory.open_calls == [{"port": None}]
    expected_calls = [("return_to_zero",)]
    if expected_move is not None:
        expected_calls.append(expected_move)
    assert controller.calls == expected_calls


@pytest.mark.parametrize(
    "argv",
    [
        ["position", "10"],
        ["position", "10", "--confirm-rig-clear"],
        ["position", "10", "--confirm-zero-valid"],
    ],
)
def test_guarded_position_requires_both_confirmations_before_open(
    turntable,
    capsys,
    argv,
) -> None:
    api, factory, _controller = fake_api(turntable)

    def unexpected_power_probe(*args, **kwargs):
        raise AssertionError("missing confirmations must fail before power preflight")

    assert turntable.main(
        ["--json", *argv], api=api, run_command=unexpected_power_probe
    ) == 1
    assert parse_output(capsys)["ok"] is False
    assert factory.open_calls == []


def test_guarded_position_requires_completed_home_before_relative_move(
    turntable,
    capsys,
) -> None:
    api, factory, controller = fake_api(turntable)
    controller.operation_result = SimpleNamespace(
        acknowledged=True,
        completed=False,
    )

    assert turntable.main(
        [
            "--json",
            "position",
            "20",
            "--confirm-rig-clear",
            "--confirm-zero-valid",
        ],
        api=api,
        run_command=healthy_power,
    ) == 1

    output = parse_output(capsys)
    assert output["ok"] is False
    assert "not attempted" in output["error"]
    assert factory.open_calls == [{"port": None}]
    assert controller.calls == [("return_to_zero",)]


def test_guarded_position_requires_completed_target_move(turntable, capsys) -> None:
    api, _factory, controller = fake_api(turntable)

    def incomplete_move(direction: str, degrees: float):
        controller.calls.append(("turn_relative", direction, degrees))
        return SimpleNamespace(acknowledged=True, completed=False)

    controller.turn_relative = incomplete_move

    assert turntable.main(
        [
            "--json",
            "position",
            "20",
            "--confirm-rig-clear",
            "--confirm-zero-valid",
        ],
        api=api,
        run_command=healthy_power,
    ) == 1
    assert parse_output(capsys)["ok"] is False
    assert controller.calls == [
        ("return_to_zero",),
        ("turn_relative", "ccw", 20.0),
    ]


def test_hotplug_stop_exits_after_first_completed_stop(turntable, capsys) -> None:
    api, factory, controller = fake_api(turntable)
    controller.probe_result.product = turntable.AUTOSTOP_PRODUCT

    def unexpected_sleep(_seconds: float) -> None:
        raise AssertionError("successful stop must not retry")

    assert turntable.main(
        [
            "--json",
            "--port",
            "/dev/ttyUSB7",
            "hotplug-stop",
        ],
        api=api,
        sleep=unexpected_sleep,
    ) == 0

    output = parse_output(capsys)
    assert output["event"] == "turntable_autostop.stopped"
    assert output["attempt"] == 1
    assert controller.calls == [("probe",), ("stop",)]
    assert factory.open_calls == [
        {
            "port": "/dev/ttyUSB7",
            "response_timeout": turntable.AUTOSTOP_IO_TIMEOUT,
            "startup_timeout": turntable.AUTOSTOP_IO_TIMEOUT,
        }
    ]


def test_hotplug_stop_retry_budget_is_bounded(turntable, capsys) -> None:
    api, factory, controller = fake_api(turntable)
    controller.probe_result.product = turntable.AUTOSTOP_PRODUCT
    controller.operation_result.completed = False
    sleeps = []

    assert turntable.main(
        ["--json", "--port", "/dev/ttyUSB0", "hotplug-stop"],
        api=api,
        sleep=sleeps.append,
    ) == 1

    output = parse_json_lines(capsys)
    assert [record["event"] for record in output] == [
        "turntable_autostop.retry"
    ] * (turntable.AUTOSTOP_ATTEMPTS - 1) + ["turntable_autostop.exhausted"]
    assert output[-1]["attempts"] == turntable.AUTOSTOP_ATTEMPTS
    assert sleeps == [turntable.AUTOSTOP_RETRY_SECONDS] * (turntable.AUTOSTOP_ATTEMPTS - 1)
    assert len(factory.open_calls) == turntable.AUTOSTOP_ATTEMPTS


def test_hotplug_stop_ignores_other_ch340_product(turntable, capsys) -> None:
    api, factory, controller = fake_api(turntable)
    controller.probe_result.product = "unrelated-device"
    sleeps = []

    assert turntable.main(
        ["--json", "--port", "/dev/ttyUSB2", "hotplug-stop"],
        api=api,
        sleep=sleeps.append,
    ) == 0

    assert parse_output(capsys)["event"] == "turntable_autostop.ignored"
    assert controller.calls == [("probe",)]
    assert len(factory.open_calls) == 1
    assert sleeps == []


def test_hotplug_stop_rejects_non_event_port_before_open(turntable, capsys) -> None:
    api, factory, _controller = fake_api(turntable)

    assert turntable.main(
        ["--json", "--port", "/dev/serial/by-id/not-the-event-tty", "hotplug-stop"],
        api=api,
    ) == 1

    assert parse_output(capsys)["event"] == "turntable_autostop.rejected"
    assert factory.open_calls == []


@pytest.mark.parametrize("command", ["left", "right", "home", "position"])
def test_motion_is_blocked_before_open_when_power_is_unsafe(
    turntable,
    capsys,
    command: str,
) -> None:
    api, factory, _controller = fake_api(turntable)
    argv = ["--json", command, *(["10"] if command != "home" else [])]
    if command == "position":
        argv.extend(["--confirm-rig-clear", "--confirm-zero-valid"])

    assert turntable.main(
        argv,
        api=api,
        run_command=lambda *args, **kwargs: command_result("throttled=0x1\n"),
    ) == 1
    assert parse_output(capsys)["power"]["motion_allowed"] is False
    assert factory.open_calls == []


def test_power_override_allows_motion_when_status_is_unknown(turntable, capsys) -> None:
    api, _factory, controller = fake_api(turntable)

    assert turntable.main(
        ["--json", "--allow-power-risk", "left", "10"],
        api=api,
        run_command=lambda *args, **kwargs: (_ for _ in ()).throw(FileNotFoundError()),
    ) == 0
    output = parse_output(capsys)
    assert output["power"]["status"]["available"] is False
    assert output["power"]["override"] is True
    assert ("turn_relative", "cw", 10.0) in controller.calls


@pytest.mark.parametrize(
    ("argv", "expected_call"),
    [
        (["set-zero", "--confirm-redefine-zero"], "set_zero"),
        (["stop"], "stop"),
    ],
)
def test_non_motion_commands_skip_power_preflight(
    turntable,
    capsys,
    argv: list[str],
    expected_call: str,
) -> None:
    api, _factory, controller = fake_api(turntable)

    def unexpected_power_probe(*args, **kwargs):
        raise AssertionError("non-motion command must not run power preflight")

    assert turntable.main(
        ["--json", *argv], api=api, run_command=unexpected_power_probe
    ) == 0
    parse_output(capsys)
    assert (expected_call,) in controller.calls


def test_set_zero_without_confirm_flag_is_rejected_before_open(
    turntable, capsys
) -> None:
    api, factory, _controller = fake_api(turntable)

    def unexpected_power_probe(*args, **kwargs):
        raise AssertionError("missing confirmation must fail before power preflight")

    with pytest.raises(SystemExit) as exc_info:
        turntable.main(
            ["--json", "set-zero"], api=api, run_command=unexpected_power_probe
        )
    assert exc_info.value.code == 2
    assert factory.open_calls == []
    # No parseable "soft failure" on stdout: an automated caller that only
    # checks stdout for {"ok": false} must not be able to mistake this
    # destructive-write refusal for an ordinary operational failure.
    assert capsys.readouterr().out == ""


def test_set_zero_direct_run_call_is_guarded_without_argparse(
    turntable, capsys
) -> None:
    """A bare ``run()`` call (bypassing argparse) is guarded too, not just the CLI."""
    api, factory, _controller = fake_api(turntable)
    namespace = argparse.Namespace(
        command="set-zero", json=True, port=None, allow_power_risk=False
    )

    with pytest.raises(SystemExit) as exc_info:
        turntable.run(namespace, api=api)
    assert exc_info.value.code == 2
    assert factory.open_calls == []
    assert capsys.readouterr().out == ""


def test_set_zero_with_confirm_flag_redefines_zero(turntable, capsys) -> None:
    api, factory, controller = fake_api(turntable)

    def unexpected_power_probe(*args, **kwargs):
        raise AssertionError("set-zero must not run the power preflight")

    assert turntable.main(
        ["--json", "set-zero", "--confirm-redefine-zero"],
        api=api,
        run_command=unexpected_power_probe,
    ) == 0
    assert parse_output(capsys)["ok"] is True
    assert factory.open_calls == [{"port": None}]
    assert controller.calls == [("set_zero",)]


def test_offset_reads_without_motion_or_power_preflight(turntable, capsys) -> None:
    api, factory, controller = fake_api(turntable)
    controller.offset_result = SimpleNamespace(
        acknowledged=True, degrees=Decimal("0.5"), frames=("OA=0.5\N{DEGREE SIGN}",)
    )

    def unexpected_power_probe(*args, **kwargs):
        raise AssertionError("offset must not run the power preflight")

    assert turntable.main(
        ["--json", "offset"], api=api, run_command=unexpected_power_probe
    ) == 0

    output = parse_output(capsys)
    assert output["ok"] is True
    assert output["result"]["offset_degrees"] == 0.5
    assert output["result"]["frames"] == ["OA=0.5\N{DEGREE SIGN}"]
    assert factory.open_calls == [{"port": None}]
    assert controller.calls == [("offset_angle",)]


# --- The travel envelope: one cap, checked at the move's endpoint ----------
#
# `left`/`right` were uncapped relative moves: nothing stopped a typo from
# driving the arm into the rig and wrapping its cable -- component damage,
# not a bad measurement. Each now predicts the offset from saved zero it
# would end at and refuses to leave the envelope, with one exception so a
# stranded platform can always be walked back in. No override exists.


def seed_offset(controller, degrees: str) -> None:
    """Set the controller's believed offset from saved zero."""

    controller.offset_result = SimpleNamespace(
        acknowledged=True,
        degrees=Decimal(degrees),
        frames=(f"OA={degrees}\N{DEGREE SIGN}",),
    )


def test_the_travel_envelope_is_one_constant_the_whole_tool_derives_from(
    turntable,
) -> None:
    """Changing this number is an owner ruling, not a runtime decision."""
    assert turntable.TRAVEL_ENVELOPE_DEGREES == 45.0
    assert turntable.MEASUREMENT_MAX_DEGREES == turntable.TRAVEL_ENVELOPE_DEGREES
    assert turntable.MEASUREMENT_MIN_DEGREES == -turntable.TRAVEL_ENVELOPE_DEGREES


@pytest.mark.parametrize(
    ("command", "degrees", "seed", "endpoint", "allowed"),
    [
        ("left", "10", "0.0", 10.0, True),
        ("right", "10", "0.0", -10.0, True),
        # Inclusive, matching `position`'s argument bound.
        ("left", "45", "0.0", 45.0, True),
        ("right", "45", "0.0", -45.0, True),
        ("left", "45.1", "0.0", 45.1, False),
        # A legal-looking nudge that lands past the cap only because of
        # where the platform already is -- why the gate checks the
        # ENDPOINT and not the requested magnitude.
        ("left", "10", "40.0", 50.0, False),
        ("right", "10", "-40.0", -50.0, False),
        # Today's literal rig state: jts3 is parked at -80.87, outside the
        # envelope. Verified on hardware -- vendor `left` INCREASES the
        # offset reading (`left 5` moved -80.87 to -75.87) -- so from a
        # negative offset `left` recovers inward and `right` drives out.
        ("left", "5", "-80.87", -75.87, True),
        ("right", "5", "-80.87", -85.87, False),
        # The same recovery, mirrored past the other end.
        ("right", "5", "80.87", 75.87, True),
        ("left", "5", "80.87", 85.87, False),
        # Inward but not all the way back inside: still allowed. Recovery
        # is a direction, not a single jump.
        ("left", "1", "-80.87", -79.87, True),
        # Inward far enough to cross zero and land outside the FAR side.
        # It DOES end nearer saved zero (49.13 < 80.87), so a rule written
        # on distance alone admits it -- a full swing through the envelope
        # and back out. Recovery must also stay on its own side of zero.
        ("left", "130", "-80.87", 49.13, False),
        ("right", "130", "80.87", -49.13, False),
    ],
)
def test_relative_moves_are_gated_at_their_predicted_endpoint(
    turntable,
    capsys,
    command: str,
    degrees: str,
    seed: str,
    endpoint: float,
    allowed: bool,
) -> None:
    api, factory, controller = fake_api(turntable)
    seed_offset(controller, seed)

    exit_code = turntable.main(
        ["--json", command, degrees], api=api, run_command=healthy_power
    )
    output = parse_output(capsys)
    moved = [call for call in controller.calls if call[0] == "turn_relative"]

    assert exit_code == (0 if allowed else 1)
    assert output["ok"] is allowed
    # One session either way: the gate reads the offset in the very session
    # that would issue the motion, so the belief it decides on is the one
    # the controller holds immediately before the move -- and no retry.
    assert factory.open_calls == [{"port": None}]
    assert controller.calls[0] == ("offset_angle",)
    if allowed:
        assert len(moved) == 1
        assert "reason" not in output
    else:
        assert moved == []
        assert output["reason"] == turntable.TRAVEL_ENVELOPE_EXCEEDED
        assert output["predicted_offset_degrees"] == pytest.approx(endpoint)
        assert output["current_offset_degrees"] == pytest.approx(float(seed))
        assert output["travel_envelope_degrees"] == turntable.TRAVEL_ENVELOPE_DEGREES


@pytest.mark.parametrize(
    ("seed", "inward"),
    [("-80.87", "left"), ("80.87", "right"), ("0.0", None)],
)
def test_a_refusal_names_the_one_direction_that_is_still_legal(
    turntable, capsys, seed: str, inward: str | None
) -> None:
    """Stranded outside the envelope, exactly one direction recovers.
    Inside it none is privileged -- a smaller move or `home` -- so the
    field is null rather than naming a guess.
    """
    api, _factory, controller = fake_api(turntable)
    seed_offset(controller, seed)

    assert (
        turntable.main(["--json", "left", "200"], api=api, run_command=healthy_power)
        == 1
    )
    assert parse_output(capsys)["inward_command"] == inward


def test_the_envelope_has_no_override(turntable, capsys) -> None:
    """The tool's only motion override covers the Pi's supply, never the
    hardware-protection cap. No other flag, environment variable, or
    config widens it either -- by design.
    """
    api, _factory, controller = fake_api(turntable)
    seed_offset(controller, "-80.87")

    assert (
        turntable.main(
            ["--json", "--allow-power-risk", "right", "5"],
            api=api,
            run_command=healthy_power,
        )
        == 1
    )
    output = parse_output(capsys)
    assert output["reason"] == turntable.TRAVEL_ENVELOPE_EXCEEDED
    assert output["power"]["override"] is True
    assert ("turn_relative", "ccw", 5.0) not in controller.calls


@pytest.mark.parametrize(
    "reading",
    [
        SimpleNamespace(acknowledged=False, degrees=Decimal("0.0"), frames=()),
        SimpleNamespace(acknowledged=True, degrees=None, frames=()),
        SimpleNamespace(acknowledged=True, degrees="not a number", frames=()),
        # NaN is the dangerous one: every comparison against it is false,
        # so an unguarded gate would wave it straight past the cap.
        SimpleNamespace(acknowledged=True, degrees=float("nan"), frames=()),
        SimpleNamespace(acknowledged=True, degrees=float("inf"), frames=()),
    ],
)
def test_an_unusable_offset_reading_refuses_the_move(
    turntable, capsys, reading
) -> None:
    api, _factory, controller = fake_api(turntable)
    controller.offset_result = reading

    assert (
        turntable.main(["--json", "left", "5"], api=api, run_command=healthy_power) == 1
    )
    output = parse_output(capsys)
    assert output["reason"] == turntable.TRAVEL_OFFSET_UNREADABLE
    assert controller.calls == [("offset_angle",)]


def test_a_failed_offset_query_sends_no_motion(turntable, capsys) -> None:
    """Same posture as the power preflight: if the envelope cannot be
    checked, nothing moves. The read is not retried -- `left`/`right` are
    zero-retry by contract.
    """
    api, factory, controller = fake_api(turntable)
    controller.offset_angle = record_and_queue(
        controller,
        "offset_angle",
        FakeProtocolError("heartbeat byte appeared inside a protocol frame"),
    )

    assert (
        turntable.main(["--json", "left", "5"], api=api, run_command=healthy_power) == 1
    )
    output = parse_output(capsys)
    assert output["ok"] is False
    assert "retried" not in output
    assert controller.calls == [("offset_angle",)]
    assert factory.open_calls == [{"port": None}]


@pytest.mark.parametrize(
    ("argv", "expected_calls"),
    [
        # `home` ends at zero, inside every envelope.
        (["home"], [("return_to_zero",)]),
        # `stop` is what an operator reaches for when something is already
        # wrong -- it must never need a readable offset to work.
        (["stop"], [("stop",)]),
    ],
)
def test_home_and_stop_are_never_gated_even_from_outside_the_envelope(
    turntable, capsys, argv: list[str], expected_calls
) -> None:
    api, _factory, controller = fake_api(turntable)
    seed_offset(controller, "-80.87")

    assert turntable.main(["--json", *argv], api=api, run_command=healthy_power) == 0
    assert parse_output(capsys)["ok"] is True
    # No offset read at all -- these commands do not consult the envelope.
    assert controller.calls == expected_calls


# --- One retry on the vendor's bare ProtocolError (#2516) -------------------
#
# The vendor's parser refuses every later command in a raced session, so the
# retry needs a fresh `.open()`. A ProtocolError subclass reports a real command
# outcome and is never retried.


class _CommandOutcome(FakeProtocolError):
    """Stand-in for CompletionTimeout or CommandRejected."""


class _OpenFailure(Exception):
    """Stand-in for a StartupSynchronizationError from the second open."""


_RACE = FakeProtocolError("heartbeat byte appeared inside a protocol frame")
_POSITION = ["position", "10", "--confirm-rig-clear", "--confirm-zero-valid"]
_HOME, _MOVE = ("return_to_zero",), ("turn_relative", "ccw", 10.0)
_INCOMPLETE = SimpleNamespace(acknowledged=True, completed=False)


def _caused_by_a_parse_error() -> RuntimeError:
    error = RuntimeError("link did not return to a normal heartbeat")
    error.__cause__ = ValueError("unrelated vendor parse failure")
    return error


@pytest.mark.parametrize(
    ("argv", "method", "outcomes", "error_type", "retried", "calls"),
    [
        (["probe"], "probe", [_RACE], None, True, [("probe",)] * 2),
        (["offset"], "offset_angle", [_RACE], None, True, [("offset_angle",)] * 2),
        # The retry homes again, so a raced move cannot move the arm twice.
        (_POSITION, "return_to_zero", [_RACE], None, True, [_HOME, _HOME, _MOVE]),
        (_POSITION, "turn_relative", [_RACE], None, True, [_HOME, _MOVE] * 2),
        (_POSITION, "return_to_zero", [_RACE, _INCOMPLETE], "incomplete", True, [_HOME] * 2),
        (["probe"], "probe", [_RACE, FakeProtocolError("forbidden control byte")],
         "FakeProtocolError", True, [("probe",)] * 2),
        (_POSITION, "turn_relative", [_CommandOutcome("no TB_END arrived")],
         "_CommandOutcome", False, [_HOME, _MOVE]),
        (["probe"], "probe", [RuntimeError("other")], "RuntimeError", False, [("probe",)]),
        (["left", "10"], "turn_relative", [_caused_by_a_parse_error()], "RuntimeError", False,
         [("offset_angle",), ("turn_relative", "cw", 10.0)]),
        (["left", "10"], "turn_relative", [_RACE], "FakeProtocolError", False,
         [("offset_angle",), ("turn_relative", "cw", 10.0)]),
        (["home"], "return_to_zero", [_RACE], "FakeProtocolError", False, [_HOME]),
        (["stop"], "stop", [_RACE], "FakeProtocolError", False, [("stop",)]),
        (["set-zero", "--confirm-redefine-zero"], "set_zero", [_RACE], "FakeProtocolError",
         False, [("set_zero",)]),
    ],
)
def test_only_a_raced_read_or_guarded_position_runs_once_more_in_a_new_session(
    turntable, capsys, argv, method, outcomes, error_type, retried, calls,
) -> None:
    api, factory, controller = fake_api(turntable)
    works = {"probe": controller.probe_result, "offset_angle": controller.offset_result}.get(
        method, controller.operation_result)
    setattr(controller, method, record_and_queue(controller, method, *outcomes, works))

    code = turntable.main(["--json", *argv], api=api, run_command=healthy_power)

    output = parse_output(capsys)
    assert (code, output["ok"]) == ((0, True) if error_type is None else (1, False))
    assert output.get("retried") is (True if retried else None)
    assert controller.calls == calls
    assert factory.open_calls == [{"port": None}] * (2 if retried else 1)
    assert controller.close_calls == len(factory.open_calls)
    if error_type == "incomplete":
        assert "not attempted" in output["error"]
    elif error_type:
        assert output["error_type"] == error_type
        assert all(str(error) in output["error"] for error in outcomes)
        assert ("after one retry" in output["error"]) is retried


def test_a_second_open_that_fails_still_reports_the_raced_first_attempt(
    turntable, capsys
) -> None:
    controller = FakeController()
    controller.turn_relative = record_and_queue(controller, "turn_relative", _RACE)
    factory = FakeControllerFactory([controller, _OpenFailure("startup never synchronized")])
    api = turntable.TurntableApi(
        discover_devices=lambda: [], controller=factory, protocol_error=FakeProtocolError,
    )

    assert turntable.main(["--json", *_POSITION], api=api, run_command=healthy_power) == 1

    output = parse_output(capsys)
    assert (output["ok"], output["retried"]) == (False, True)
    assert output["error_type"] == "_OpenFailure"
    assert "startup never synchronized" in output["error"]
    assert str(_RACE) in output["error"]
    assert controller.calls == [_HOME, _MOVE]
    assert factory.open_calls == [{"port": None}] * 2


# --- The same retry against the real vendored parser ------------------------


def _vendor_protocol_modules():
    """Import the REAL vendored protocol/controller modules for these tests."""
    vendor_path = str(VENDOR)
    if vendor_path not in sys.path:
        sys.path.insert(0, vendor_path)
    from usb_turntable import controller as vendor_controller
    from usb_turntable import errors as vendor_errors
    from usb_turntable import protocol as vendor_protocol

    return vendor_protocol, vendor_errors, vendor_controller


class _FakeMonotonicClock:
    """Advances synthetic time on every call -- no real sleeping, no flakes."""

    def __init__(self, start: float = 1_000.0, step: float = 0.05) -> None:
        self._now = start
        self._step = step

    def __call__(self) -> float:
        self._now += self._step
        return self._now


class _ScriptedTransport:
    """A real ``Transport`` (see ``protocol.Transport``) that only releases
    a command's scripted response bytes AFTER that command is written --
    otherwise the vendor's own pre-command quiescence check
    (``_prepare_command``) would drain the next command's response before
    the current command was even sent.
    """

    def __init__(self, response_batches: list[list[bytes]]) -> None:
        self._batches = list(response_batches)
        self._pending: list[bytes] = []
        self.writes: list[bytes] = []

    def write(self, payload: bytes, timeout: float = 2.0) -> None:
        self.writes.append(payload)
        if self._batches:
            self._pending = list(self._batches.pop(0))

    def read_chunk(self, timeout: float) -> bytes:
        if self._pending:
            return self._pending.pop(0)
        return b""


def _real_session(vendor_protocol, response_batches, **timing):
    """A REAL, already-``synchronized`` ProtocolSession over a scripted
    transport.
    """
    timing.setdefault("response_timeout", 0.3)
    timing.setdefault("motion_timeout", 0.3)
    timing.setdefault("startup_timeout", 1.0)
    session = vendor_protocol.ProtocolSession(
        _ScriptedTransport(response_batches),
        heartbeat=False,
        monotonic=_FakeMonotonicClock(),
        **timing,
    )
    session.synchronized = True
    return session


def _real_controller(vendor_protocol, vendor_controller, response_batches, *, firmware=None, **timing):
    session = _real_session(vendor_protocol, response_batches, **timing)
    controller = vendor_controller.TurntableController(session, port="/dev/fake0")
    if firmware is not None:
        controller._firmware = firmware
    return controller


class _RealControllerFactory:
    """``TurntableApi.controller`` stand-in whose ``.open()`` hands out
    pre-built REAL ``TurntableController`` instances in order -- one per
    scripted session, so a retry's second ``.open()`` call gets a genuinely
    different, freshly-synchronized controller, exactly like a second CLI
    invocation would.
    """

    def __init__(self, controllers) -> None:
        self._controllers = list(controllers)
        self.open_calls: list[dict[str, object]] = []

    def open(self, **kwargs):
        self.open_calls.append(kwargs)
        if not self._controllers:
            raise AssertionError("controller.open() called more times than scripted")
        return self._controllers.pop(0)


def test_wrapper_recovers_the_real_race_via_a_fresh_session(turntable, capsys) -> None:
    """The retry recovers against the REAL ProtocolSession, FrameParser and
    TurntableController, because it opens a new controller."""
    vendor_protocol, vendor_errors, vendor_controller = _vendor_protocol_modules()

    session1_controller = _real_controller(vendor_protocol, vendor_controller, [[b"CR+O", b"#"]])
    session2_controller = _real_controller(
        vendor_protocol,
        vendor_controller,
        [
            [b"CR+OK;"],
            [b"FWV=V2R05C02;CR+OK;"],
            [b"PN=MT320RUBL40ProV3;CR+OK;"],
        ],
    )
    factory = _RealControllerFactory([session1_controller, session2_controller])
    api = turntable.TurntableApi(
        discover_devices=lambda: [],
        controller=factory,
        protocol_error=vendor_errors.ProtocolError,
    )

    assert turntable.main(["--json", "probe"], api=api) == 0

    output = parse_output(capsys)
    assert output["ok"] is True
    assert output["retried"] is True
    assert output["result"]["connected"] is True
    assert output["result"]["product"] == "MT320RUBL40ProV3"
    assert len(factory.open_calls) == 2
    # Only the raced attempt used session 1; the recovered probe ran
    # entirely on session 2's fresh parser.
    assert session1_controller.session.transport.writes == [b"CT();"]
    assert len(session2_controller.session.transport.writes) == 3


def test_real_completion_timeout_is_never_retried(turntable, capsys) -> None:
    """Fix-round blocker 2's proof, against the REAL vendor exception
    hierarchy: a motion command acknowledged but never confirmed complete
    raises ``CompletionTimeout`` -- a ``ProtocolError`` SUBCLASS -- which
    must propagate on the very first attempt.
    """
    vendor_protocol, vendor_errors, vendor_controller = _vendor_protocol_modules()

    # Guarded `position` homes first; give it a no-op home (offset already
    # zero) so the single execute_motion() exchange below is the move,
    # acknowledged (CR+OK) but never completed (no CR+EVENT=TB_END).
    controller = _real_controller(
        vendor_protocol,
        vendor_controller,
        [
            [b"OffsetAngle= +0.00\xa1\xe3\r\nCR+OK;"],  # return_to_zero's offset check
            [b"CR+OK;"],  # TURNSINGLE acknowledged, then nothing -- no TB_END
        ],
        firmware="V2R05C02",
    )
    factory = _RealControllerFactory([controller])
    api = turntable.TurntableApi(
        discover_devices=lambda: [],
        controller=factory,
        protocol_error=vendor_errors.ProtocolError,
    )

    assert (
        turntable.main(
            [
                "--json",
                "position",
                "10",
                "--confirm-rig-clear",
                "--confirm-zero-valid",
            ],
            api=api,
            run_command=healthy_power,
        )
        == 1
    )

    output = parse_output(capsys)
    assert output["ok"] is False
    assert "retried" not in output
    assert output["error_type"] == "CompletionTimeout"
    assert isinstance(vendor_errors.CompletionTimeout(""), vendor_errors.ProtocolError)
    assert type(vendor_errors.CompletionTimeout("")) is not vendor_errors.ProtocolError
    # Exactly one fresh session, one motion command written -- no retry, no
    # silently re-issued move.
    assert len(factory.open_calls) == 1
    assert controller.session.transport.writes == [
        b"CT+GETOFFSETANGLE();",
        b"CT+TURNSINGLE(1,10);",
    ]


def test_incomplete_operation_is_not_success(turntable, capsys) -> None:
    api, _factory, controller = fake_api(turntable)
    controller.operation_result.completed = False

    assert turntable.main(
        ["--json", "home"], api=api, run_command=healthy_power
    ) == 1
    assert parse_output(capsys)["ok"] is False


@pytest.mark.parametrize("degrees", ["-45.1", "45.1", "nan", "inf", "-inf"])
def test_guarded_position_rejects_out_of_range_before_open(
    turntable,
    degrees: str,
) -> None:
    api, factory, _controller = fake_api(turntable)

    def unexpected_power_probe(*args, **kwargs):
        raise AssertionError("invalid target must fail before power preflight")

    with pytest.raises(SystemExit) as exc_info:
        turntable.main(
            [
                "position",
                degrees,
                "--confirm-rig-clear",
                "--confirm-zero-valid",
            ],
            api=api,
            run_command=unexpected_power_probe,
        )
    assert exc_info.value.code == 2
    assert factory.open_calls == []


@pytest.mark.parametrize("degrees", ["0", "-1", "nan", "inf"])
def test_relative_turn_rejects_invalid_degrees(turntable, degrees: str) -> None:
    with pytest.raises(SystemExit) as exc_info:
        turntable.build_parser().parse_args(["left", degrees])
    assert exc_info.value.code == 2
