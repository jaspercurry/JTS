# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``AudioCueManager``: the daemon's one object for playing and refreshing cues.

Cues play through ``TtsPlayout``, so they get the same volume and ducking as
assistant audio. ``regenerate`` is sync (blocking TTS HTTP); async callers wrap
it in ``asyncio.to_thread``. Every public method logs and swallows IO and
network errors: a raise into the failure handler that called ``play()`` would
silence the very failure the cue reports.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import wave
from collections.abc import Awaitable, Callable
from typing import Any

from jasper.voice.assistant_loudness import AssistantLoudnessProfile, measure_pcm_24k_mono
from jasper.platform.json_fields import age_seconds
from jasper.platform.log_event import log_event
from jasper.platform.owned_task import await_cleanup_owned
from .generator import (
    CHIME_MODEL,
    backend_model,
    cue_hash,
    cue_path,
    dynamic_text_path,
    prune_retired,
    prune_stale,
    render_template,
    write_cue,
    write_dynamic_text,
)
from .registry import CUES, CueDef, find as find_cue

logger = logging.getLogger(__name__)

_CUE_AUDIO_PROFILE_PROVIDER = "jts"
_CUE_AUDIO_PROFILE_UPDATED_AT = "static"

# Cue-delivery outcomes (closed set) — the terminal result of one play()/
# speak_text() attempt, tracked by _record() for /state and jasper-doctor.
OUTCOME_DELIVERED = "delivered"  # PCM written to the playout AND its computed
# drain deadline elapsed — NOT a confirmation the cue was actually heard.
OUTCOME_FALLBACK = "fallback"
OUTCOME_STALE = "stale"
OUTCOME_SKIPPED = "skipped"
OUTCOME_FAILED = "failed"
_OUTCOMES = (
    OUTCOME_DELIVERED, OUTCOME_FALLBACK, OUTCOME_STALE, OUTCOME_SKIPPED,
    OUTCOME_FAILED,
)

# Reasons (closed set), paired with an outcome by _record().
REASON_OK = "ok"  # delivered / fallback / stale
REASON_UNKNOWN_SLUG = "unknown_slug"
REASON_NO_PLAYOUT = "no_playout"
REASON_NO_CACHE = "no_cache"
REASON_READ_ERROR = "read_error"
REASON_WRITE_ERROR = "write_error"
REASON_NO_BACKEND = "no_backend"
REASON_SYNTHESIS_ERROR = "synthesis_error"
REASON_STALE_TEXT = "stale_text"
REASON_CANCELLED = "cancelled"
REASON_ERROR = "error"
# Refusals raised by the daemon's own output gates, recorded through
# `note_skipped` because the attempt never reaches play()/speak_text().
REASON_OUTPUT_ACTIVE = "output_active"
REASON_BUSY = "busy"

# `_record()`'s slug for dynamic speech (speak_text) — never the spoken text.
_DYNAMIC_TEXT_SLUG = "text"


def _preview(text: str, limit: int = 40) -> str:
    """Log-safe: persistent INFO logs must not carry full (possibly personal)
    text."""
    text = text or ""
    return repr(text if len(text) <= limit else text[:limit] + "…")


async def wait_tts_drained_owned(tts: Any) -> None:
    """Wait through the physical tail and defer repeated cancellation.

    A cancelled coroutine cannot revoke worker-thread socket writes, so the
    caller keeps duck/output ownership until the real drain finishes, then
    receives cancellation.
    """

    await await_cleanup_owned(tts.wait_drained(), task_name="tts-physical-drain")


def _profile_token(value: str, fallback: str) -> str:
    token = "".join(ch if ch.isascii() and not ch.isspace() else "_" for ch in value)
    token = token.strip("_")
    return token or fallback


def _cue_source_profile(
    *,
    model: str,
    voice: str,
    pcm: bytes,
    fallback_source_lufs: float = -24.0,
    fallback_peak_dbfs: float = -6.0,
) -> AssistantLoudnessProfile:
    """What loudness/peak this exact WAV starts with. The final gain decision
    belongs to fan-in/outputd."""
    model = _profile_token(model, "cue")
    voice = _profile_token(voice, "voice")
    try:
        measurement = measure_pcm_24k_mono(pcm)
        source_lufs = measurement.source_lufs
        source_peak_dbfs = measurement.source_peak_dbfs
        confidence = 1.0
    except (ImportError, RuntimeError, ValueError) as e:
        log_event(
            logger,
            "cue.source_profile",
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
        provider=_CUE_AUDIO_PROFILE_PROVIDER,
        model=model,
        voice=voice,
        source_lufs=round(float(source_lufs), 2),
        source_peak_dbfs=round(float(source_peak_dbfs), 2),
        confidence=confidence,
        updated_at=_CUE_AUDIO_PROFILE_UPDATED_AT,
        method="cue_wav",
    )


