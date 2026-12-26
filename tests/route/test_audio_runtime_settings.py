# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from pathlib import Path

import pytest

from jasper.output.dac import APPLE_USB_C_DONGLE_ID
from jasper.route.runtime_overrides import (
    DEFAULT_AUDIO_RUNTIME_OVERRIDES_PATH,
    RuntimeOverrideEntry,
)
from jasper.route.settings import (
    AUDIO_ROUTE_PROFILE_KEY,
    DEFAULT_OUTPUTD_DAC_BUFFER_FRAMES,
    FANIN_INPUT_BUFFER_KEY,
    FANIN_USB_DIRECT_PERIOD_KEY,
    OUTPUTD_DAC_BUFFER_KEY,
    OUTPUTD_LATENCY_KEYS,
    OUTPUTD_MIN_BUFFER_PERIOD_MULTIPLIER,
    ROUTE_USB_LOW_LATENCY_48K,
    outputd_dac_buffer_pair_error,
    outputd_env_buffer_pair_error,
)
from jasper.route.plan import build_audio_runtime_plan
from jasper.platform.env_load import BASE_ENV_PATH, FANIN_ENV_PATH


ROOT = Path(__file__).resolve().parents[2]
_CHUNK_KEY = "JASPER_CAMILLA_CHUNKSIZE"


def test_plan_uses_dac_profile_floor_as_intended_source():
    plan = build_audio_runtime_plan(
        profile_id=APPLE_USB_C_DONGLE_ID,
        route_mode="solo",
        outputd_env={"JASPER_OUTPUTD_DAC_BUFFER_FRAMES": "256"},
    )

    assert plan.setting("JASPER_OUTPUTD_DAC_BUFFER_FRAMES").value == 256
    assert plan.setting(OUTPUTD_DAC_BUFFER_KEY).source_kind == "device_profile"
    assert plan.warnings == ()


_PACKAGED = ("packaged_default", "packaged systemd/Camilla default")
_FLOOR = ("device_profile", f"DacProfile:{APPLE_USB_C_DONGLE_ID}")
_FANIN_PACKAGED = ("packaged_default", "packaged fan-in default")
_OPERATOR = ("operator_env", BASE_ENV_PATH)
_FANIN_ENV = ("generated_env", FANIN_ENV_PATH)
_OVERRIDE = ("lab_override", DEFAULT_AUDIO_RUNTIME_OVERRIDES_PATH)


@pytest.mark.parametrize(
    ("key", "override", "operator", "generated", "value", "origin", "warnings"),
    [
        # outputd's keys: override, operator, profile floor, default. The generated
        # value is only compared with the answer.
        (OUTPUTD_DAC_BUFFER_KEY, "384", "512", "256", 384, _OVERRIDE, 2),
        (OUTPUTD_DAC_BUFFER_KEY, "384", None, None, 384, _OVERRIDE, 0),
        (OUTPUTD_DAC_BUFFER_KEY, "bad", "512", None, 512, _OPERATOR, 2),
        (OUTPUTD_DAC_BUFFER_KEY, None, "512", None, 512, _OPERATOR, 0),
        (OUTPUTD_DAC_BUFFER_KEY, None, "512", "256", 512, _OPERATOR, 1),
        (OUTPUTD_DAC_BUFFER_KEY, None, "0", "256", 256, _FLOOR, 2),
        (OUTPUTD_DAC_BUFFER_KEY, None, None, "256", 256, _FLOOR, 0),
        (OUTPUTD_DAC_BUFFER_KEY, None, None, "3072", 256, _FLOOR, 1),
        (OUTPUTD_DAC_BUFFER_KEY, None, None, None, 256, _FLOOR, 1),
        (_CHUNK_KEY, None, None, "1024", 1024, _PACKAGED, 0),
        (_CHUNK_KEY, None, None, "512", 1024, _PACKAGED, 1),
        (_CHUNK_KEY, None, None, None, 1024, _PACKAGED, 0),
        # fan-in's keys: fan-in loads fanin.env after jasper.env.
        (FANIN_INPUT_BUFFER_KEY, None, "8192", None, 8192, _OPERATOR, 0),
        (FANIN_INPUT_BUFFER_KEY, None, "8192", "6144", 6144, _FANIN_ENV, 1),
        (FANIN_INPUT_BUFFER_KEY, None, "8192", "bad", 8192, _OPERATOR, 2),
        # Fan-in raises a value that cannot hold one of its stalls.
        (FANIN_INPUT_BUFFER_KEY, None, "1024", None, 3584, _OPERATOR, 0),
        (FANIN_INPUT_BUFFER_KEY, None, None, None, 4096, _FANIN_PACKAGED, 0),
        # No daemon reads an override of a fan-in key, so the plan shows none.
        (FANIN_INPUT_BUFFER_KEY, "8192", None, None, 4096, _FANIN_PACKAGED, 0),
        # The period has the bounds of the Rust daemon.
        (FANIN_USB_DIRECT_PERIOD_KEY, None, None, "31", 256, _FANIN_PACKAGED, 1),
        (FANIN_USB_DIRECT_PERIOD_KEY, None, None, "32", 32, _FANIN_ENV, 0),
        (FANIN_USB_DIRECT_PERIOD_KEY, None, None, "1024", 1024, _FANIN_ENV, 0),
        (FANIN_USB_DIRECT_PERIOD_KEY, None, None, "1025", 256, _FANIN_PACKAGED, 1),
    ],
)
def test_a_setting_takes_its_first_valid_layer(
    key, override, operator, generated, value, origin, warnings
):
    def layer(raw):
        return {} if raw is None else {key: raw}

    outputd_key = key in OUTPUTD_LATENCY_KEYS
    plan = build_audio_runtime_plan(
        base_env={AUDIO_ROUTE_PROFILE_KEY: ROUTE_USB_LOW_LATENCY_48K, **layer(operator)},
        outputd_env=layer(generated) if outputd_key else {},
        fanin_env={} if outputd_key else layer(generated),
        overrides=layer(override),
        profile_id=APPLE_USB_C_DONGLE_ID,
        route_mode="solo",
    )

    setting = plan.setting(key)
    assert (setting.value, (setting.source_kind, setting.source)) == (value, origin)
    # `jasper-audio-config explain` prints what each layer holds.
    assert (
        setting.override_value, setting.operator_value, setting.generated_value
    ) == (override if origin == _OVERRIDE else None, operator, generated)
    assert len(setting.warnings) == warnings
    assert set(setting.warnings) <= set(plan.warnings)


