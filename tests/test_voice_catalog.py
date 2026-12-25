"""Tests for the voice provider catalog."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from jasper.voice.config import Config
from jasper.voice.cues.factory import build_cue_tts_backend
from jasper.voice.catalog import (
    PROVIDERS,
    InterruptReconcile,
    resolve,
    resolve_interrupt_reconcile,
)
from jasper.voice.daemon_main import _make_connection
from jasper.voice.model_discovery import ModelDiscoveryError, fetch_provider_model_ids
from jasper.voice.session import LiveConnection


@pytest.mark.parametrize("entry", PROVIDERS, ids=lambda e: e.id)
def test_every_provider_builds_from_its_catalog_entry(entry, monkeypatch):
    """Selecting a provider and setting only its key is enough: the daemon's
    connection, the cue TTS backend and the model lister all come from the
    catalog entry. Nothing here opens a socket."""
    monkeypatch.setenv("JASPER_VOICE_PROVIDER", entry.id)
    monkeypatch.setenv(entry.key_env, "test-key")
    cfg = Config.from_env()

    connection = _make_connection(cfg)
    assert isinstance(connection, LiveConnection)
    assert connection.PROVIDER_NAME == entry.id

    backend, voice = build_cue_tts_backend(cfg)
    assert backend is not None
    if entry.tts_model_setting:
        assert backend.model == getattr(cfg, entry.tts_model_setting)
    assert voice == cfg.provider_setting(entry.id, "voice") != ""
    assert callable(resolve(entry.model_lister))


@pytest.mark.parametrize("provider, key_env, delay_sec", [
    ("openai", "OPENAI_API_KEY", 55 * 60), ("grok", "XAI_API_KEY", 0),
])
def test_only_the_provider_with_a_session_cap_reconnects_ahead_of_it(
    monkeypatch, provider, key_env, delay_sec,
):
    """OpenAI closes a session at 60 minutes; xAI publishes no cap."""
    monkeypatch.setenv("JASPER_VOICE_PROVIDER", provider)
    monkeypatch.setenv(key_env, "test-key")
    assert _make_connection(Config.from_env())._watchdog_delay_sec() == delay_sec


def test_an_unknown_provider_is_refused():
    """Config refuses an unknown id first (tests/test_config.py); the
    catalog lookups behind it refuse one too."""
    with pytest.raises(RuntimeError):
        _make_connection(
            SimpleNamespace(voice_provider="nope"),  # type: ignore[arg-type]
            speech_policy=SimpleNamespace(),  # type: ignore[arg-type]
        )
    with pytest.raises(ModelDiscoveryError):
        fetch_provider_model_ids("nope", "test-key")


def test_every_provider_declares_a_valid_kind():
    """Every registry entry carries a resolvable ``InterruptReconcile`` kind,
    and ``resolve_interrupt_reconcile`` returns exactly what it declares."""
    for entry in PROVIDERS:
        assert isinstance(entry.interrupt_reconcile, InterruptReconcile), (
            f"{entry.id} interrupt_reconcile is not an InterruptReconcile"
        )
        assert resolve_interrupt_reconcile(entry.id) is entry.interrupt_reconcile


def test_known_provider_kinds():
    """Pin the documented contract: OpenAI needs a client truncate, Gemini
    self-truncates server-side, OpenAI Live owns its own interruption, and
    Grok declares OpenAI's shape directly (its adapter subclasses OpenAI's,
    tests/test_voice_barge_in_contract.py::test_grok_inherits_openai_seam)."""
    by_id = {entry.id: entry for entry in PROVIDERS}

    assert (
        by_id["openai"].interrupt_reconcile
        is InterruptReconcile.NEEDS_CLIENT_TRUNCATE
    )
    assert (
        by_id["gemini"].interrupt_reconcile
        is InterruptReconcile.SERVER_SELF_TRUNCATES
    )
    assert (
        by_id["openai_live"].interrupt_reconcile
        is InterruptReconcile.NATIVE_CONTINUOUS
    )
    assert (
        by_id["grok"].interrupt_reconcile
        is InterruptReconcile.NEEDS_CLIENT_TRUNCATE
    )

    # Grok's adapter subclasses OpenAI's, so the two resolve identically.
    assert resolve_interrupt_reconcile("grok") is resolve_interrupt_reconcile("openai")


def test_resolve_unknown_provider_raises():
    with pytest.raises(KeyError):
        resolve_interrupt_reconcile("nonexistent-provider")
