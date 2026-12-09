# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Guard: cue registry and cue play sites must match exactly, both ways.
"""
from __future__ import annotations

import re
from pathlib import Path

from jasper.cues.registry import CUES

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "jasper"

# A slug literal in playing position: a `.play(`/`_play_cue(` call or a
# `<NAME>_CUE_SLUG = ` constant that a play call consumes.
_PLAY_SITE = re.compile(
    r"(?:\bplay\(|_play_cue\(|[A-Z0-9_]*_CUE_SLUG\s*=)\s*['\"]([a-z0-9_]+)['\"]"
)

# `<NAME>_CUE_SLUG = "slug"` at registry top level: the shared vocabulary a
# consumer imports by name rather than repeating the literal.
_REGISTRY_CONST = re.compile(
    r"^([A-Z0-9_]+_CUE_SLUG)\s*=\s*['\"]([a-z0-9_]+)['\"]", re.MULTILINE
)


def _played_slugs() -> dict[str, list[str]]:
    """slug -> repo-relative files that play it (jasper/cues/ excluded —
    the registry/manager package defines cues, it doesn't consume them)."""
    registry_consts = [
        (re.compile(rf"\b{name}\b"), slug)
        for name, slug in _REGISTRY_CONST.findall(
            (PKG / "cues" / "registry.py").read_text(encoding="utf-8")
        )
    ]
    found: dict[str, list[str]] = {}
    for py in sorted(PKG.rglob("*.py")):
        if PKG / "cues" in py.parents:
            continue
        text = py.read_text(encoding="utf-8")
        rel = str(py.relative_to(ROOT))
        slugs = set(_PLAY_SITE.findall(text))
        slugs.update(slug for name, slug in registry_consts if name.search(text))
        for slug in sorted(slugs):
            found.setdefault(slug, []).append(rel)
    return found


def test_every_registered_cue_is_played_somewhere():
    played = _played_slugs()
    orphans = [c.slug for c in CUES if c.slug not in played]
    assert not orphans, (
        f"CueDef(s) registered in jasper/cues/registry.py with no play "
        f"site anywhere in jasper/: {orphans}. Wire `cues.play(\"<slug>\")` "
        "into the failure path the cue announces (see docs/extensibility.md "
        "'no silent failure -> audible cue'), or delete the "
        "CueDef — an unplayed cue is regenerated on every provider switch "
        "for nothing."
    )


def test_every_played_slug_is_registered():
    registered = {c.slug for c in CUES}
    phantoms = {
        slug: files
        for slug, files in _played_slugs().items()
        if slug not in registered
    }
    assert not phantoms, (
        f"play site(s) reference cue slug(s) missing from CUES in "
        f"jasper/cues/registry.py: {phantoms}. The manager has no baked WAV "
        "for an unregistered slug, so the speaker stays silent on exactly "
        "the failure the cue was meant to announce. Register a CueDef (or "
        "fix the typo)."
    )


def test_registry_slugs_are_unique():
    slugs = [c.slug for c in CUES]
    assert len(slugs) == len(set(slugs)), f"duplicate cue slug in CUES: {slugs}"


def test_cues_are_provider_agnostic():
    """AGENTS.md + the registry docstring: cue text must not name a voice
    backend. A WAV baked with "Gemini"/"OpenAI"/"Grok" would mislead the
    household after a provider switch."""
    forbidden = (
        "google", "gemini", "openai", "chatgpt", "grok", "xai",
        "anthropic", "claude",
    )
    offenders = {
        c.slug: w
        for c in CUES
        for w in forbidden
        if w in c.template.lower()
    }
    assert not offenders, (
        "cue template(s) name a voice provider (must be provider-agnostic "
        f"per AGENTS.md / registry docstring): {offenders}"
    )
