# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Synthesized interaction earcons (wake / end-of-turn / mute / unmute), not TTS cues.

Rendered once at startup to 24 kHz mono PCM. Envelopes start and end near
silence, so an earcon has no audible click. The sound designs port cuelume's
"chime" and "sparkle" (https://github.com/Danilaa1/cuelume, MIT; notice in
``jasper/voice/CUELUME_LICENSE`` and ``LICENSE-third-party.md``); this
Python is JTS's own Apache-2.0 code.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

from jasper.voice.assistant_loudness import (
    AssistantLoudnessProfile,
    measure_pcm_24k_mono,
)
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

# 24 kHz mono, the rate every supported voice provider streams. The SAMPLE WIDTH
# is the box's: int16 on a narrow wire, int32 at spine scale on a wide one.
_SR = 24000

# The narrow bake's full-scale constant times the exact 2^16 the Rust
# `widen_i16_to_i32` shifts by. Deliberately NOT `2**31 - 1`: that and
# `narrow_i32_to_i16_round` are inverses only on this grid, so another scale
# would no longer narrow back to the narrow bake.
_PCM32_FULL_SCALE = 32767 * 65536
_I32_MIN = -(2 ** 31)
_I32_MAX = 2 ** 31 - 1

# Final peak the rendered buffer is normalized to (~-6 dBFS). The loudness stage
# of the TTS IPC owner sets the level, so this only sets headroom.
_TARGET_PEAK = 0.5

# Raised-cosine fade to an exact zero at the very end, against a tail-truncation
# click.
_TAIL_FADE_SEC = 0.005


SYNTHETIC_AUDIO_PROFILE_PROVIDER = "jts"
SYNTHETIC_AUDIO_PROFILE_UPDATED_AT = "static"


def synthetic_audio_profile(
    *,
    model: str,
    voice: str,
    pcm: bytes,
    wide: bool = False,
    fallback_source_lufs: float = -24.0,
    fallback_peak_dbfs: float = -12.0,
) -> AssistantLoudnessProfile:
    """Source-loudness metadata for a cue or a generated earcon, which the
    active assistant voice profile would misdescribe. `wide` is the width `pcm` was
    baked at; the profile is identical for both.
    """
    try:
        measurement = measure_pcm_24k_mono(pcm, wide=wide)
        source_lufs = measurement.source_lufs
        source_peak_dbfs = measurement.source_peak_dbfs
        confidence = 1.0
    except Exception as e:  # noqa: BLE001
        log_event(
            logger,
            "audio.synthetic_profile",
            result="fallback",
            model=model,
            voice=voice,
            exc_type=type(e).__name__,
            err=str(e),
            level=logging.WARNING,
        )
        source_lufs = fallback_source_lufs
        source_peak_dbfs = fallback_peak_dbfs
        confidence = 0.0
    return AssistantLoudnessProfile(
        provider=SYNTHETIC_AUDIO_PROFILE_PROVIDER,
        model=model,
        voice=voice,
        source_lufs=round(float(source_lufs), 2),
        source_peak_dbfs=round(float(source_peak_dbfs), 2),
        confidence=confidence,
        updated_at=SYNTHETIC_AUDIO_PROFILE_UPDATED_AT,
        method="synthetic_generated",
    )


@dataclass(frozen=True)
class _ToneLayer:
    """One sine voice: an exponential attack->decay envelope, delayed by
    `offset` seconds relative to the recipe start."""
    frequency: float
    offset: float
    attack: float
    decay: float
    peak: float


@dataclass(frozen=True)
class _Shimmer:
    """A lowpass feedback-delay (echo) tail. Purely linear, so it survives peak
    normalization."""
    delay: float
    feedback: float
    wet: float
    lowpass: float


@dataclass(frozen=True)
class _Recipe:
    layers: tuple[_ToneLayer, ...]
    shimmer: _Shimmer | None = field(default=None)


