# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path

import pytest

from jasper.audio_hardware.config_txt import MANAGED_BLOCK_BEGIN, render_boot_config
from jasper.audio_hardware.i2s_hat import (
    I2S_HAT_BLOCK_BEGIN,
    I2sHatCollision,
    write_i2s_hat_intent,
)
from jasper.audio_hardware.usb_port_role import (
    UsbPortRoleState,
    reconcile_boot_config,
    resolve_usb_port_role,
)
from jasper.cli.usb_port_role import main

from ._boot_paths import HAND_WRITTEN_BASE, PERIPHERAL, PI5, boot_paths
from ._hat_eeprom import write_hat_eeprom
from ._log_events import stderr_event, stderr_events

ZERO = "Raspberry Pi Zero 2 W Rev 1.0"
I2S = "[all]\ndtoverlay=hifiberry-dac8x\n"
HOST = "[all]\ndtoverlay=dwc2,dr_mode=host\n"


def _serialized_role(**overrides) -> dict[str, object]:
    raw: dict[str, object] = {
        "board_model": PI5,
        "board_topology": "separate_host_ports",
        "desired_role": "peripheral",
        "configured_role": "peripheral",
        "active_role": "peripheral",
        "gadget_available": True,
        "reboot_required": False,
        "reason": "available",
        "decision_reason": "dedicated_host_ports_leave_otg_available",
        "management_transport_available": True,
        "configured_i2s_overlays": [],
    }
    raw.update(overrides)
    return raw


@pytest.mark.parametrize(
    "model,config,active,observed,desired,available,management,reboot,reason",
    [
        (ZERO, HOST, "host", "unknown", "host", False, False, False,
         "shared_otg_defaults_host_without_i2s"),
        (ZERO, HOST, "host", "apple_usb_c_dongle", "host", False, False, False,
         "shared_otg_usb_output_requires_host"),
        (ZERO, I2S + PERIPHERAL, "peripheral", "unknown", "peripheral", True, True,
         False, "available"),
        (PI5, PERIPHERAL, "peripheral", "apple_usb_c_dongle", "peripheral", True,
         True, False, "available"),
        (ZERO, PERIPHERAL, "peripheral", "unknown", "host", False, True, True,
         "role_change_pending_reboot"),
        (PI5, PERIPHERAL, "unknown", "unknown", "peripheral", False, False, False,
         "dedicated_host_ports_leave_otg_available"),
        ("Acme SBC", PERIPHERAL, "peripheral", "unknown", "unknown", False, False,
         False, "unsupported_board"),
    ],
)
def test_usb_role_availability_and_saved_state(
    model, config, active, observed, desired, available, management, reboot, reason,
) -> None:
    state = resolve_usb_port_role(
        board_model=model, boot_config=config, active_role=active,
        observed_output_profile_id=observed,
    )

    assert state.desired_role == desired
    assert state.gadget_available is available
    assert state.management_transport_available is management
    assert state.reboot_required is reboot
    assert state.reason == reason
    raw = state.to_dict()
    assert UsbPortRoleState.from_mapping(raw) == state
    for field in ("gadget_available", "management_transport_available", "reboot_required"):
        for invalid in (not raw[field], int(raw[field]), None):
            assert UsbPortRoleState.from_mapping({**raw, field: invalid}) is None
    assert UsbPortRoleState.from_mapping({**raw, "reason": "invalid"}) is None


def test_unknown_role_never_requests_boot_config_mutation() -> None:
    assert render_boot_config(PERIPHERAL, "unknown") == PERIPHERAL


