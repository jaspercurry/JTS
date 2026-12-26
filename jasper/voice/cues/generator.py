# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""TTS generation and content-addressed caching for audio cues (24 kHz WAV).

The cache hash covers the template text, hostname, voice, audio format and the
backend's actual synthesis model, so a model change re-bakes every cue.
``ChimeTTSGenerator`` needs no provider, so a box with no voice provider still
has audible park cues (non-negotiable 6, issue #4814).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import wave
from dataclasses import dataclass
from io import BytesIO
from typing import Callable, Collection, Protocol

from jasper.platform.atomic_io import atomic_write_bytes
from ..earcons import LISTENING_CHIRP_RECIPE, render_recipe
from .registry import CueDef

logger = logging.getLogger(__name__)


# Bump GENERATOR_VERSION when a change of generation semantics should invalidate
# every cached file. A changed template, hostname, voice or model already
# changes the hash.
#
# WAV files stay at 24 kHz mono, the shape every provider streams. TtsPlayout
# assumes 24 kHz input and upsamples, so a 48 kHz file would play at half speed.
GENERATOR_VERSION = "3"

# These flow into the cache hash, so a provider switch re-bakes the cues.
# Not `gemini-2.5-flash-preview-tts`: ~60 % of its calls came back empty.
GEMINI_TTS_MODEL = "gemini-3.1-flash-tts-preview"
OPENAI_TTS_MODEL = "gpt-4o-mini-tts"
# xAI's TTS endpoint takes no model parameter; the voice_id selects everything.
# This identifier only feeds the cache hash.
GROK_TTS_MODEL = "grok-tts-1"

WAV_RATE = 24000
WAV_CHANNELS = 1
WAV_SAMPLE_WIDTH = 2       # 16-bit signed little-endian

# Some endpoints intermittently return HTTP 200 with no audio payload (Gemini's
# preview TTS is the worst: `FinishReason.OTHER` with `content=None`, even on
# innocuous text). The retries cost up to ~5-8 s on the unlucky paths;
# pre-rendering at set_timer time hides that for timers.
TTS_MAX_ATTEMPTS = 5
TTS_RETRY_BACKOFF_SEC = 0.4

# Filename prefix of `speak_text`'s cache — arbitrary text, not a cue.
_DYNAMIC_PREFIX = "dynamic"


def render_template(cue: CueDef, hostname: str) -> str:
    return cue.template.format(hostname=hostname)


def cue_hash(
    cue: CueDef, hostname: str, voice: str, model: str = GEMINI_TTS_MODEL,
) -> str:
    return dynamic_text_hash(render_template(cue, hostname), voice, model)


def cue_filename(
    cue: CueDef, hostname: str, voice: str, model: str = GEMINI_TTS_MODEL,
) -> str:
    return f"{cue.slug}-{cue_hash(cue, hostname, voice, model)}.wav"


def cue_path(
    sounds_dir: str, cue: CueDef, hostname: str, voice: str,
    model: str = GEMINI_TTS_MODEL,
) -> str:
    return os.path.join(sounds_dir, cue_filename(cue, hostname, voice, model))


def backend_model(backend: object | None) -> str:
    """The backend's actual synthesis model. The fallback serves a
    playback-only manager (backend=None) and minimal test fakes. The manager's
    read paths and `write_cue` must both derive the hash model here."""
    return getattr(backend, "model", None) or GEMINI_TTS_MODEL


def _write_wav_atomic(path: str, pcm_24k_bytes: bytes) -> None:
    buffer = BytesIO()
    with wave.open(buffer, "wb") as f:
        f.setnchannels(WAV_CHANNELS)
        f.setsampwidth(WAV_SAMPLE_WIDTH)
        f.setframerate(WAV_RATE)
        f.writeframes(pcm_24k_bytes)
    atomic_write_bytes(path, buffer.getvalue(), mode=None, group_from_parent=False)


@dataclass
class TTSResult:
    pcm_24k: bytes


class TTSBackend(Protocol):
    def synthesise(self, text: str) -> TTSResult: ...


class _RetryableTTSError(Exception):
    """The call returned with no audio. Only this is retried; other exceptions
    (HTTP 4xx, network unreachable) propagate."""


class _ProviderTTS:
    """Shared base for the provider TTS backends. Subclasses implement
    `_attempt` and raise `_RetryableTTSError` for a transient empty/invalid
    response; any other exception propagates immediately."""

    def __init__(
        self,
        api_key: str,
        voice: str,
        model: str,
        *,
        max_attempts: int = TTS_MAX_ATTEMPTS,
        retry_backoff_sec: float = TTS_RETRY_BACKOFF_SEC,
    ) -> None:
        if not api_key:
            raise ValueError(f"{type(self).__name__} requires an api_key")
        if not voice:
            raise ValueError(f"{type(self).__name__} requires a voice name")
        self._api_key = api_key
        self._voice = voice
        self._model = model
        self._max_attempts = max(1, int(max_attempts))
        self._retry_backoff_sec = max(0.0, float(retry_backoff_sec))

    @property
    def model(self) -> str:
        return self._model

    @property
    def _label(self) -> str:
        """E.g. GeminiTTSGenerator -> "Gemini"."""
        return type(self).__name__.removesuffix("TTSGenerator")

    def _attempt(self, text: str) -> TTSResult:
        raise NotImplementedError

    def synthesise(self, text: str) -> TTSResult:
        last_err: _RetryableTTSError | None = None
        for attempt in range(self._max_attempts):
            try:
                return self._attempt(text)
            except _RetryableTTSError as e:
                last_err = e
                if attempt + 1 >= self._max_attempts:
                    break
                logger.warning(
                    "%s TTS empty response on attempt %d/%d (%s); "
                    "retrying", self._label, attempt + 1, self._max_attempts, e,
                )
                time.sleep(self._retry_backoff_sec * (attempt + 1))
        raise RuntimeError(
            f"{self._label} TTS returned no audio after {self._max_attempts} "
            f"attempts (last={last_err!r}, text={text!r})"
        )


class GeminiTTSGenerator(_ProviderTTS):
    """One-shot TTS via Gemini's audio-modal `generate_content`."""

    def __init__(
        self,
        api_key: str,
        voice: str,
        model: str = GEMINI_TTS_MODEL,
        *,
        max_attempts: int = TTS_MAX_ATTEMPTS,
        retry_backoff_sec: float = TTS_RETRY_BACKOFF_SEC,
    ) -> None:
        super().__init__(
            api_key, voice, model,
            max_attempts=max_attempts, retry_backoff_sec=retry_backoff_sec,
        )

    def _attempt(self, text: str) -> TTSResult:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self._api_key)
        response = client.models.generate_content(
            model=self._model,
            contents=text,
            config=types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(
                            voice_name=self._voice,
                        ),
                    ),
                ),
            ),
        )
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            raise _RetryableTTSError("no_candidates")
        candidate = candidates[0]
        finish_reason = getattr(candidate, "finish_reason", None)
        content = getattr(candidate, "content", None)
        if content is None:
            raise _RetryableTTSError(f"finish={finish_reason}_content=None")
        parts = getattr(content, "parts", None) or []
        audio_part = next(
            (p for p in parts if getattr(p, "inline_data", None)), None,
        )
        if audio_part is None:
            raise _RetryableTTSError(f"finish={finish_reason}_no_inline_audio")
        data = audio_part.inline_data.data
        if not data:
            raise _RetryableTTSError(f"finish={finish_reason}_empty_data")
        return TTSResult(pcm_24k=data)


