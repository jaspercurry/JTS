# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import importlib.util
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from scripts._wake_audio_metrics import rms_amplitude


_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = _ROOT / "scripts"


def _load_script(filename: str):
    name = f"da0224_{filename.removesuffix('.py').lstrip('_')}"
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_rms_amplitude_empty_is_zero() -> None:
    assert rms_amplitude(np.array([], dtype=np.int16)) == 0.0


@pytest.mark.parametrize(
    "samples",
    (
        np.array([3, 4], dtype=np.int16),
        np.array([-32768, 32767], dtype=np.int16),
        np.array([-(2**31), 2**31 - 1], dtype=np.int32),
        np.array([0.25, -0.5, 1.0], dtype=np.float32),
    ),
)
def test_rms_amplitude_matches_float64_reference_without_integer_overflow(
    samples: np.ndarray,
) -> None:
    expected = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))
    actual = rms_amplitude(samples)

    assert actual == expected
    assert math.isfinite(actual)


def test_rms_amplitude_preserves_nonfinite_propagation() -> None:
    assert math.isnan(rms_amplitude(np.array([1.0, np.nan])))
    assert math.isinf(rms_amplitude(np.array([1.0, np.inf])))


def test_identical_rms_consumers_alias_the_shared_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A prior standalone-script test may leave scripts/ itself on sys.path.
    # Import order must still select the canonical package module rather than
    # creating a second top-level _wake_audio_metrics module/function object.
    monkeypatch.syspath_prepend(str(_SCRIPTS))
    consumers = (
        ("_audit_wake_events.py", "rms"),
        ("_offline_wake_count.py", "_rms"),
    )
    for filename, attribute in consumers:
        module = _load_script(filename)
        assert getattr(module, attribute) is rms_amplitude


def test_offline_counter_runs_standalone_with_staged_sibling(tmp_path: Path) -> None:
    counter = tmp_path / "_offline_wake_count.py"
    helper = tmp_path / "_wake_audio_metrics.py"
    shutil.copy2(_SCRIPTS / counter.name, counter)
    shutil.copy2(_SCRIPTS / helper.name, helper)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)

    result = subprocess.run(
        [sys.executable, str(counter), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Run openWakeWord" in result.stdout
