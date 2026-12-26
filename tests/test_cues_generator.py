# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import wave

import pytest

from jasper.voice.cues.registry import CUES
from jasper.voice.cues.generator import (
    TTSResult,
    WAV_CHANNELS,
    WAV_RATE,
    WAV_SAMPLE_WIDTH,
    cue_filename,
    cue_hash,
    cue_path,
    prune_stale,
    render_template,
    write_cue,
)
from jasper.voice.cues.registry import find
from tests.download_response_fixtures import FakeResponse


def test_registry_has_known_cues():
    slugs = {c.slug for c in CUES}
    assert "spend_cap_reached" in slugs
    assert "cant_connect" in slugs


def test_find_returns_cue_or_none():
    assert find("spend_cap_reached") is not None
    assert find("does_not_exist") is None


def test_template_uses_hostname_for_spend_cap():
    cue = find("spend_cap_reached")
    assert cue is not None
    rendered = render_template(cue, "jts.local")
    assert "jts.local" in rendered


def test_template_no_hostname_for_cant_connect():
    """With no network the user cannot open a page."""
    cue = find("cant_connect")
    assert cue is not None
    rendered = render_template(cue, "ignored.local")
    assert "ignored.local" not in rendered


def test_hash_is_deterministic():
    cue = CUES[0]
    h1 = cue_hash(cue, "jts.local", "Aoede")
    h2 = cue_hash(cue, "jts.local", "Aoede")
    assert h1 == h2
    assert len(h1) == 8


def test_hash_changes_with_hostname():
    cue = CUES[0]
    a = cue_hash(cue, "jts.local", "Aoede")
    b = cue_hash(cue, "jasper.local", "Aoede")
    assert a != b


def test_hash_changes_with_voice():
    cue = CUES[0]
    a = cue_hash(cue, "jts.local", "Aoede")
    b = cue_hash(cue, "jts.local", "Charon")
    assert a != b


def test_hash_changes_with_template_text():
    a = cue_hash(CUES[0], "jts.local", "Aoede")
    b = cue_hash(CUES[1], "jts.local", "Aoede")
    assert a != b


def test_filename_has_slug_and_hash():
    cue = CUES[0]
    name = cue_filename(cue, "jts.local", "Aoede")
    assert name.startswith(cue.slug + "-")
    assert name.endswith(".wav")


class _FakeBackend:
    def __init__(self, samples_24k: int = 240) -> None:
        # int16 samples at 24 kHz.
        self._pcm = b"\x00\x00" * samples_24k
        self.calls: list[str] = []

    def synthesise(self, text: str) -> TTSResult:
        self.calls.append(text)
        return TTSResult(pcm_24k=self._pcm)


def _read_wav(path: str) -> tuple[int, int, int, int]:
    with wave.open(path, "rb") as f:
        return (
            f.getnchannels(),
            f.getsampwidth(),
            f.getframerate(),
            f.getnframes(),
        )


def test_write_cue_writes_24k_mono_16bit_wav(tmp_path):
    cue = CUES[0]
    backend = _FakeBackend(samples_24k=240)
    path = write_cue(cue, "jts.local", "Aoede", str(tmp_path), backend)
    assert os.path.isfile(path)
    chans, sw, rate, frames = _read_wav(path)
    # TtsPlayout takes 24 kHz and resamples to 48 kHz itself. A 48 kHz file would
    # play at half speed.
    assert chans == WAV_CHANNELS == 1
    assert sw == WAV_SAMPLE_WIDTH == 2
    assert rate == WAV_RATE == 24000
    assert frames == 240


def test_write_cue_filename_matches_hash(tmp_path):
    cue = CUES[0]
    backend = _FakeBackend()
    path = write_cue(cue, "jts.local", "Aoede", str(tmp_path), backend)
    expected = cue_path(str(tmp_path), cue, "jts.local", "Aoede")
    assert path == expected


def test_write_cue_passes_rendered_text_to_backend(tmp_path):
    cue = CUES[0]
    backend = _FakeBackend()
    write_cue(cue, "jts.local", "Aoede", str(tmp_path), backend)
    assert backend.calls == ["Hey, I've reached today's spend cap. "
                             "Visit jts.local to manage."]


def test_write_cue_creates_sounds_dir(tmp_path):
    """A fresh install has no /var/lib/jasper/sounds."""
    nested = tmp_path / "nested" / "sounds"
    cue = CUES[0]
    backend = _FakeBackend()
    path = write_cue(cue, "jts.local", "Aoede", str(nested), backend)
    assert os.path.isfile(path)


