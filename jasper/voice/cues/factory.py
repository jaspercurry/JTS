# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Picks the cue TTS backend that matches the active voice provider.

Shared by the daemon and the ``jasper-cues`` CLI (which ``install.sh`` runs), so
cached cues and runtime synthesis never come from different providers
(ADR-0153).
"""
from __future__ import annotations

import logging
import os
import urllib.parse
from collections.abc import Callable
from typing import Any

from ..config import Config, VoiceProviderNotConfigured
from jasper.platform.env_load import load_env_files
from jasper.platform.log_event import log_event
from .generator import (
    CHIME_VOICE_LABEL,
    TTS_MAX_ATTEMPTS,
    TTS_RETRY_BACKOFF_SEC,
    ChimeTTSGenerator,
    TTSBackend,
)
from .manager import AudioCueManager
from jasper.platform.paths import SOUNDS_DIR
from jasper.voice.catalog import provider_by_id, resolve

logger = logging.getLogger(__name__)


def build_provider_tts_backend(
    cfg: "Config",
    provider: str,
    *,
    max_attempts: int | None = None,
    retry_backoff_sec: float | None = None,
) -> "tuple[TTSBackend | None, str]":
    """Build one provider's TTS backend without choosing a fallback. Shared by
    cue rendering and assistant-loudness seeding."""
    attempts = (
        TTS_MAX_ATTEMPTS
        if max_attempts is None
        else max(1, int(max_attempts))
    )
    backoff = (
        TTS_RETRY_BACKOFF_SEC
        if retry_backoff_sec is None
        else max(0.0, float(retry_backoff_sec))
    )

    entry = provider_by_id(provider)
    api_key = cfg.provider_setting(provider, "api_key")
    if entry is None or not api_key:
        return None, ""
    voice = cfg.provider_setting(provider, "voice")
    generator_cls = resolve(entry.tts_generator)
    tts_model = getattr(cfg, entry.tts_model_setting) if entry.tts_model_setting else ""
    model = {"model": tts_model} if tts_model else {}
    backend: TTSBackend = generator_cls(
        api_key=api_key,
        voice=voice,
        max_attempts=attempts,
        retry_backoff_sec=backoff,
        **model,
    )
    return backend, voice


def build_cue_tts_backend(
    cfg: "Config",
) -> "tuple[TTSBackend | None, str]":
    """Returns ``(backend, voice_label)``. ``backend`` is None when the active
    provider has no key; playback then works off any cached files.
    """
    backend, voice_label = build_provider_tts_backend(cfg, cfg.voice_provider)
    if backend is not None:
        return backend, voice_label
    logger.warning(
        "cue tts: no provider key configured; cue regen disabled "
        "(playback still works off cached files)",
    )
    return None, ""


def _warn_structured(message: str, *, err: str = "") -> None:
    """Default `warn` sink: the daemon's boot-park path has no console, so the
    degraded-backend warning has to be greppable in the journal. `err` is the
    caught exception's type name."""
    log_event(
        logger, "cue.factory.degraded", detail=message, err=err,
        level=logging.WARNING,
    )


def build_env_cue_manager(
    *,
    tts_playout: Any | None = None,
    warn: Callable[..., None] = _warn_structured,
) -> AudioCueManager:
    """Build a cue manager from the environment, with no usable Config needed.

    Shared by `jasper-cues` and the voice daemon's boot-park cue
    (`park.play_park_cue`). ONLY `VoiceProviderNotConfigured` (no provider
    chosen, or its key is unreadable, as without sudo) degrades to a
    `ChimeTTSGenerator`-backed manager. Any OTHER `RuntimeError` (an invalid
    config value) leaves no backend, so `regenerate()` raises: a chime there
    would mask a real misconfiguration. See issue #4814.

    `tts_playout` is None for callers that only touch disk.
    """
    load_env_files()
    try:
        cfg = Config.from_env()
        backend, voice = build_cue_tts_backend(cfg)
        sounds_dir = cfg.sounds_dir
        management_url = cfg.management_url
    except VoiceProviderNotConfigured as e:
        warn(
            "no TTS provider configured; cue audio is a local chime, not "
            "spoken text, until one is set up",
            err=type(e).__name__,
        )
        backend = ChimeTTSGenerator()
        voice = CHIME_VOICE_LABEL
        sounds_dir = os.environ.get(
            "JASPER_SOUNDS_DIR", SOUNDS_DIR,
        )
        management_url = os.environ.get(
            "JASPER_MANAGEMENT_URL", "http://jts.local",
        )
    except RuntimeError as e:
        warn(f"TTS backend disabled ({e})", err=type(e).__name__)
        backend = None
        voice = ""
        sounds_dir = os.environ.get(
            "JASPER_SOUNDS_DIR", SOUNDS_DIR,
        )
        management_url = os.environ.get(
            "JASPER_MANAGEMENT_URL", "http://jts.local",
        )
    hostname = urllib.parse.urlparse(management_url).hostname or "this speaker"
    return AudioCueManager(
        sounds_dir=sounds_dir,
        hostname=hostname,
        voice=voice,
        backend=backend,
        tts_playout=tts_playout,
    )
