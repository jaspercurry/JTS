# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from dataclasses import fields
from pathlib import Path

import pytest

from jasper.output import dac
from jasper.output.dac import (
    APPLE_DONGLE_USB_ID,
    APPLE_USB_C_DONGLE,
    GENERIC_USB_STEREO,
    HIFIBERRY_DAC8X,
    HIFIBERRY_DAC8X_STUDIO,
    DacProfile,
    LatencyFloor,
)
from jasper.output.hat_eeprom import HatEeprom, read_hat_eeprom
from jasper.route.settings import outputd_dac_buffer_pair_error

from tests._hat_eeprom import write_hat_eeprom

ROOT = Path(__file__).resolve().parents[2]
UNKNOWN = "unknown_usb_dac"

# What each board was measured to do: the ALSA format its silicon opens and the
# smallest outputd buffer that ran without an xrun.
BOARDS = {
    "apple_usb_c_dongle": dict(
        label="Apple USB-C audio adapter", physical_output_count=2, active_outputd_lane_channels=2, connection="usb",
        usb_ids=(APPLE_DONGLE_USB_ID,), dtoverlay=None, final_edge_format="S24_3LE", latency_floor=LatencyFloor(256),
        clock_domain_label="Single Apple USB audio device clock"),
    "hifiberry_dac8x": dict(
        label="HiFiBerry DAC8x", physical_output_count=8, active_outputd_lane_channels=8, connection="i2s",
        usb_ids=(), dtoverlay="hifiberry-dac8x", final_edge_format="S32_LE", latency_floor=LatencyFloor(256),
        clock_domain_label="Single HiFiBerry DAC8x device clock"),
    "hifiberry_dac8x_studio": dict(
        label="HiFiBerry DAC8x Studio", physical_output_count=8, active_outputd_lane_channels=8, connection="i2s",
        usb_ids=(), dtoverlay="hifiberry-studio-dac8x", final_edge_format="S32_LE", latency_floor=LatencyFloor(256),
        clock_domain_label="Single HiFiBerry DAC8x device clock"),
    "innomaker_hifi_amp_pro": dict(
        label="InnoMaker HiFi AMP Pro", physical_output_count=2, active_outputd_lane_channels=2, connection="i2s",
        usb_ids=(), dtoverlay="merus-amp", final_edge_format="S32_LE", latency_floor=LatencyFloor(512),
        clock_domain_label="Single InnoMaker HiFi AMP Pro device clock"),
    # Unmeasured, so it claims nothing: no lane, no floor, no mixer write.
    "generic_usb_stereo": dict(
        label="Generic USB stereo DAC", physical_output_count=2, active_outputd_lane_channels=None, connection="usb",
        usb_ids=(), dtoverlay=None, final_edge_format="S16_LE", latency_floor=None, mixer_controls=(),
        clock_domain_label="Single USB audio device clock"),
}


def test_the_registry_holds_these_boards_in_this_order() -> None:
    assert [profile.id for profile in dac.all_profiles()] == list(BOARDS)


@pytest.mark.parametrize("profile_id", BOARDS)
def test_a_board_declares_what_was_measured_on_it(profile_id) -> None:
    profile, board = dac.by_id(profile_id), BOARDS[profile_id]
    assert {name: getattr(profile, name) for name in board} == board
    assert profile.coherent_clock_domain is True
    assert dac.is_known_profile_id(profile_id)
    assert dac.is_boot_managed_i2s_profile(profile) is (board["connection"] == "i2s")
    assert profile.supports_active_outputd_lane is (board["active_outputd_lane_channels"] is not None)
    # The reconciler asks by id; it writes the format as it is, and outputd parks on one it cannot parse.
    assert (dac.label_for(profile_id), dac.physical_output_count_for(profile_id), dac.latency_floor_for(profile_id),
            dac.final_edge_format_for(profile_id), dac.active_outputd_lane_channels_for(profile_id),
            dac.clock_domain_label_for(profile_id), dac.mixer_controls_for(profile_id)) == (
        board["label"], board["physical_output_count"], board["latency_floor"], board["final_edge_format"],
        board["active_outputd_lane_channels"], board["clock_domain_label"], profile.mixer_controls)
    if floor := board["latency_floor"]:
        assert outputd_dac_buffer_pair_error(dac_buffer_frames=floor.outputd_dac_buffer_frames) is None


