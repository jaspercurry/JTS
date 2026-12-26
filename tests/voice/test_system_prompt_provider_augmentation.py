# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Contract tests for per-provider SYSTEM_INSTRUCTION augmentation."""


def _build(**kw):
    from jasper.voice.prompt import build_system_instruction
    return build_system_instruction(location="Midtown, Manhattan", **kw)


def test_openai_and_grok_use_base_verbatim():
    """OpenAI/Grok get NO augmentation — byte-identical to the no-provider
    base. The safety pin: tuning the Gemini delta cannot regress the live
    OpenAI/Grok prompt because they don't share the delta."""
    base = _build()
    assert _build(provider="openai") == base
    assert _build(provider="grok") == base


def test_unknown_or_empty_provider_uses_base_verbatim():
    """Unset / unknown providers degrade gracefully to the shared base."""
    base = _build()
    assert _build(provider="") == base
    assert _build(provider="bogus-provider") == base


def test_gemini_augmentation_is_additive():
    """Gemini's variant is the full base with a non-empty delta appended —
    nothing in the base is removed or reordered, and the delta is
    Gemini-only (does not leak into the base)."""
    base = _build()
    gemini = _build(provider="gemini")
    assert gemini.startswith(base), "Gemini delta must be appended; base kept intact"
    delta = gemini[len(base):]
    assert delta.strip(), "Gemini must receive a non-empty augmentation"
    assert delta not in base, "augmentation must be Gemini-only, not in the base"


def test_gemini_augmentation_preserves_load_bearing_base_rules():
    """Additive, not a rewrite: load-bearing base rules survive verbatim in
    the Gemini variant. Guards against a future delta that rewrites the base
    instead of appending to it."""
    gemini = _build(provider="gemini")
    assert "Sorry, I didn't catch that" in gemini   # unclear-audio clarification
    assert "don't call any tool" in gemini           # unclear-audio tool guard
    assert "speak it verbatim" in gemini             # error-field meta-rule


def test_unclear_audio_section_present():
    from jasper.voice.prompt import build_system_instruction
    prompt = build_system_instruction(location="")
    # The section header concept (clarification request) must exist.
    # We don't pin literal wording too tightly — phrasing may evolve —
    # but the user-visible clarification line and the "no tool" rule
    # must both be present.
    assert "Sorry, I didn't catch that" in prompt
    assert "don't call any tool" in prompt


def test_unclear_audio_lists_fragment_trigger():
    """The model needs the explicit 'fragment' trigger; without it, the
    model perceives 'transcript came back, it's short' as 'audio was
    clear and the user said exactly that one word' and then hallucinates
    a tool call."""
    from jasper.voice.prompt import build_system_instruction
    prompt = build_system_instruction(location="")
    assert "fragment" in prompt.lower()
    assert "What?" in prompt
    assert "That's" in prompt


def test_unclear_audio_lists_empty_args_antipattern():
    """The model is observed calling tools with empty-string args
    (`{'direction': '', 'line': ''}`, `{'station_label': ''}`) as a
    hallucination signature."""
    from jasper.voice.prompt import build_system_instruction
    prompt = build_system_instruction(location="")
    assert "empty-string arguments" in prompt


def test_system_instruction_speaks_error_field_verbatim():
    """The "base expectation: `error` is itself speakable" claim
    is grounded only if SYSTEM_INSTRUCTION still tells the model to
    speak the `error` field verbatim."""
    from jasper.voice.prompt import build_system_instruction

    prompt = build_system_instruction(location="")
    assert "`error` field" in prompt
    assert "verbatim" in prompt
    # The confirm sibling rule the cookbook also references.
    assert "`confirm` field" in prompt
