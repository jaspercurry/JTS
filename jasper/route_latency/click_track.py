# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The latency marker click `scripts/jasper-pipe-probe gen-click` writes.

A click is a short raised-cosine-windowed tone burst, not a full-scale
impulse: a single non-zero sample carries too little energy to cross a sane
detector threshold after the route's losses, and full-scale square clicks
risk driver/DAC strain. The default amplitude stays a modest -12 dBFS.
"""
from __future__ import annotations

import math

SAMPLE_RATE_HZ = 48_000

CLICK_TONE_HZ = 2_000.0
CLICK_DURATION_MS = 5.0
DEFAULT_AMPLITUDE_DBFS = -12.0


def click_samples(amplitude_dbfs: float = DEFAULT_AMPLITUDE_DBFS) -> list[int]:
    """One raised-cosine-windowed tone burst as int16 samples (mono)."""

    amplitude_lin = 10.0 ** (amplitude_dbfs / 20.0)
    peak = amplitude_lin * 32767.0
    n = round(CLICK_DURATION_MS / 1000.0 * SAMPLE_RATE_HZ)
    samples: list[int] = []
    for i in range(n):
        t = i / SAMPLE_RATE_HZ
        window = 0.5 - 0.5 * math.cos(2.0 * math.pi * i / max(1, n - 1))
        value = peak * window * math.sin(2.0 * math.pi * CLICK_TONE_HZ * t)
        samples.append(max(-32768, min(32767, round(value))))
    return samples