def test_an_unknown_board_has_no_facts() -> None:
    assert dac.by_id(UNKNOWN) is None
    assert dac.is_known_profile_id(UNKNOWN) is False
    for ask in (dac.label_for, dac.physical_output_count_for, dac.latency_floor_for, dac.final_edge_format_for,
                dac.active_outputd_lane_channels_for, dac.clock_domain_label_for):
        assert ask(UNKNOWN) is None
    assert dac.mixer_controls_for(UNKNOWN) == ()
    assert dac.output_identity_id(UNKNOWN) == UNKNOWN


def test_the_dongle_is_pinned_at_full_level() -> None:
    (control,) = APPLE_USB_C_DONGLE.mixer_controls
    assert (control.name, control.target_percent, control.unmute) == ("Headphone", 100, True)


def test_the_studio_is_the_base_dac8x_on_another_driver_stack() -> None:
    """One silicon: every measured value comes from the base row (ADR-0448)."""
    own = {"id", "label", "supported_card_matches", "eeprom_gated_card_matches", "hat_products", "dtoverlay",
           "mixer_controls", "family_id"}
    assert {field.name for field in fields(DacProfile)
            if getattr(HIFIBERRY_DAC8X_STUDIO, field.name) != getattr(HIFIBERRY_DAC8X, field.name)} == own
    family = (HIFIBERRY_DAC8X, HIFIBERRY_DAC8X_STUDIO)
    for member in family:
        assert dac.output_identity_id(member.id) == HIFIBERRY_DAC8X.id
        assert dac.family_profiles(member.id) == family


STUDIO_618 = "Hifiberry Studio Soundcard"
STUDIO_618_PROC = f" 2 [HiFiBerryStudio]: HifiberryStudio - {STUDIO_618} {STUDIO_618}"

# Real card names: the kernel's, the joined /proc/asound/cards description, and
# the run-together forms that a stripped ALSA card id can have.
LABELS = {
    "apple_usb_c_dongle": ("Apple USB-C to 3.5mm Headphone Jack, USB Audio",),
    "hifiberry_dac8x": (
        "snd_rpi_hifiberry_dac8x",
        " 2 [sndrpihifiberry]: RPi-simple - snd_rpi_hifiberry_dac8x snd_rpi_hifiberry_dac8x"),
    "hifiberry_dac8x_studio": (
        "HiFiBerry Studio DAC8x", "Hifiberry Studio DAC8x",
        " 2 [HiFiBerryStudio]: HifiberryStudio - HiFiBerry Studio DAC8x HiFiBerry Studio DAC8x",
        "HiFiBerry DAC8x Studio, USB Audio", "StudioDAC8x", "DAC8XStudio"),
    "innomaker_hifi_amp_pro": (
        "snd_rpi_merus_amp", "Merus Audio AMP ma120x0p-amp-0", "snd_rpi_merus_amp, Merus Audio Amp ma120x0p-amp-0"),
    "generic_usb_stereo": (),
}


def _claims(label: str) -> list[str]:
    return [profile.id for profile in dac.all_profiles() if any(
        re.search(pattern, label, re.IGNORECASE)
        for pattern in profile.supported_card_matches + profile.eeprom_gated_card_matches)]


