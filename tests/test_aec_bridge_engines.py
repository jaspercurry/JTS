# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pin for `jasper.aec.bridge_engines.select_engine`.

The engine a configuration selects, and the exact keyword arguments that
configuration hands the `jasper_aec3` binding, are what reaches WebRTC AEC3
on the wake path.
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

from jasper.aec import bridge_engines

V1_DEFAULTS = {
    "stream_delay_ms": 40,
    "enable_agc2": False,
    "ns_enabled": True,
    "ns_level": "low",
    "agc1_enabled": False,
    "agc1_target_dbfs": 9,
    "agc1_max_gain_db": 18,
}

V1_OVERRIDES = {
    "JASPER_AEC_NS_ENABLED": "0",
    "JASPER_AEC_NS_LEVEL": " HIGH ",
    "JASPER_AEC_AGC1_ENABLED": "enabled",
    "JASPER_AEC_AGC1_TARGET_DBFS": "6",
    "JASPER_AEC_AGC1_MAX_GAIN_DB": "24",
    "JASPER_AEC_AGC2": "on",
    "JASPER_AEC_STREAM_DELAY_MS": "80",
}

# name, overrides, label, env, expected kwargs.
CASES = [
    ("defaults", None, None, {}, V1_DEFAULTS),
    ("labelled", None, "corpus_usb", {}, V1_DEFAULTS),
    (
        "overrides",
        V1_OVERRIDES, "sweep_v1", {},
        V1_DEFAULTS | {
            "ns_enabled": False,
            "ns_level": "high",
            "agc1_enabled": True,
            "agc1_target_dbfs": 6,
            "agc1_max_gain_db": 24,
            "enable_agc2": True,
            "stream_delay_ms": 80,
        },
    ),
    (
        "env_without_overrides",
        None, None,
        {
            "JASPER_AEC_NS_LEVEL": "moderate",
            "JASPER_AEC_AGC1_TARGET_DBFS": "3",
            "JASPER_AEC_STREAM_DELAY_MS": "120",
        },
        V1_DEFAULTS | {
            "ns_level": "moderate",
            "agc1_target_dbfs": 3,
            "stream_delay_ms": 120,
        },
    ),
]


@pytest.mark.parametrize(
    "overrides,label,env,expected_kwargs",
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_select_engine_configuration_snapshot(
    monkeypatch,
    overrides,
    label,
    env,
    expected_kwargs,
):
    built: list[dict] = []

    class _FakeAec3:
        def __init__(self, **kwargs):
            built.append(kwargs)

    for key in [k for k in os.environ if k.startswith("JASPER_AEC")]:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setitem(sys.modules, "jasper_aec3", SimpleNamespace(Aec3=_FakeAec3))

    engine = bridge_engines.select_engine(overrides=overrides, label=label)

    assert isinstance(engine, bridge_engines.Aec3V1Engine)
    assert built == [expected_kwargs]