class AudioCueManager:
    def __init__(
        self,
        sounds_dir: str,
        hostname: str,
        voice: str,
        backend: Any | None = None,
        tts_playout: Any | None = None,
    ):
        self._sounds_dir = sounds_dir
        self._hostname = hostname
        self._voice = voice
        self._backend = backend
        # The backend's actual synthesis model, so a JASPER_GEMINI_TTS_MODEL
        # flip invalidates baked WAVs. With backend None, `play()`'s
        # any-cached-version fallback keeps cues audible.
        self._model = backend_model(backend)
        self._tts = tts_playout
        self._outcome_counts: dict[str, int] = {outcome: 0 for outcome in _OUTCOMES}
        self._last_outcome: dict[str, Any] | None = None

    def attach_tts(self, tts_playout: Any) -> None:
        """The manager is built before the daemon's TtsPlayout is open."""
        self._tts = tts_playout

    def _record(self, outcome: str, reason: str, slug: str) -> None:
        """`slug` is the registry slug, or `_DYNAMIC_TEXT_SLUG` for dynamic
        speech, never the spoken text itself."""
        self._outcome_counts[outcome] += 1
        self._last_outcome = {
            "outcome": outcome, "reason": reason, "slug": slug, "at": time.time(),
        }

    def note_skipped(self, reason: str, slug: str) -> None:
        """Record a cue the CALLER refused to hand over (an output gate that
        would not admit it)."""
        self._record(OUTCOME_SKIPPED, reason, slug)

    def snapshot(self) -> dict[str, Any]:
        """For /state and jasper-doctor. Never the spoken text."""
        last = None
        if self._last_outcome is not None:
            last = {
                "outcome": self._last_outcome["outcome"],
                "reason": self._last_outcome["reason"],
                "slug": self._last_outcome["slug"],
                "age_seconds": age_seconds(self._last_outcome["at"]),
            }
        return {"counts": dict(self._outcome_counts), "last": last}

    def expected_path(self, cue: CueDef) -> str:
        return cue_path(
            self._sounds_dir, cue, self._hostname, self._voice, self._model,
        )

    def is_cached(self, cue: CueDef) -> bool:
        return os.path.isfile(self.expected_path(cue))

    def status(self) -> list[dict]:
        """For ``jasper-cues list``."""
        out = []
        for cue in CUES:
            out.append({
                "slug": cue.slug,
                "rendered_text": render_template(cue, self._hostname),
                "expected_filename": os.path.basename(self.expected_path(cue)),
                "cached": self.is_cached(cue),
                "description": cue.description,
            })
        return out

    def regenerate(
        self, slug: str | None = None, force: bool = False,
    ) -> list[str]:
        """Synthesise missing cues (or just `slug`) and return the slugs newly
        written. Raises ValueError on an unknown slug and RuntimeError with no
        TTS backend.

        A cue that exhausts its retries is logged and skipped: Gemini TTS
        failures are often text-specific, so one bad cue must not leave the
        healthy ones uncached.

        A chime-backed manager only ever fills a hole: it writes a slug that
        has NO cached WAV at any hash and never prunes, and `force` does not
        change that. Otherwise a transient loss of the provider's key (secrets
        unreadable without sudo) would replace every spoken cue with a chime
        (issue #4814)."""
        if self._backend is None:
            raise RuntimeError(
                "AudioCueManager has no TTS backend — can't regenerate. "
                "Construct with a backend (or use a fake one in tests)."
            )
        if slug is not None:
            cue = find_cue(slug)
            if cue is None:
                raise ValueError(f"unknown cue slug: {slug!r}")
            cues: tuple[CueDef, ...] = (cue,)
        else:
            cues = CUES

        is_chime = self._model == CHIME_MODEL
        written: list[str] = []
        failed: list[str] = []
        for cue in cues:
            if is_chime:
                if self.find_any_cached(cue) is not None:
                    logger.debug(
                        "cue %s already has a WAV; chime backend fills "
                        "holes only, skipping", cue.slug,
                    )
                    continue
            elif not force and self.is_cached(cue):
                logger.debug("cue %s already cached, skipping", cue.slug)
                continue
            try:
                write_cue(
                    cue, self._hostname, self._voice,
                    self._sounds_dir, self._backend,
                )
                if not is_chime:
                    prune_stale(
                        self._sounds_dir, cue,
                        cue_hash(cue, self._hostname, self._voice, self._model),
                    )
            except Exception as e:  # noqa: BLE001
                failed.append(cue.slug)
                log_event(
                    logger,
                    "cue.regenerate_failed",
                    result="skipped_cue",
                    slug=cue.slug,
                    exc_type=type(e).__name__,
                    err=str(e),
                    level=logging.WARNING,
                )
                continue
            written.append(cue.slug)
        if slug is None:
            prune_retired(self._sounds_dir, {c.slug for c in CUES})
        if failed:
            logger.warning(
                "cue regenerate: %d/%d cue(s) failed and were skipped "
                "(%s); siblings still generated. Stale/any-cached fallback "
                "keeps failed cues audible where a prior WAV exists.",
                len(failed), len(cues), ", ".join(failed),
            )
        return written

    async def play(self, slug: str) -> bool:
        """Never raises except on cancellation, so failure-path callers need no
        error handling. False on any error."""
        return await self._record_attempt(self._play_inner(slug, set()), slug)

    async def _record_attempt(
        self,
        attempt: Awaitable[tuple[str, str, str, bool]],
        slug: str,
    ) -> bool:
        """Write exactly one record for one attempt. Cancellation propagates
        (recorded as skipped); every other exception is swallowed."""
        try:
            outcome, reason, record_slug, ok = await attempt
        except asyncio.CancelledError:
            self._record(OUTCOME_SKIPPED, REASON_CANCELLED, slug)
            raise
        except Exception as e:  # noqa: BLE001
            self._record_unexpected(slug, e)
            return False
        self._record(outcome, reason, record_slug)
        return ok

    def _record_unexpected(self, slug: str, e: Exception) -> None:
        log_event(
            logger,
            "cue.unexpected_error",
            slug=slug,
            exc_type=type(e).__name__,
            err=str(e),
            level=logging.WARNING,
        )
        self._record(OUTCOME_FAILED, REASON_ERROR, slug)

    async def _play_inner(
        self, slug: str, seen: set[str],
    ) -> tuple[str, str, str, bool]:
        """One play attempt as (outcome, reason, recorded slug, ok). A failing
        fallback reports ITS slug: that is the cue whose regeneration would fix
        the silence. `seen` terminates a cyclic registry."""
        if slug in seen:
            logger.warning("cue play: fallback cycle at %r", slug)
            return OUTCOME_FAILED, REASON_NO_CACHE, slug, False
        seen.add(slug)
        cue = find_cue(slug)
        if cue is None:
            logger.warning("cue play: unknown slug %r", slug)
            return OUTCOME_FAILED, REASON_UNKNOWN_SLUG, slug, False
        if self._tts is None:
            logger.warning("cue play: no TtsPlayout configured (slug=%s)", slug)
            return OUTCOME_FAILED, REASON_NO_PLAYOUT, slug, False

        # Without the current-hash file, play ANY cached version of the slug:
        # stale audio beats silent failure.
        path = self.expected_path(cue)
        stale_used = False
        if not os.path.isfile(path):
            stale = self.find_any_cached(cue)
            if stale is None and cue.fallback is not None:
                log_event(
                    logger, "cue.play_fallback", slug=slug, fallback=cue.fallback,
                )
                outcome, reason, record_slug, ok = await self._play_inner(
                    cue.fallback, seen,
                )
                if ok:
                    return OUTCOME_FALLBACK, REASON_OK, slug, True
                return outcome, reason, record_slug, False
            if stale is None:
                logger.warning(
                    "cue play: no cached file for %s and no stale "
                    "fallback; user gets silence. Run "
                    "`jasper-cues regenerate` to fix.", slug,
                )
                return OUTCOME_FAILED, REASON_NO_CACHE, slug, False
            logger.info(
                "cue play: expected file missing, using stale %s",
                os.path.basename(stale),
            )
            path = stale
            stale_used = True

        try:
            pcm, audio_duration_sec = self._read_wav_pcm(path)
        except (OSError, wave.Error) as e:
            logger.warning("cue play: could not read %s: %s", path, e)
            return OUTCOME_FAILED, REASON_READ_ERROR, slug, False

        try:
            await self._write_pcm(self._tts, pcm, model=f"cue-{cue.slug}")
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "cue play: TtsPlayout.write failed (slug=%s): %s", slug, e,
            )
            return OUTCOME_FAILED, REASON_WRITE_ERROR, slug, False
        finally:
            await wait_tts_drained_owned(self._tts)
        logger.info(
            "cue play: %s (%d bytes pcm, audio=%.1fs)",
            slug, len(pcm), audio_duration_sec,
        )
        return (
            OUTCOME_STALE if stale_used else OUTCOME_DELIVERED,
            REASON_OK, slug, True,
        )

    async def prerender_text(self, text: str) -> bool:
        """Synthesise + cache `text` without playing it, so a later
        `speak_text` has no synthesis latency (the timer fire path). Returns
        False on any failure; never raises."""
        if self._backend is None:
            return False
        path = dynamic_text_path(
            self._sounds_dir, text, self._voice, self._model,
        )
        if os.path.isfile(path):
            return True
        try:
            await asyncio.to_thread(
                write_dynamic_text,
                text, self._voice, self._sounds_dir, self._backend,
            )
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "cue prerender_text: synthesis failed (text=%s): %s",
                _preview(text), e,
            )
            return False

    async def speak_text(
        self,
        text: str,
        should_play: Callable[[], bool] | None = None,
    ) -> bool:
        """Synthesise arbitrary `text` and play it. Cached by (text, voice,
        model); the first synthesis takes ~1 s of network round-trip. Fails
        like `play()`.

        `should_play` is re-asked either side of synthesis: a caller whose
        output episode ended meanwhile must not be spoken.
        """
        return await self._record_attempt(
            self._speak_inner(text, should_play=should_play),
            _DYNAMIC_TEXT_SLUG,
        )

    async def _speak_inner(
        self,
        text: str,
        *,
        should_play: Callable[[], bool] | None,
    ) -> tuple[str, str, str, bool]:
        if self._tts is None:
            logger.warning("cue speak_text: no TtsPlayout configured")
            return OUTCOME_FAILED, REASON_NO_PLAYOUT, _DYNAMIC_TEXT_SLUG, False
        if self._backend is None:
            logger.warning("cue speak_text: no TTS backend configured")
            return OUTCOME_FAILED, REASON_NO_BACKEND, _DYNAMIC_TEXT_SLUG, False

        path = dynamic_text_path(
            self._sounds_dir, text, self._voice, self._model,
        )
        if should_play is not None and not should_play():
            logger.info("cue speak_text: skipped stale dynamic text")
            return OUTCOME_SKIPPED, REASON_STALE_TEXT, _DYNAMIC_TEXT_SLUG, False
        if not os.path.isfile(path):
            try:
                await asyncio.to_thread(
                    write_dynamic_text,
                    text, self._voice, self._sounds_dir, self._backend,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("cue speak_text: synthesis failed: %s", e)
                return (
                    OUTCOME_FAILED, REASON_SYNTHESIS_ERROR,
                    _DYNAMIC_TEXT_SLUG, False,
                )

        try:
            pcm, audio_duration_sec = self._read_wav_pcm(path)
        except (OSError, wave.Error) as e:
            logger.warning("cue speak_text: could not read %s: %s", path, e)
            return OUTCOME_FAILED, REASON_READ_ERROR, _DYNAMIC_TEXT_SLUG, False
        if should_play is not None and not should_play():
            logger.info("cue speak_text: skipped stale dynamic text")
            return OUTCOME_SKIPPED, REASON_STALE_TEXT, _DYNAMIC_TEXT_SLUG, False

        try:
            await self._write_pcm(self._tts, pcm, model="dynamic-text")
        except Exception as e:  # noqa: BLE001
            logger.warning("cue speak_text: TtsPlayout.write failed: %s", e)
            return OUTCOME_FAILED, REASON_WRITE_ERROR, _DYNAMIC_TEXT_SLUG, False
        finally:
            await wait_tts_drained_owned(self._tts)
        # Dynamic cue text (timer labels) can be personal and the journal is
        # persistent: full text only at DEBUG.
        logger.info(
            "cue speak_text: %s (%d chars, %d bytes pcm, audio=%.1fs)",
            _preview(text), len(text), len(pcm), audio_duration_sec,
        )
        logger.debug("cue speak_text full text: %r", text)
        return OUTCOME_DELIVERED, REASON_OK, _DYNAMIC_TEXT_SLUG, True

    async def _write_pcm(self, tts: Any, pcm: bytes, *, model: str) -> None:
        write_segment = getattr(tts, "write_segment", None)
        if callable(write_segment):
            if await write_segment(
                pcm,
                segment_kind="cue",
                source_profile=_cue_source_profile(
                    model=model, voice=self._voice, pcm=pcm,
                ),
            ) is False:
                raise OSError("cue output was not accepted")
        else:
            await tts.write(pcm)

    def find_any_cached(self, cue: CueDef) -> str | None:
        """A cached WAV for `cue`'s slug at any hash."""
        if not os.path.isdir(self._sounds_dir):
            return None
        prefix = f"{cue.slug}-"
        for entry in sorted(os.listdir(self._sounds_dir)):
            if entry.startswith(prefix) and entry.endswith(".wav"):
                return os.path.join(self._sounds_dir, entry)
        return None

    def _read_wav_pcm(self, path: str) -> "tuple[bytes, float]":
        """(PCM bytes, duration in seconds from the WAV header)."""
        with wave.open(path, "rb") as f:
            nframes = f.getnframes()
            rate = f.getframerate()
            pcm = f.readframes(nframes)
            duration_sec = nframes / float(rate) if rate else 0.0
        return pcm, duration_sec
