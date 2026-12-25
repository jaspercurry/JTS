# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The single owner of JTS's openWakeWord import guard.

openWakeWord's ``__init__.py`` unconditionally imports its
``custom_verifier_model`` submodule, which imports scikit-learn (a real
dependency on the full profile, installed by
``deploy/lib/install/python-runtime.sh``). The import succeeds but costs about
78 MiB of RSS per process that touches openWakeWord (measured on Pi 5:
~129,000 KiB without the guard, ~49,000 KiB with it), a meaningful fraction of
a 1 GB Pi that jasper-voice holds for the life of the daemon.

Pre-populating ``sys.modules`` with a stub makes Python treat
``openwakeword.custom_verifier_model`` as already loaded. This breaks only
openWakeWord's speaker-verification training (``train_custom_verifier``), which
JTS does not use; custom wake-word ``.onnx`` models load through
``openwakeword.model`` and are unaffected.

openWakeWord also loads ONNX Runtime, whose official builds send usage events
to Microsoft unless ``ORT_DISABLE_TELEMETRY`` is set before it initializes, so
the guard sets that too.

**Call** ``ensure_openwakeword_import_safe()`` **immediately before every**
``import openwakeword`` **in the same function, every time.** Not once at some
module top: the guard must be in place in whichever process reaches
openWakeWord first (jasper-voice, jasper-doctor and the offline wake-training
tools each have their own entry point).
``tests/test_lazy_imports.py`` probes each import site under ``jasper/``.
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
# Marks a sys.modules entry as ours, so a late call can tell "the stub is
# already installed" (nothing to do) from "the real module is loaded"
# (we lost the race and sklearn is resident).
_STUB_MARKER = "_jasper_openwakeword_stub"


def ensure_openwakeword_import_safe() -> None:
    """Keep scikit-learn and ONNX Runtime telemetry out of this process's
    openWakeWord import.

    Idempotent and cheap. Call it before the first ``import
    openwakeword``; see the module docstring for what the stub costs
    openWakeWord (speaker-verification training only) and what it
    saves. Installation goes through ``sys.modules.setdefault``, so
    concurrent callers cannot clobber each other or a real module —
    the first entry wins and later stubs are discarded.

    If openWakeWord was already imported by the time this runs, the
    saving is gone and the call cannot recover it. That case logs
    ``event=openwakeword.guard_late`` at WARNING rather than returning
    a silent no-op — a silently-lost guard is exactly the failure this
    module exists to make impossible.
    """
    os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
    stub = types.ModuleType(_VERIFIER_MODULE)
    # Both attributes go on via setattr because mypy rejects attribute
    # assignment on a freshly-constructed ModuleType.
    #   train_custom_verifier — the name openwakeword's __init__ imports and
    #                           re-exports, so the stub must carry it.
    #   _STUB_MARKER          — lets this function tell our stub apart from the
    #                           real module.
    setattr(stub, "train_custom_verifier", None)
    setattr(stub, _STUB_MARKER, True)

    # setdefault, not a get-then-set pair: only setdefault is atomic, and it is
    # what decides correctness when two callers race. A check-then-assign can
    # see an empty slot, lose the race to a real openwakeword import, and then
    # overwrite the live module with this stub — replacing a real module *and*
    # skipping the warning below, which is precisely the silent guard loss this
    # module exists to prevent. Building a throwaway ModuleType on the common
    # repeat call is far cheaper than that failure.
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
