# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import sys
import types
from collections.abc import Iterator

import pytest

from jasper.voice.openwakeword_guard import ensure_openwakeword_import_safe

_VERIFIER = "openwakeword.custom_verifier_model"


@pytest.fixture
def clean_verifier_slot() -> Iterator[None]:
    sentinel = object()
    previous = sys.modules.get(_VERIFIER, sentinel)
    sys.modules.pop(_VERIFIER, None)
    try:
        yield
    finally:
        sys.modules.pop(_VERIFIER, None)
        if previous is not sentinel:
            sys.modules[_VERIFIER] = previous  # type: ignore[assignment]


def test_guard_installs_stub_preserving_openwakeword_all(
    clean_verifier_slot: None,
) -> None:
    """openwakeword's __init__ does `from .custom_verifier_model import
    train_custom_verifier`, so the stub must carry that name or the import
    it is meant to make cheap fails outright."""
    ensure_openwakeword_import_safe()

    stub = sys.modules[_VERIFIER]
    assert isinstance(stub, types.ModuleType)
    assert hasattr(stub, "train_custom_verifier")
    assert stub.train_custom_verifier is None

    ensure_openwakeword_import_safe()
    assert sys.modules[_VERIFIER] is stub


def test_guard_turns_off_onnxruntime_telemetry(
    clean_verifier_slot: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ORT_DISABLE_TELEMETRY", raising=False)

    ensure_openwakeword_import_safe()

    assert os.environ["ORT_DISABLE_TELEMETRY"] == "1"