def test_prune_stale_removes_old_hash_files(tmp_path):
    cue = CUES[0]
    keep_hash = "abcd1234"
    (tmp_path / f"{cue.slug}-old00001.wav").write_bytes(b"WAV1")
    (tmp_path / f"{cue.slug}-old00002.wav").write_bytes(b"WAV2")
    (tmp_path / f"{cue.slug}-{keep_hash}.wav").write_bytes(b"KEEP")
    (tmp_path / "other_cue-zz.wav").write_bytes(b"OTHER")

    removed = prune_stale(str(tmp_path), cue, keep_hash)
    assert removed == 2
    assert (tmp_path / f"{cue.slug}-{keep_hash}.wav").exists()
    assert not (tmp_path / f"{cue.slug}-old00001.wav").exists()
    assert not (tmp_path / f"{cue.slug}-old00002.wav").exists()
    assert (tmp_path / "other_cue-zz.wav").exists()


def test_prune_stale_handles_missing_dir(tmp_path):
    cue = CUES[0]
    missing = tmp_path / "does-not-exist"
    assert prune_stale(str(missing), cue, "anything") == 0


def test_dynamic_text_path_includes_text_in_hash(tmp_path):
    from jasper.voice.cues.generator import dynamic_text_path
    a = dynamic_text_path(str(tmp_path), "Your timer for 30 seconds is up.", "Aoede")
    b = dynamic_text_path(str(tmp_path), "Your timer for 5 minutes is up.", "Aoede")
    assert a != b


def test_dynamic_text_path_includes_voice_in_hash(tmp_path):
    from jasper.voice.cues.generator import dynamic_text_path
    a = dynamic_text_path(str(tmp_path), "Test text.", "Aoede")
    b = dynamic_text_path(str(tmp_path), "Test text.", "marin")
    assert a != b


def test_write_dynamic_text_idempotent_when_cached(tmp_path):
    """Each synthesis costs a paid API call."""
    from jasper.voice.cues.generator import write_dynamic_text
    backend = _FakeBackend(samples_24k=240)
    path1 = write_dynamic_text(
        "hello world", "Aoede", str(tmp_path), backend,
    )
    path2 = write_dynamic_text(
        "hello world", "Aoede", str(tmp_path), backend,
    )
    assert path1 == path2
    assert len(backend.calls) == 1


def test_gemini_tts_default_model_is_3_1():
    """2.5-preview-tts often returned FinishReason.OTHER with no audio."""
    from jasper.voice.cues.generator import (
        GEMINI_TTS_MODEL, GeminiTTSGenerator,
    )
    g = GeminiTTSGenerator(api_key="x", voice="Aoede")
    assert GEMINI_TTS_MODEL == "gemini-3.1-flash-tts-preview"
    assert g.model == "gemini-3.1-flash-tts-preview"


def test_gemini_tts_retries_on_empty_content(monkeypatch):
    """The real failure is FinishReason.OTHER with content=None."""
    from jasper.voice.cues.generator import (
        GeminiTTSGenerator, TTSResult, _RetryableTTSError,
    )
    g = GeminiTTSGenerator(api_key="x", voice="Aoede")
    calls = {"n": 0}

    def fake_attempt(text):
        calls["n"] += 1
        if calls["n"] < 4:
            raise _RetryableTTSError("finish=OTHER_content=None")
        return TTSResult(pcm_24k=b"\x00\x00" * 240)

    monkeypatch.setattr(g, "_attempt", fake_attempt)
    monkeypatch.setattr(
        "jasper.voice.cues.generator.time.sleep", lambda *_: None,
    )
    result = g.synthesise("anything")
    assert calls["n"] == 4
    assert result.pcm_24k.startswith(b"\x00\x00")


def test_gemini_tts_raises_after_max_attempts(monkeypatch):
    from jasper.voice.cues.generator import (
        GeminiTTSGenerator,
        _RetryableTTSError,
    )
    g = GeminiTTSGenerator(api_key="x", voice="Aoede")

    def fake_attempt(text):
        raise _RetryableTTSError("finish=OTHER_content=None")

    monkeypatch.setattr(g, "_attempt", fake_attempt)
    monkeypatch.setattr(
        "jasper.voice.cues.generator.time.sleep", lambda *_: None,
    )
    with pytest.raises(RuntimeError, match="finish=OTHER"):
        g.synthesise("anything")


def test_openai_tts_construction_and_model():
    from jasper.voice.cues.generator import (
        OPENAI_TTS_MODEL, OpenAITTSGenerator,
    )
    g = OpenAITTSGenerator(api_key="x", voice="marin")
    assert g.model == OPENAI_TTS_MODEL == "gpt-4o-mini-tts"