def test_reconcile_refuses_a_hand_written_overlay_collision(
    tmp_path: Path, capsys
) -> None:
    model, config, intent, hat, udc = boot_paths(tmp_path)
    config.write_text(
        "[all]\ndtoverlay=merus-amp\ndtoverlay=dwc2,dr_mode=peripheral\n",
        encoding="utf-8",
    )
    write_i2s_hat_intent("innomaker_hifi_amp_pro", intent)
    (udc / "3f980000.usb").mkdir(parents=True)

    _, _, hat_changed, desired, _, collision = reconcile_boot_config(
        model_path=model,
        boot_config_path=config,
        udc_class_dir=udc,
        i2s_hat_intent_path=intent,
        hat_dir=hat,
    )

    # The hand-written line is never deleted or folded into a managed
    # block: two I2S machine drivers on one boot config is not a state
    # this writes, so it refuses and reports the collision instead.
    assert hat_changed is False
    assert desired == "innomaker_hifi_amp_pro"
    assert collision == I2sHatCollision(
        managed_overlay="merus-amp", colliding_overlays=("merus-amp",)
    )
    unchanged = config.read_text(encoding="utf-8")
    assert I2S_HAT_BLOCK_BEGIN not in unchanged
    assert unchanged.count("dtoverlay=merus-amp") == 1

    capsys.readouterr()
    result = main(
        [
            "--reconcile-boot",
            "--i2s-hat-intent-file",
            str(intent),
            "--model-file",
            str(model),
            "--boot-config",
            str(config),
            "--udc-class-dir",
            str(udc),
            "--hat-dir",
            str(hat),
        ]
    )
    captured = capsys.readouterr()
    assert result == 0
    assert stderr_event(captured.err, "hardware.i2s_hat_boot_config_conflict") == {
        "managed_overlay": "merus-amp",
        "colliding_overlays": "merus-amp",
    }
    # A refusal wrote nothing, so the conflict stands alone: no change event.
    assert stderr_events(captured.err, "hardware.i2s_hat_boot_config_changed") == []
    assert "event=" not in captured.out