def test_every_card_label_belongs_to_one_board() -> None:
    assert list(LABELS) == list(BOARDS)
    assert [profile_id for profile_id, labels in LABELS.items() if not labels] == [GENERIC_USB_STEREO.id]
    for owner, labels in LABELS.items():
        for label in labels:
            assert _claims(label) == [owner], label
            for hat in (None, _hat("StudioDAC8x")):
                assert dac.profile_for_card_label(label, hat=hat) is dac.by_id(owner), label
    assert _claims(STUDIO_618) == [HIFIBERRY_DAC8X_STUDIO.id]


def _hat(product: str | None) -> HatEeprom | None:
    return None if product is None else HatEeprom(vendor="HiFiBerry", product=product, uuid="uuid")


@pytest.mark.parametrize(("label", "product", "expected"), [
    # Linux 6.18 gives the 8-channel DAC8x and the 2-channel Digi one name, so
    # the name alone routes nothing.
    *((label, product, expected) for label in (STUDIO_618, STUDIO_618_PROC) for product, expected in (
        (None, None), ("StudioDAC8x", HIFIBERRY_DAC8X_STUDIO), ("studiodac8x", HIFIBERRY_DAC8X_STUDIO), ("", None),
        # Another board, with the opposite I2S clock role.
        ("StudioDAC8xPro", None))),
    # An EEPROM never makes a route for a name that no board claims.
    *((label, product, None) for product in (None, "StudioDAC8x") for label in (
        "Hifiberry Studio Digi", "Mystery USB DAC", "Some USB Audio DAC", "", "HiFiBerry Studio DAC8x Pro",
        " 3 [HiFiBerryStudio]: HifiberryStudio - HiFiBerry Studio DAC8x Pro HiFiBerry Studio DAC8x Pro",
        "StudioDAC8xPro", "DAC8XStudioPro")),
])
def test_an_eeprom_only_settles_a_name_that_two_boards_share(label, product, expected) -> None:
    assert dac.profile_for_card_label(label, hat=_hat(product)) is expected


@pytest.mark.parametrize(("product", "expected"), [
    ("StudioDAC8x", HIFIBERRY_DAC8X_STUDIO), ("studiodac8x", HIFIBERRY_DAC8X_STUDIO),
    ("StudioDAC8xPro", None), ("unregistered_hat_product", None), ("", None), (None, None)])
def test_a_fitted_hat_names_its_board_before_a_driver_binds(product, expected) -> None:
    assert dac.profile_for_hat(_hat(product)) is expected


def test_the_eeprom_reader_answers_what_the_node_publishes(tmp_path: Path) -> None:
    assert read_hat_eeprom(tmp_path / "absent") is None
    assert read_hat_eeprom(tmp_path) is None
    # The firmware ends each value with a NUL.
    write_hat_eeprom(tmp_path, product="StudioDAC8x")
    assert read_hat_eeprom(tmp_path) == HatEeprom(
        vendor="HiFiBerry", product="StudioDAC8x", uuid="be3b8164-dd7b-48fc-ab27-79dd7c641980")
    write_hat_eeprom(tmp_path / "partial", uuid=None)
    assert read_hat_eeprom(tmp_path / "partial") == HatEeprom(vendor="HiFiBerry", product="", uuid="")


def _profile(**overrides) -> DacProfile:
    return DacProfile(**{
        "id": "a_board", "label": "A board", "physical_output_count": 2, "coherent_clock_domain": True,
        "clock_domain_label": "Its clock", "supported_card_matches": ("a board",), **overrides})


@pytest.mark.parametrize("overrides", [
    {"id": "../bad"}, {"label": " "}, {"clock_domain_label": " "}, {"physical_output_count": -1},
    {"connection": "spi"}, {"dtoverlay": "an-overlay"}, {"connection": "i2s"},
    {"connection": "i2s", "dtoverlay": "an-overlay", "usb_ids": ("1:2",)},
    {"supported_card_matches": ()}, {"supported_card_matches": ("(",)}, {"eeprom_gated_card_matches": ("a board",)},
    {"supports_active_outputd_lane": True}, {"active_outputd_lane_channels": 2},
    {"supports_active_outputd_lane": True, "active_outputd_lane_channels": 0},
    {"supports_active_outputd_lane": True, "active_outputd_lane_channels": 4},
], ids=str)
def test_a_board_with_a_bad_shape_cannot_be_declared(overrides) -> None:
    assert _profile(supports_active_outputd_lane=True, active_outputd_lane_channels=2)
    with pytest.raises((ValueError, re.error)):
        _profile(**overrides)