class OpenAITTSGenerator(_ProviderTTS):
    """One-shot TTS via OpenAI's `audio.speech.create`."""

    def __init__(
        self,
        api_key: str,
        voice: str,
        model: str = OPENAI_TTS_MODEL,
        base_url: str | None = None,
        max_attempts: int = TTS_MAX_ATTEMPTS,
        retry_backoff_sec: float = TTS_RETRY_BACKOFF_SEC,
    ) -> None:
        super().__init__(
            api_key, voice, model,
            max_attempts=max_attempts, retry_backoff_sec=retry_backoff_sec,
        )
        self._base_url = base_url

    def _attempt(self, text: str) -> TTSResult:
        from openai import OpenAI

        kwargs: dict = {"api_key": self._api_key}
        if self._base_url is not None:
            kwargs["base_url"] = self._base_url
        client = OpenAI(**kwargs)
        with client.audio.speech.with_streaming_response.create(
            model=self._model,
            voice=self._voice,
            input=text,
            response_format="pcm",  # 24 kHz mono int16, no header
        ) as response:
            data = response.read()
        if not data:
            raise _RetryableTTSError("openai_empty_pcm")
        return TTSResult(pcm_24k=data)


class GrokTTSGenerator(_ProviderTTS):
    """One-shot TTS via xAI's standalone endpoint.

    Not OpenAI-SDK compatible, so it is a direct HTTP POST. With
    `output_format.codec="pcm"` and `output_format.sample_rate=24000` the
    response is 24 kHz mono S16LE PCM with no header.
    """

    DEFAULT_ENDPOINT = "https://api.x.ai/v1/tts"

    def __init__(
        self,
        api_key: str,
        voice: str,
        model: str = GROK_TTS_MODEL,
        endpoint: str = DEFAULT_ENDPOINT,
        language: str = "auto",
        max_attempts: int = TTS_MAX_ATTEMPTS,
        retry_backoff_sec: float = TTS_RETRY_BACKOFF_SEC,
    ) -> None:
        super().__init__(
            api_key, voice, model,
            max_attempts=max_attempts, retry_backoff_sec=retry_backoff_sec,
        )
        self._endpoint = endpoint
        self._language = language

    def _attempt(self, text: str) -> TTSResult:
        import urllib.error
        import urllib.request

        body = json.dumps({
            "text": text,
            "voice_id": self._voice,
            "language": self._language,
            "output_format": {"codec": "pcm", "sample_rate": WAV_RATE},
        }).encode()
        req = urllib.request.Request(
            self._endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "audio/pcm",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                data = response.read()
        except urllib.error.HTTPError as e:
            # 4xx is unrecoverable (bad voice / auth / text): no retry.
            if 400 <= e.code < 500:
                raise RuntimeError(
                    f"{self._label} TTS HTTP {e.code} (text={text!r}): "
                    f"{e.read()[:200]!r}"
                ) from e
            raise _RetryableTTSError(str(e)) from e
        except urllib.error.URLError as e:
            raise _RetryableTTSError(str(e)) from e
        if not data:
            raise _RetryableTTSError("grok_empty_pcm")
        return TTSResult(pcm_24k=data)


# Distinct from every provider's TTS model, so a chime and a provider-baked WAV
# for the same cue never share a filename: configuring a provider later misses
# the cache and re-bakes real speech.
CHIME_MODEL = "chime-v1"
CHIME_VOICE_LABEL = "chime"


class ChimeTTSGenerator:
    """Provider-free fallback: a short deterministic chime, not speech.

    Used only when no voice provider is configured (cues/factory.py), so a fresh
    box still has audio for its park cues (AGENTS.md non-negotiable 6, issue
    #4814).
    """

    @property
    def model(self) -> str:
        return CHIME_MODEL

    def synthesise(self, text: str) -> TTSResult:
        del text  # a chime carries no words
        return TTSResult(pcm_24k=render_recipe(LISTENING_CHIRP_RECIPE))


def write_cue(
    cue: CueDef,
    hostname: str,
    voice: str,
    sounds_dir: str,
    backend: TTSBackend,
) -> str:
    """Write the cue at `<sounds_dir>/<slug>-<hash>.wav` and return the path."""
    text = render_template(cue, hostname)
    model = backend_model(backend)
    path = cue_path(sounds_dir, cue, hostname, voice, model)
    os.makedirs(sounds_dir, exist_ok=True)
    logger.info(
        "cue: synthesising %s (text=%r, voice=%s, model=%s, hash=%s)",
        cue.slug, text, voice, model, cue_hash(cue, hostname, voice, model),
    )
    result = backend.synthesise(text)
    _write_wav_atomic(path, result.pcm_24k)
    logger.info("cue: wrote %s (%d bytes pcm @ 24kHz)", path, len(result.pcm_24k))
    return path


def dynamic_text_hash(text: str, voice: str, model: str = GEMINI_TTS_MODEL) -> str:
    """`cue_hash` for arbitrary text."""
    payload = (
        f"v={GENERATOR_VERSION}|model={model}|voice={voice}"
        f"|rate={WAV_RATE}|sw={WAV_SAMPLE_WIDTH}"
        f"|ch={WAV_CHANNELS}|text={text}"
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:8]


def dynamic_text_path(
    sounds_dir: str, text: str, voice: str, model: str = GEMINI_TTS_MODEL,
) -> str:
    h = dynamic_text_hash(text, voice, model)
    return os.path.join(sounds_dir, f"{_DYNAMIC_PREFIX}-{h}.wav")


def write_dynamic_text(
    text: str, voice: str, sounds_dir: str, backend: TTSBackend,
) -> str:
    """Render `text` to `<sounds_dir>/dynamic-<hash>.wav` unless it is already
    there, and return the path."""
    model = backend_model(backend)
    path = dynamic_text_path(sounds_dir, text, voice, model)
    if os.path.isfile(path):
        return path
    os.makedirs(sounds_dir, exist_ok=True)
    # Log shape, not content: dynamic text (timer labels) can
    # be personal and the journal is persistent. Full text only at DEBUG.
    logger.info(
        "cue: synthesising dynamic text (%d chars) voice=%s model=%s hash=%s",
        len(text), voice, model, dynamic_text_hash(text, voice, model),
    )
    logger.debug("cue: synthesising dynamic text=%r", text)
    result = backend.synthesise(text)
    _write_wav_atomic(path, result.pcm_24k)
    logger.info("cue: wrote %s (%d bytes pcm @ 24kHz)", path, len(result.pcm_24k))
    return path


def _prune_where(sounds_dir: str, doomed: Callable[[str], bool]) -> int:
    """Returns the count removed."""
    if not os.path.isdir(sounds_dir):
        return 0
    removed = 0
    for entry in os.listdir(sounds_dir):
        if not doomed(entry):
            continue
        try:
            os.unlink(os.path.join(sounds_dir, entry))
            removed += 1
            logger.info("cue: pruned %s", entry)
        except OSError as e:
            logger.warning("cue: could not prune %s: %s", entry, e)
    return removed


def prune_retired(sounds_dir: str, known_slugs: Collection[str]) -> int:
    """Remove `<slug>-<hash>.wav` files whose slug left the registry.
    `dynamic-*` is `speak_text`'s cache, not a cue. Returns the count."""
    def doomed(entry: str) -> bool:
        if not entry.endswith(".wav"):
            return False
        slug, sep, _ = entry[:-4].rpartition("-")
        return bool(sep) and slug not in known_slugs and slug != _DYNAMIC_PREFIX

    return _prune_where(sounds_dir, doomed)


def prune_stale(sounds_dir: str, cue: CueDef, keep_hash: str) -> int:
    """Remove `cue`'s other `<slug>-*.wav` files, so a hostname/template/voice
    change cleans up after itself. Returns the count."""
    keep = f"{cue.slug}-{keep_hash}.wav"
    return _prune_where(
        sounds_dir,
        lambda e: (
            e.startswith(f"{cue.slug}-") and e.endswith(".wav") and e != keep
        ),
    )
