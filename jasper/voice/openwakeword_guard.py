# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The single owner of JTS's openWakeWord import guard.

openWakeWord's ``__init__.py`` unconditionally imports its
``custom_verifier_model`` submodule, which imports scikit-learn. JTS does not
install scikit-learn (about 35 MB on disk, 78 MiB of RSS per process), so
without this guard ``import openwakeword`` fails.

A stub in ``sys.modules`` makes Python treat that submodule as already loaded.
It breaks only openWakeWord's speaker-verification training
(``train_custom_verifier``), which JTS does not use.

openWakeWord also loads ONNX Runtime, whose official builds send usage events
to Microsoft unless ``ORT_DISABLE_TELEMETRY`` is set before it initializes, so
the guard sets that too.

**Call** ``ensure_openwakeword_import_safe()`` **immediately before every**
``import openwakeword`` **in the same function, every time**, because any of
several processes may reach openWakeWord first. ``tests/repo/test_lazy_imports.py``
probes each import site under ``jasper/``.
"""
from __future__ import annotations

import os
import sys
import types

__all__ = ["ensure_openwakeword_import_safe"]

_VERIFIER_MODULE = "openwakeword.custom_verifier_model"


def ensure_openwakeword_import_safe() -> None:
    """Idempotent and cheap."""
    os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
    stub = types.ModuleType(_VERIFIER_MODULE)
    # setattr because mypy rejects attribute assignment on a fresh ModuleType.
    # openwakeword's __init__ imports train_custom_verifier, so the stub must
    # carry it.
    setattr(stub, "train_custom_verifier", None)
    sys.modules.setdefault(_VERIFIER_MODULE, stub)