# Ported from cuelume chime/sparkle.
#
# CHIME: a two-note bell. Wake is cuelume's chime verbatim, an ascending perfect
# fifth C6-G6. End-of-turn is a descending fifth one octave lower (G5-C5), so
# "closing" reads as both downward and lower.
_CHIME_SHIMMER = _Shimmer(delay=0.12, feedback=0.25, wet=0.18, lowpass=4000.0)
_CHIME_ASCENDING = _Recipe(
    layers=(
        _ToneLayer(1046.5, offset=0.0, attack=0.006, decay=0.22, peak=0.09),
        _ToneLayer(1568.0, offset=0.09, attack=0.006, decay=0.26, peak=0.08),
    ),
    shimmer=_CHIME_SHIMMER,
)
_CHIME_DESCENDING = _Recipe(
    layers=(
        _ToneLayer(783.99, offset=0.0, attack=0.006, decay=0.22, peak=0.09),
        _ToneLayer(523.25, offset=0.09, attack=0.006, decay=0.26, peak=0.08),
    ),
    shimmer=_CHIME_SHIMMER,
)

# Also the provider-free cue fallback of
# `jasper.voice.cues.generator.ChimeTTSGenerator` (issue #4814).
LISTENING_CHIRP_RECIPE = _CHIME_ASCENDING

# SPARKLE: a quick four-note arpeggio. Unmute is cuelume's sparkle verbatim,
# ascending A6-C#7-E7-A7. Mute is one octave lower, descending A6-E6-C#6-A5.
_SPARKLE_SHIMMER = _Shimmer(delay=0.07, feedback=0.35, wet=0.22, lowpass=6000.0)
_SPARKLE_ASCENDING = _Recipe(
    layers=(
        _ToneLayer(1760.0, offset=0.0, attack=0.003, decay=0.09, peak=0.045),
        _ToneLayer(2217.46, offset=0.045, attack=0.003, decay=0.09, peak=0.04),
        _ToneLayer(2637.02, offset=0.09, attack=0.003, decay=0.10, peak=0.038),
        _ToneLayer(3520.0, offset=0.135, attack=0.003, decay=0.12, peak=0.032),
    ),
    shimmer=_SPARKLE_SHIMMER,
)
_SPARKLE_DESCENDING = _Recipe(
    layers=(
        _ToneLayer(1760.0, offset=0.0, attack=0.003, decay=0.09, peak=0.045),
        _ToneLayer(1318.51, offset=0.045, attack=0.003, decay=0.09, peak=0.04),
        _ToneLayer(1108.73, offset=0.09, attack=0.003, decay=0.10, peak=0.038),
        _ToneLayer(880.0, offset=0.135, attack=0.003, decay=0.12, peak=0.032),
    ),
    shimmer=_SPARKLE_SHIMMER,
)


def _render_layers(layers: tuple[_ToneLayer, ...]) -> list[float]:
    """Every envelope starts and ends near silence and every sine begins at
    phase 0, so there is no click.
    """
    eps = 1e-4  # cuelume's exponentialRamp floor (~-80 dBFS)
    end_sample = 0
    for lay in layers:
        stop = int(round((lay.offset + lay.attack + lay.decay) * _SR))
        end_sample = max(end_sample, stop)
    buf = [0.0] * (end_sample + 1)
    for lay in layers:
        start = int(round(lay.offset * _SR))
        a = max(1, int(round(lay.attack * _SR)))
        d = max(1, int(round(lay.decay * _SR)))
        w = 2.0 * math.pi * lay.frequency / _SR
        up = (lay.peak / eps)
        down = (eps / lay.peak)
        for i in range(a + d):
            n = start + i
            if n >= len(buf):
                break
            if i < a:
                env = eps * (up ** (i / a))
            else:
                env = lay.peak * (down ** ((i - a) / d))
            buf[n] += math.sin(w * i) * env
    return buf