@pytest.mark.parametrize("target", [
    {}, {"target_percent": 101}, {"target_percent": -1}, {"target_percent": 50, "target_db": 0.0},
    {"target_db": 0.0, "unmute": True}])
def test_a_mixer_control_has_one_target_in_its_range(target) -> None:
    assert dac.MixerControl("Headphone", target_percent=0)
    with pytest.raises(ValueError):
        dac.MixerControl("Headphone", **target)
    with pytest.raises(ValueError):
        dac.MixerControl(" ", target_percent=100)


@pytest.mark.parametrize("frames", [0, -1])
def test_latency_floor_rejects_a_nonpositive_dac_buffer(frames) -> None:
    assert LatencyFloor(outputd_dac_buffer_frames=1)
    with pytest.raises(ValueError):
        LatencyFloor(outputd_dac_buffer_frames=frames)


def _rust_env_match_literals(anchor: str) -> list[str]:
    """The string literals of one ``match env_str(...)`` block of outputd, up to
    its catch-all arm."""
    config_rs = (ROOT / "rust" / "jasper-outputd" / "src" / "config.rs").read_text(encoding="utf-8")
    _, found, after = config_rs.partition(anchor)
    assert found, "outputd's parse moved: point this parser at it, do not delete the contract"
    return re.findall(r'"([^"]*)"', after.split("other =>", 1)[0])


def test_the_accepted_final_edge_format_set_is_exactly_what_outputd_parses() -> None:
    """outputd parks at exit 78, silent, on a format that it cannot parse."""
    accepted = {"S16_LE", "S24_3LE", "S32_LE"}
    assert set(_rust_env_match_literals(
        'let declared_dac_format = match env_str("JASPER_OUTPUTD_DAC_FORMAT", "").trim() {')) == {"", *accepted}
    assert set(dac.FINAL_EDGE_FORMATS) == accepted
    for value in accepted:
        assert _profile(final_edge_format=value).final_edge_format == value
    # S24_LE holds the same 24 bits in four bytes; the packed form has three.
    for value in ("S24_LE", "S24_3BE", "s24_3le", "S32_BE", "FLOAT_LE", ""):
        with pytest.raises(ValueError):
            _profile(final_edge_format=value)


def test_apple_dongle_usb_id_matches_udev_rules_and_installer() -> None:
    """The udev rules and the installer hold copies that cannot import it."""
    vendor, product = APPLE_DONGLE_USB_ID.split(":")
    mixer_rule = (ROOT / "deploy/udev/99-jasper-apple-dongle.rules").read_text(encoding="utf-8")
    for attr in ("ATTRS", "ATTR"):
        for key, expected in (("idVendor", vendor), ("idProduct", product)):
            assert set(re.findall(rf'{attr}\{{{key}\}}=="([^"]*)"', mixer_rule)) == {expected}, (attr, key)
    # The kernel's PRODUCT drops the leading zero of the vendor.
    hotplug_rule = (ROOT / "deploy/udev/99-jasper-audio-hardware-reconcile.rules").read_text(encoding="utf-8")
    assert set(re.findall(r'ENV\{PRODUCT\}=="([^"]*)"', hotplug_rule)) == {f"{vendor.lstrip('0')}/{product}/*"}
    installer = (ROOT / "deploy/lib/install/systemd-units.sh").read_text(encoding="utf-8")
    assert f'"${{vendor}}" == "{vendor}" && "${{product}}" == "{product}"' in installer