def test_python_outputd_buffer_contract_matches_rust_validator():
    """Pins the Python-side error message and multiplier the doctor/CLI show
    the operator; Rust's own `validate_buffer` is pinned by its own test
    suite, not scraped here (issue #3461)."""
    assert OUTPUTD_MIN_BUFFER_PERIOD_MULTIPLIER == 2
    expected = (
        "JASPER_OUTPUTD_DAC_BUFFER_FRAMES=128 must be >= "
        "2 x RING_SLOT_FRAMES=128 (minimum ALSA jitter margin)"
    )
    assert outputd_dac_buffer_pair_error(dac_buffer_frames=128) == expected
    assert (
        outputd_env_buffer_pair_error(
            base_env={}, outputd_env={OUTPUTD_DAC_BUFFER_KEY: "128"}
        )
        == expected
    )
    assert outputd_dac_buffer_pair_error(dac_buffer_frames=256) is None


def test_packaged_outputd_buffer_default_satisfies_the_rule():
    assert (
        outputd_dac_buffer_pair_error(
            dac_buffer_frames=DEFAULT_OUTPUTD_DAC_BUFFER_FRAMES
        )
        is None
    )
    assert outputd_env_buffer_pair_error(base_env={}, outputd_env={}) is None


def _override(
    value: str, *, reason: str = "r", created_at: str = ""
) -> RuntimeOverrideEntry:
    return RuntimeOverrideEntry(
        key=OUTPUTD_DAC_BUFFER_KEY,
        value=value,
        reason=reason,
        created_at=created_at,
    )


_BASE_LABEL = "/etc/jasper/jasper.env"


_OUTPUTD_LABEL = "/var/lib/jasper/outputd.env"


def test_buffer_pair_refusal_names_the_layer_that_holds_the_losing_value():
    """The Rust mirror names the keys; an operator needs the FILE."""

    operator = outputd_env_buffer_pair_error(
        base_env={OUTPUTD_DAC_BUFFER_KEY: "200"},
        outputd_env={},
        base_label=_BASE_LABEL,
        outputd_label=_OUTPUTD_LABEL,
    )
    assert operator is not None
    assert f"{OUTPUTD_DAC_BUFFER_KEY}=200 comes from {_BASE_LABEL}" in operator

    generated = outputd_env_buffer_pair_error(
        base_env={},
        outputd_env={OUTPUTD_DAC_BUFFER_KEY: "200"},
        base_label=_BASE_LABEL,
        outputd_label=_OUTPUTD_LABEL,
    )
    assert generated is not None
    assert f"{OUTPUTD_DAC_BUFFER_KEY}=200 comes from {_OUTPUTD_LABEL}" in generated


