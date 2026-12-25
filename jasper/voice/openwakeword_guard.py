# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The single owner of JTS's openWakeWord import guard.

openWakeWord's ``__init__.py`` unconditionally imports its
``custom_verifier_model`` submodule, which imports scikit-learn. That costs
about 78 MiB of RSS per process that touches openWakeWord (measured on Pi 5:
~129,000 KiB without the guard, ~49,000 KiB with it).

A stub in ``sys.modules`` makes Python treat that submodule as already loaded.
It breaks only openWakeWord's speaker-verification training
(``train_custom_verifier``), which JTS does not use.

openWakeWord also loads ONNX Runtime, whose official builds send usage events
to Microsoft unless ``ORT_DISABLE_TELEMETRY`` is set before it initializes, so
the guard sets that too.

**Call** ``ensure_openwakeword_import_safe()`` **immediately before every**
``import openwakeword`` **in the same function, every time**, because any of
several processes may reach openWakeWord first. ``tests/test_lazy_imports.py``
probes each import site under ``jasper/``.
"""
from __future__ import annotations

import logging
import os
import sys
import types

from jasper.platform.log_event import log_event

__all__ = ["ensure_openwakeword_import_safe"]

logger = logging.getLogger("jasper.openwakeword_guard")

_VERIFIER_MODULE = "openwakeword.custom_verifier_model"
# Tells our stub from the real module, which means that we lost the race and
# sklearn is resident.
_STUB_MARKER = "_jasper_openwakeword_stub"


def ensure_openwakeword_import_safe() -> None:
    """Idempotent and cheap.

    If openWakeWord was already imported, the saving is gone. That case logs
    ``event=openwakeword.guard_late`` at WARNING rather than failing silently.
    """
    os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
    stub = types.ModuleType(_VERIFIER_MODULE)
    # setattr because mypy rejects attribute assignment on a fresh ModuleType.
    # openwakeword's __init__ imports train_custom_verifier, so the stub must
    # carry it.
    setattr(stub, "train_custom_verifier", None)
    setattr(stub, _STUB_MARKER, True)

    # setdefault, not a get-then-set pair: only setdefault is atomic. A
    # check-then-assign could lose the race to a real openwakeword import and
    # overwrite the live module with this stub.
    installed = sys.modules.setdefault(_VERIFIER_MODULE, stub)
    if installed is not stub and not getattr(installed, _STUB_MARKER, False):
        log_event(
            logger,
            "openwakeword.guard_late",
            level=logging.WARNING,
            detail=(
                "openwakeword was imported before the guard ran; "
                "scikit-learn is already resident in this process"
            ),
        )