def test_grok_tts_construction_and_model():
    from jasper.voice.cues.generator import (
        GROK_TTS_MODEL, GrokTTSGenerator,
    )
    g = GrokTTSGenerator(api_key="x", voice="eve")
    assert g.model == GROK_TTS_MODEL


def test_grok_tts_5xx_retries_4xx_does_not(monkeypatch):
    """4xx is permanent (bad key, voice or text); 5xx can pass."""
    import io
    import urllib.error
    import urllib.request

    from jasper.voice.cues.generator import GrokTTSGenerator

    def http_error(code):
        return urllib.error.HTTPError(
            "https://example.invalid/tts", code, "err",
            {}, io.BytesIO(b"error body"),
        )

    monkeypatch.setattr(
        "jasper.voice.cues.generator.time.sleep", lambda *_: None,
    )

    # 5xx
    pending = [http_error(503)]
    calls = {"n": 0}

    def fake_urlopen_5xx(_req, *, timeout):
        calls["n"] += 1
        if pending:
            raise pending.pop()
        return FakeResponse(b"\x00\x00" * 240)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_5xx)
    g = GrokTTSGenerator(api_key="x", voice="eve", max_attempts=2)
    result = g.synthesise("hello")
    assert result.pcm_24k == b"\x00\x00" * 240
    assert calls["n"] == 2

    # 4xx
    calls["n"] = 0

    def fake_urlopen_4xx(_req, *, timeout):
        calls["n"] += 1
        raise http_error(400)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_4xx)
    g2 = GrokTTSGenerator(api_key="x", voice="eve", max_attempts=3)
    with pytest.raises(RuntimeError, match="HTTP 400"):
        g2.synthesise("hello")
    assert calls["n"] == 1


def test_provider_tts_generators_reject_empty_credentials():
    """A wrong setup must fail at startup, not at the first cue."""
    from jasper.voice.cues.generator import (
        GeminiTTSGenerator, GrokTTSGenerator, OpenAITTSGenerator,
    )
    for cls in (GeminiTTSGenerator, OpenAITTSGenerator, GrokTTSGenerator):
        with pytest.raises(ValueError):
            cls(api_key="", voice="anything")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            cls(api_key="x", voice="")  # type: ignore[arg-type]


def test_cue_hash_changes_with_model():
    """A new model must give new file names, so that the manager bakes the cues again."""
    cue = CUES[0]
    a = cue_hash(cue, "jts.local", "Aoede", model="gemini-3.1-flash-tts-preview")
    b = cue_hash(cue, "jts.local", "Aoede", model="gemini-2.5-flash-preview-tts")
    assert a != b


def test_cue_path_and_filename_thread_model_through():
    cue = CUES[0]
    a = cue_filename(cue, "jts.local", "Aoede", model="model-a")
    b = cue_filename(cue, "jts.local", "Aoede", model="model-b")
    assert a != b
    assert cue_path("/sounds", cue, "jts.local", "Aoede", "model-a").endswith(a)


def test_dynamic_text_path_includes_model_in_hash(tmp_path):
    from jasper.voice.cues.generator import dynamic_text_path
    a = dynamic_text_path(str(tmp_path), "Timer's up.", "Aoede", model="model-a")
    b = dynamic_text_path(str(tmp_path), "Timer's up.", "Aoede", model="model-b")
    assert a != b


def test_backend_model_reads_backend_else_legacy_default():
    from jasper.voice.cues.generator import (
        GEMINI_TTS_MODEL,
        GeminiTTSGenerator,
        GrokTTSGenerator,
        OpenAITTSGenerator,
        backend_model,
    )
    assert backend_model(None) == GEMINI_TTS_MODEL
    assert backend_model(object()) == GEMINI_TTS_MODEL
    for cls in (GeminiTTSGenerator, OpenAITTSGenerator, GrokTTSGenerator):
        g = cls(api_key="x", voice="v", model="custom-tts-9")
        assert backend_model(g) == "custom-tts-9"


def test_write_cue_filename_keyed_on_backend_model(tmp_path):
    from jasper.voice.cues.generator import write_cue

    class _ModelBackend:
        model = "custom-tts-9"

        def synthesise(self, text: str) -> TTSResult:
            return TTSResult(pcm_24k=b"\x00\x00" * 240)

    cue = CUES[0]
    path = write_cue(cue, "jts.local", "Aoede", str(tmp_path), _ModelBackend())
    assert path == cue_path(
        str(tmp_path), cue, "jts.local", "Aoede", "custom-tts-9",
    )
    assert os.path.isfile(path)