def test_buffer_pair_refusal_is_the_bare_rust_mirror_without_labels():
    """Unlabelled callers keep the byte-identical daemon message."""

    assert outputd_env_buffer_pair_error(
        base_env={},
        outputd_env={OUTPUTD_DAC_BUFFER_KEY: "200"},
    ) == outputd_dac_buffer_pair_error(dac_buffer_frames=200)
    # One label is not enough: a half-labelled provenance would name one layer
    # and guess the other.
    assert ";" not in (
        outputd_env_buffer_pair_error(
            base_env={},
            outputd_env={OUTPUTD_DAC_BUFFER_KEY: "200"},
            outputd_label=_OUTPUTD_LABEL,
        )
        or ""
    )


def test_buffer_pair_refusal_quotes_the_override_store_that_wrote_the_line():
    """jts.local's live #2489 shape: the store, not a hand-edited file."""

    detail = outputd_env_buffer_pair_error(
        base_env={},
        outputd_env={OUTPUTD_DAC_BUFFER_KEY: "200"},
        base_label=_BASE_LABEL,
        outputd_label=_OUTPUTD_LABEL,
        override_entries={
            OUTPUTD_DAC_BUFFER_KEY: _override(
                "200",
                reason="latency-tuning-outputd-dac-buffer-200-verified-floor",
                created_at="2026-07-02T00:00:00Z",
            )
        },
    )
    assert detail is not None
    assert "written there from the override store" in detail
    assert DEFAULT_AUDIO_RUNTIME_OVERRIDES_PATH in detail
    assert "created_at=2026-07-02T00:00:00Z" in detail
    # The store path named must be the one the caller READ, not the production
    # constant — naming a file that was never consulted is the wrong-origin
    # failure this provenance exists to prevent.
    relocated = outputd_env_buffer_pair_error(
        base_env={},
        outputd_env={OUTPUTD_DAC_BUFFER_KEY: "200"},
        base_label=_BASE_LABEL,
        outputd_label=_OUTPUTD_LABEL,
        override_entries={OUTPUTD_DAC_BUFFER_KEY: _override("200")},
        override_label="/run/test/overrides.json",
    )
    assert relocated is not None
    assert "/run/test/overrides.json" in relocated
    assert DEFAULT_AUDIO_RUNTIME_OVERRIDES_PATH not in relocated
    assert "reason=latency-tuning-outputd-dac-buffer-200-verified-floor" in detail
    # The remediation must be runnable AS PRINTED — the actual key, never a
    # `<key>` placeholder the operator has to translate.
    assert f"jasper-audio-config overrides-clear {OUTPUTD_DAC_BUFFER_KEY}" in detail
    assert "<key>" not in detail


@pytest.mark.parametrize(
    "why, base_env, outputd_env, entry",
    [
        pytest.param(
            "the store disagrees with the value on disk",
            {},
            {OUTPUTD_DAC_BUFFER_KEY: "200"},
            _override("240"),
            id="store-value-mismatch",
        ),
        pytest.param(
            "jasper.env owns the line, not the store",
            {OUTPUTD_DAC_BUFFER_KEY: "200"},
            {},
            _override("200"),
            id="operator-layer-owns-it",
        ),
    ],
)
def test_buffer_pair_refusal_does_not_misattribute_to_the_override_store(
    why: str,
    base_env: dict[str, str],
    outputd_env: dict[str, str],
    entry: RuntimeOverrideEntry,
):
    """A wrong origin is worse than a missing one — it sends the fix elsewhere."""

    detail = outputd_env_buffer_pair_error(
        base_env=base_env,
        outputd_env=outputd_env,
        base_label=_BASE_LABEL,
        outputd_label=_OUTPUTD_LABEL,
        override_entries={OUTPUTD_DAC_BUFFER_KEY: entry},
    )
    assert detail is not None, why
    assert "override store" not in detail, why
    assert "overrides-clear" not in detail, why


def test_packaged_outputd_default_matches_the_rust_daemon():
    """The outputd DAC-buffer default has ONE owner: the daemon that runs it."""
    config_rs = (ROOT / "rust" / "jasper-outputd" / "src" / "config.rs").read_text(
        encoding="utf-8"
    )

    def _rust_const(name: str) -> int:
        match = re.search(rf"pub const {name}: u32 = ([\d_]+);", config_rs)
        assert match is not None, name
        return int(match.group(1).replace("_", ""))

    assert _rust_const("DEFAULT_DAC_BUFFER_FRAMES") == DEFAULT_OUTPUTD_DAC_BUFFER_FRAMES
    # ...and the daemon really does resolve the key against it, so an absent
    # key lands on the default rather than on a hard failure.
    assert re.search(
        r'env_u32_positive_or_bail\(\s*"JASPER_OUTPUTD_DAC_BUFFER_FRAMES",'
        r"\s*DEFAULT_DAC_BUFFER_FRAMES,?\s*\)",
        config_rs,
    )