def test_hat_changed_and_durability_are_reported(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    model, config, intent, hat, udc = boot_paths(tmp_path)
    config.write_text(PERIPHERAL, encoding="utf-8")
    write_i2s_hat_intent("innomaker_hifi_amp_pro", intent)
    (udc / "3f980000.usb").mkdir(parents=True)

    _, changed, hat_changed, desired, _, collision = reconcile_boot_config(
        model_path=model,
        boot_config_path=config,
        udc_class_dir=udc,
        i2s_hat_intent_path=intent,
        hat_dir=hat,
    )

    assert changed is True
    assert hat_changed is True
    assert desired == "innomaker_hifi_amp_pro"
    assert collision is None
    assert I2S_HAT_BLOCK_BEGIN in config.read_text(encoding="utf-8")

    # A second reconcile with the same intent is a no-op.
    _, changed_again, hat_changed_again, _, _, collision_again = reconcile_boot_config(
        model_path=model,
        boot_config_path=config,
        udc_class_dir=udc,
        i2s_hat_intent_path=intent,
        hat_dir=hat,
    )
    assert changed_again is False
    assert hat_changed_again is False
    assert collision_again is None

    invalid = config.read_text(encoding="utf-8").replace(
        "dtoverlay=merus-amp", "dtoverlay=merus-amp,unexpected=1"
    )
    config.write_text(invalid, encoding="utf-8")
    with pytest.raises(ValueError):
        reconcile_boot_config(
            model_path=model,
            boot_config_path=config,
            udc_class_dir=udc,
            i2s_hat_intent_path=intent,
            hat_dir=hat,
        )
    assert config.read_text(encoding="utf-8") == invalid

    def publish_then_fail(path, text, **_kwargs):
        Path(path).write_text(text, encoding="utf-8")
        raise OSError("simulated directory fsync failure")

    config.write_text(PERIPHERAL, encoding="utf-8")
    monkeypatch.setattr(
        "jasper.audio_hardware.usb_port_role.atomic_write_text", publish_then_fail
    )
    monkeypatch.setenv("JASPER_PI_MODEL_FILE", str(model))
    monkeypatch.setenv("JTS_BOOT_CONFIG_FILE", str(config))
    monkeypatch.setenv("JASPER_UDC_CLASS_DIR", str(udc))
    result = main(
        [
            "--reconcile-boot",
            "--i2s-hat-intent-file",
            str(intent),
            "--hat-dir",
            str(hat),
        ]
    )

    # 74 (published, keep going) rather than 66 (nothing written): the file the
    # non-durable publish left behind is on disk.
    assert result == 74
    assert "dtoverlay=merus-amp" in config.read_text(encoding="utf-8")


def test_unsupported_board_never_mutates_hat_boot_setting(tmp_path: Path) -> None:
    original = "[all]\ndtparam=audio=on\n"
    model, config, intent, hat, udc = boot_paths(
        tmp_path, model_text="Acme SBC", boot_config=original
    )
    write_i2s_hat_intent("innomaker_hifi_amp_pro", intent)

    state, changed, hat_changed, _, _, collision = reconcile_boot_config(
        model_path=model,
        boot_config_path=config,
        udc_class_dir=udc,
        i2s_hat_intent_path=intent,
        hat_dir=hat,
    )

    assert state.board_topology == "unsupported"
    assert changed is False and hat_changed is False
    assert collision is None
    assert config.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("hat_product", "intent_profile", "boot_config", "desired", "block", "collision"),
    [
        # A HAT that names itself is applied with no saved intent at all.
        (
            "StudioDAC8x",
            None,
            PERIPHERAL,
            "hifiberry_dac8x_studio",
            "hifiberry-studio-dac8x",
            None,
        ),
        # The jts3 config: a hand-written DAC8x overlay already runs this
        # Studio board (ADR-0448). Nothing is written, nothing collides, and
        # the desired row is the one that overlay boots, so no reboot is owed.
        ("StudioDAC8x", None, HAND_WRITTEN_BASE, "hifiberry_dac8x", None, None),
        # Detection never compounds a hand-written line of other hardware: it
        # refuses and reports, leaving the file's own overlay standing.
        (
            "StudioDAC8x",
            None,
            "[all]\ndtoverlay=merus-amp\n",
            "hifiberry_dac8x_studio",
            None,
            I2sHatCollision(
                managed_overlay="hifiberry-studio-dac8x",
                colliding_overlays=("merus-amp",),
            ),
        ),
        # No EEPROM to read: the saved intent is the only answer left.
        (
            None,
            "innomaker_hifi_amp_pro",
            PERIPHERAL,
            "innomaker_hifi_amp_pro",
            "merus-amp",
            None,
        ),
        # Neither -- the jts3 incident's pin: a hand-written line survives a
        # reconcile pass untouched, and no managed block appears.
        (None, None, HAND_WRITTEN_BASE, None, None, None),
        # An EEPROM product no profile claims is no evidence, not a claim.
        ("MysteryDAC8x", None, HAND_WRITTEN_BASE, None, None, None),
        # Detection outranks a saved intent naming different hardware.
        (
            "StudioDAC8x",
            "innomaker_hifi_amp_pro",
            PERIPHERAL,
            "hifiberry_dac8x_studio",
            "hifiberry-studio-dac8x",
            None,
        ),
    ],
)
def test_i2s_hat_desired_profile_resolution_order(
    tmp_path: Path,
    hat_product: str | None,
    intent_profile: str | None,
    boot_config: str,
    desired: str | None,
    block: str | None,
    collision: I2sHatCollision | None,
) -> None:
    """EEPROM first, then the saved intent, then nothing at all (ADR-0234)."""

    model, config, intent, hat, udc = boot_paths(tmp_path, boot_config=boot_config)
    if hat_product is not None:
        write_hat_eeprom(hat, product=hat_product)
    if intent_profile is not None:
        write_i2s_hat_intent(intent_profile, intent)
    hand_written = config.read_text(encoding="utf-8").count("dtoverlay=hifiberry-dac8x")

    _, _, hat_changed, resolved, _, reported = reconcile_boot_config(
        model_path=model,
        boot_config_path=config,
        udc_class_dir=udc,
        i2s_hat_intent_path=intent,
        hat_dir=hat,
    )

    assert resolved == desired
    assert hat_changed is (block is not None)
    assert reported == collision
    rendered = config.read_text(encoding="utf-8")
    assert rendered.count("dtoverlay=hifiberry-dac8x") == hand_written
    if block is None:
        assert I2S_HAT_BLOCK_BEGIN not in rendered
    else:
        assert I2S_HAT_BLOCK_BEGIN in rendered
        assert f"dtoverlay={block}\n" in rendered


