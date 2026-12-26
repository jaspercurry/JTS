# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared root, skip gate and sweep anchors for the cdhorn capture corpus."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np
import pytest


# Resolved repo-root-relative by default so a normal clone needs no setup; a
# *worktree* checkout has no captures/ of its own and points at the main
# checkout's copy with ``JTS_FLAT_LIN_CORPUS=<dir>``. No absolute path is
# committed — one machine's home directory is not a contract, and a stale one
# skips silently instead of failing.
_CDHORN_ENV = os.environ.get("JTS_FLAT_LIN_CORPUS", "").strip()
CDHORN_ROOT = (
    Path(_CDHORN_ENV)
    if _CDHORN_ENV
    else Path(__file__).resolve().parents[1]
    / "captures"
    / "flat-linearization-20260725"
    / "cdhorn-live-session"
)
CDHORN_CALIBRATION = CDHORN_ROOT.parent / "umik2-cal" / "umik2-000000000001.txt"

requires_cdhorn = pytest.mark.skipif(
    not CDHORN_ROOT.is_dir(),
    reason=(
        f"laptop-durable capture corpus absent: {CDHORN_ROOT} "
        "(set JTS_FLAT_LIN_CORPUS to point at it)"
    ),
)

# DELIBERATELY "correction", which is NOT what that file is.
#
# CDHORN_CALIBRATION resolves to umik2-000000000001.txt, which is
# byte-identical to the raw miniDSP 0-degree file, i.e. the MIC'S RESPONSE, and
# the product negates it (jasper.audio_measurement.mic.calibration.SUPPORTED_MODELS,
# fixed 2026-07-27). The 2026-07-24/25 analyses were performed on the parser's
# "correction" default, so every pinned number downstream of this module is
# that analysis -- including PR-L3's L3_RUN5_* pins in
# tests/audio_measurement/test_audio_measurement_program_analysis.py. The re-baseline is tracked
# as jaspercurry/JTS#1774. Named here, once, so flipping it later is one edit
# and so no call site inherits a convention silently.
CORPUS_CALIBRATION_SIGN_CONVENTION = "correction"


def _offset_of(captured: np.ndarray, reference: np.ndarray) -> int:
    n_fft = 1 << (captured.size + reference.size - 1).bit_length()
    cross = np.fft.rfft(captured, n_fft) * np.conj(np.fft.rfft(reference, n_fft))
    window = max(1, captured.size - reference.size // 2)
    return int(np.argmax(np.abs(np.fft.irfft(cross, n_fft)[:window])))


def sweep_anchor(captured: np.ndarray, segment: Any) -> int:
    """Where ``segment``'s own stimulus sits inside an archived capture.
    See ADR-0417.
    """
    from jasper.audio_measurement.stimulus.program import segment_stimulus

    stimulus = np.asarray(segment_stimulus(segment), dtype=np.float64)
    return _offset_of(captured, stimulus)


def sweep_anchored_global_offset(captured: np.ndarray, segment: Any) -> int:
    """A PROGRAM-GLOBAL offset for an archived capture, derived from one
    sweep's own registration — what a whole-program analysis needs when the
    composer has moved on.
    """
    return sweep_anchor(captured, segment) - segment.start_sample