def _apply_shimmer(dry: list[float], sh: _Shimmer) -> list[float]:
    """The dry signal feeds a delay line that feeds back on itself through a
    one-pole lowpass; the echo is mixed in at `wet`."""
    n_dry = len(dry)
    delay = max(1, int(round(sh.delay * _SR)))
    if sh.feedback <= 0.0 or sh.wet <= 0.0:
        return list(dry)
    # Echoes until the feedback tail falls below ~-34 dB, capped at 0.25 s
    # so the cue rings out without dragging.
    n_echo = max(1, math.ceil(math.log(0.02) / math.log(sh.feedback)))
    tail = min(delay * (n_echo + 1), int(0.25 * _SR))
    total = n_dry + tail
    line = [0.0] * total  # signal circulating through the delay line
    out = [0.0] * total
    # One-pole lowpass pole for the feedback path: larger alpha = lower
    # cutoff. alpha = exp(-2*pi*fc/sr).
    alpha = math.exp(-2.0 * math.pi * sh.lowpass / _SR)
    lp = 0.0
    for n in range(total):
        d = dry[n] if n < n_dry else 0.0
        delayed = line[n - delay] if n >= delay else 0.0
        lp = (1.0 - alpha) * delayed + alpha * lp
        line[n] = d + sh.feedback * lp
        out[n] = d + sh.wet * (line[n] - d)
    return out


def _normalized(buf: list[float]):
    """Samples normalized to `_TARGET_PEAK` with the tail fade applied, in ±1.0
    units, so the narrow and wide bakes share ONE normalization and ONE fade.
    `test_earcons_wire_width.py` pins the narrow bake against a golden.
    """
    peak = max((abs(x) for x in buf), default=0.0)
    scale = (_TARGET_PEAK / peak) if peak > 0.0 else 0.0
    n = len(buf)
    fade = min(int(_TAIL_FADE_SEC * _SR), n)
    for i, x in enumerate(buf):
        v = x * scale
        if i >= n - fade:
            k = n - i  # fade..1
            v *= 0.5 * (1.0 - math.cos(math.pi * k / fade))
        yield v


def _to_pcm16(buf: list[float]) -> bytes:
    """Little-endian int16 for the narrow wire. `int(v * 32767.0)` truncates
    toward zero; keep it, because rounding would change the earcon on every
    narrow box."""
    out = bytearray(len(buf) * 2)
    for i, v in enumerate(_normalized(buf)):
        s = int(v * 32767.0)
        if s > 32767:
            s = 32767
        elif s < -32768:
            s = -32768
        out[2 * i] = s & 0xFF
        out[2 * i + 1] = (s >> 8) & 0xFF
    return bytes(out)


def _to_pcm32(buf: list[float]) -> bytes:
    """Little-endian int32 at the i32 spine scale for the wide wire: the same
    signal at the same level as the narrow bake (`_PCM32_FULL_SCALE`).
    Round-to-nearest saturating, no dither."""
    out = bytearray(len(buf) * 4)
    for i, v in enumerate(_normalized(buf)):
        s = round(v * _PCM32_FULL_SCALE)
        if s > _I32_MAX:
            s = _I32_MAX
        elif s < _I32_MIN:
            s = _I32_MIN
        out[4 * i:4 * i + 4] = (s & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(out)


def _bake(buf: list[float], *, wide: bool) -> bytes:
    return _to_pcm32(buf) if wide else _to_pcm16(buf)


def render_recipe(recipe: _Recipe, *, wide: bool = False) -> bytes:
    """Render one tone recipe to plain PCM."""
    buf = _render_layers(recipe.layers)
    if recipe.shimmer is not None:
        buf = _apply_shimmer(buf, recipe.shimmer)
    return _bake(buf, wide=wide)


def generate_mute_click(*, going_on: bool, wide: bool = False) -> bytes:
    """`going_on=True` (unmute) is the ascending arpeggio, `False` (mute) the
    descending one."""
    return render_recipe(
        _SPARKLE_ASCENDING if going_on else _SPARKLE_DESCENDING, wide=wide
    )


def generate_listening_chirp(*, going_on: bool, wide: bool = False) -> bytes:
    """`going_on=True` (wake) is the ascending fifth, `False` (end of turn) the
    descending one."""
    return render_recipe(
        _CHIME_ASCENDING if going_on else _CHIME_DESCENDING, wide=wide
    )