def test_absent_intent_file_leaves_an_existing_managed_block_alone(
    tmp_path: Path,
) -> None:
    """An absent intent file (never saved) differs from an explicit "none"."""
    model, config, intent, hat, udc = boot_paths(tmp_path)
    config.write_text(PERIPHERAL, encoding="utf-8")
    write_i2s_hat_intent("innomaker_hifi_amp_pro", intent)
    (udc / "3f980000.usb").mkdir(parents=True)
    reconcile_boot_config(
        model_path=model,
        boot_config_path=config,
        udc_class_dir=udc,
        i2s_hat_intent_path=intent,
        hat_dir=hat,
    )
    with_managed_block = config.read_text(encoding="utf-8")
    assert I2S_HAT_BLOCK_BEGIN in with_managed_block
    intent.unlink()

    _, changed, hat_changed, desired, _, collision = reconcile_boot_config(
        model_path=model,
        boot_config_path=config,
        udc_class_dir=udc,
        i2s_hat_intent_path=intent,
        hat_dir=hat,
    )

    assert desired is None
    assert hat_changed is False
    assert collision is None
    assert config.read_text(encoding="utf-8") == with_managed_block

    # A present-but-explicit-none intent, in contrast, DOES remove it.
    write_i2s_hat_intent(None, intent)
    _, _, explicit_hat_changed, explicit_desired, _, _ = reconcile_boot_config(
        model_path=model,
        boot_config_path=config,
        udc_class_dir=udc,
        i2s_hat_intent_path=intent,
        hat_dir=hat,
    )
    assert explicit_desired is None
    assert explicit_hat_changed is True
    assert I2S_HAT_BLOCK_BEGIN not in config.read_text(encoding="utf-8")


def test_serialized_role_rejects_board_topology_mismatch() -> None:
    raw = _serialized_role(board_model=ZERO)

    assert UsbPortRoleState.from_mapping(raw) is None


def test_serialized_shared_peripheral_requires_registered_i2s_overlay() -> None:
    raw = _serialized_role(
        board_model=ZERO,
        board_topology="shared_otg_port",
        decision_reason="registered_i2s_leaves_otg_available",
    )

    assert UsbPortRoleState.from_mapping(raw) is None
    raw["configured_i2s_overlays"] = ["unregistered-overlay"]
    assert UsbPortRoleState.from_mapping(raw) is None


def test_serialized_i2s_overlays_are_normalized_after_validation() -> None:
    raw = _serialized_role(
        board_model=ZERO,
        board_topology="shared_otg_port",
        decision_reason="registered_i2s_leaves_otg_available",
        configured_i2s_overlays=[" HiFiBerry-DAC8x "],
    )

    state = UsbPortRoleState.from_mapping(raw)

    assert state is not None
    assert state.configured_i2s_overlays == ("hifiberry-dac8x",)


def test_serialized_shared_host_rejects_i2s_evidence() -> None:
    raw = _serialized_role(
        board_model=ZERO,
        board_topology="shared_otg_port",
        desired_role="host",
        configured_role="host",
        active_role="host",
        gadget_available=False,
        reason="shared_otg_defaults_host_without_i2s",
        decision_reason="shared_otg_defaults_host_without_i2s",
        management_transport_available=False,
        configured_i2s_overlays=["hifiberry-dac8x"],
    )

    assert UsbPortRoleState.from_mapping(raw) is None


def test_reconcile_boot_config_preserves_unrelated_conditional_role(
    tmp_path: Path,
) -> None:
    model = tmp_path / "model"
    config = tmp_path / "config.txt"
    udc = tmp_path / "udc"
    model.write_text(ZERO, encoding="utf-8")
    config.write_text(
        "[cm5]\ndtoverlay=dwc2,dr_mode=host\n[all]\nfoo=1\n",
        encoding="utf-8",
    )
    udc.mkdir()

    state, changed, _, _, _, _ = reconcile_boot_config(
        model_path=model,
        boot_config_path=config,
        udc_class_dir=udc,
        hat_dir=tmp_path / "hat",
    )
    first = config.read_text(encoding="utf-8")
    _, changed_again, _, _, _, _ = reconcile_boot_config(
        model_path=model,
        boot_config_path=config,
        udc_class_dir=udc,
        hat_dir=tmp_path / "hat",
    )

    assert changed is True
    assert state.desired_role == "host"
    assert first.count("dtoverlay=dwc2,dr_mode=host") == 2
    assert "[cm5]\ndtoverlay=dwc2,dr_mode=host" in first
    assert changed_again is False
    assert config.read_text(encoding="utf-8") == first


def test_unbalanced_managed_block_fails_without_mutating_boot_config(
    tmp_path: Path,
) -> None:
    import pytest

    model = tmp_path / "model"
    config = tmp_path / "config.txt"
    udc = tmp_path / "udc"
    original = (
        f"[all]\n{MANAGED_BLOCK_BEGIN}\n"
        "# JTS hardware reconciliation: host mode.\n"
        "dtoverlay=dwc2,dr_mode=host\n"
    )
    model.write_text(ZERO, encoding="utf-8")
    config.write_text(original, encoding="utf-8")
    udc.mkdir()

    with pytest.raises(ValueError, match="missing its end marker"):
        reconcile_boot_config(
            model_path=model,
            boot_config_path=config,
            udc_class_dir=udc,
            hat_dir=tmp_path / "hat",
        )
    assert config.read_text(encoding="utf-8") == original


def test_cli_config_normalization_does_not_claim_same_role_needs_reboot(
    tmp_path: Path,
    capsys,
) -> None:
    model = tmp_path / "model"
    config = tmp_path / "config.txt"
    udc = tmp_path / "udc"
    model.write_text(PI5, encoding="utf-8")
    config.write_text(PERIPHERAL, encoding="utf-8")
    (udc / "3f980000.usb").mkdir(parents=True)

    assert main(
        [
            "--reconcile-boot",
            "--model-file",
            str(model),
            "--boot-config",
            str(config),
            "--udc-class-dir",
            str(udc),
            "--hat-dir",
            str(tmp_path / "hat"),
        ]
    ) == 0

    captured = capsys.readouterr()
    assert stderr_event(captured.err, "hardware.boot_config_changed") == {
        "reboot_required": "0",
    }
    assert "event=" not in captured.out


def test_i2s_hat_self_heal_after_hand_deleted_managed_block_logs_changed_event(
    tmp_path: Path, capsys
) -> None:
    """A managed block removed by hand (not via intent) is rewritten today
    (G6, ADR-0235 R3): the rewrite itself must not be silent (G4)."""

    model, config, intent, hat, udc = boot_paths(tmp_path)
    config.write_text(PERIPHERAL, encoding="utf-8")
    write_i2s_hat_intent("innomaker_hifi_amp_pro", intent)
    (udc / "3f980000.usb").mkdir(parents=True)
    cli_args = [
        "--reconcile-boot",
        "--i2s-hat-intent-file",
        str(intent),
        "--model-file",
        str(model),
        "--boot-config",
        str(config),
        "--udc-class-dir",
        str(udc),
        "--hat-dir",
        str(hat),
    ]

    assert main(cli_args) == 0
    assert I2S_HAT_BLOCK_BEGIN in config.read_text(encoding="utf-8")

    # An operator (or another tool) edits config.txt directly and drops the
    # managed block; the intent file still names the HAT.
    config.write_text(PERIPHERAL, encoding="utf-8")
    capsys.readouterr()

    assert main(cli_args) == 0
    captured = capsys.readouterr()
    assert stderr_event(captured.err, "hardware.i2s_hat_boot_config_changed") == {
        "profile": "innomaker_hifi_amp_pro",
    }
    assert I2S_HAT_BLOCK_BEGIN in config.read_text(encoding="utf-8")

    # A pass that changes nothing is silent: the event marks the transition,
    # not the desired state.
    assert main(cli_args) == 0
    assert (
        stderr_events(
            capsys.readouterr().err, "hardware.i2s_hat_boot_config_changed"
        )
        == []
    )


@pytest.mark.parametrize(
    ("udc_present", "available", "active", "reason", "exit_code"),
    [
        (False, "false", "host", "role_change_pending_reboot", 1),
        (True, "true", "peripheral", "available", 0),
    ],
    ids=["no_gadget", "gadget_bound"],
)
def test_management_transport_probe_reports_structured_fields(
    tmp_path: Path,
    capsys,
    udc_present: bool,
    available: str,
    active: str,
    reason: str,
    exit_code: int,
) -> None:
    model, config, _intent, hat, udc = boot_paths(tmp_path)
    if udc_present:
        (udc / "3f980000.usb").mkdir(parents=True)

    assert main(
        [
            "--require-management-transport",
            "--model-file",
            str(model),
            "--boot-config",
            str(config),
            "--udc-class-dir",
            str(udc),
            "--hat-dir",
            str(hat),
        ]
    ) == exit_code

    captured = capsys.readouterr()
    assert stderr_event(captured.err, "hardware.usb_management_transport") == {
        "available": available,
        "desired": "peripheral",
        "active": active,
        "reason": reason,
    }
