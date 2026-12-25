# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Single source of truth for the active voice provider in ``voice_provider.env``.

``select_voice`` is the one writer (ADR-0350). Unset means "not configured",
never a fallback default, and the voice daemon parks (ADR-0293). Readers
re-read the file on every call and never use ``os.environ``, which is frozen
at start in every daemon except the restarted ``jasper-voice``.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from jasper.platform.atomic_io import locked_update_env_file
from jasper.platform.env_load import (
    BASE_ENV_PATH,
    VOICE_PROVIDER_ENV_PATH,
    merged_env_files,
    parse_bool_value,
    read_env_file_state,
    VOICE_KEYS_ENV_PATH,
)
from jasper.platform.log_event import log_event
from . import model_discovery
from .catalog import (
    PROVIDERS,
    VALID_PROVIDER_IDS,
    ProviderCatalogEntry,
    default_model_id,
    default_voice_id,
    provider_by_id,
)

logger = logging.getLogger(__name__)

# The path may be overridden with JASPER_VOICE_PROVIDER_FILE. The file is
# deliberately readable by the broad `jasper` group: it holds only the
# non-secret selectors, so jasper-control can read them without gaining access
# to the LLM keys in KEYS_FILE.
PROVIDER_FILE_MODE = 0o640
VOICE_PROVIDER_ENV_OWNER = (
    "jasper.voice.provider_state; change it at /assistant/voice/ or with jasper-settings"
)

# The provider API keys, in a directory narrowed to the `jasper-secrets` group
# {jasper-voice, jasper-web}. Outside the /var/lib/jasper StateDirectory on
# purpose: systemd's recursive StateDirectory chown would force its group back
# to `jasper`, re-exposing the keys to every jasper daemon.
KEYS_FILE = VOICE_KEYS_ENV_PATH

ProviderStateStatus = Literal[
    "configured",
    "unset",
    "missing",
    "unreadable",
    "invalid",
]


@dataclass(frozen=True)
class ActiveProviderState:
    """Provider selection with the reason an unusable selection failed."""

    provider: str
    status: ProviderStateStatus
    path: str
    raw_provider: str = ""
    error: str = ""

    @property
    def configured(self) -> bool:
        return self.status == "configured"

    @property
    def detail(self) -> str:
        if self.status == "configured":
            return ""
        if self.status == "missing":
            return f"{self.path} missing"
        if self.status == "unreadable":
            return self.error or f"{self.path} unreadable"
        if self.status == "invalid":
            return f"unsupported JASPER_VOICE_PROVIDER={self.raw_provider!r}"
        return "JASPER_VOICE_PROVIDER unset"


def _resolve_path(path: str | None) -> str:
    if path is not None:
        return path
    return os.environ.get("JASPER_VOICE_PROVIDER_FILE", VOICE_PROVIDER_ENV_PATH)


def resolve_active_provider(env: dict[str, str]) -> str:
    """``""`` when the value is unset or not a recognized provider id,
    **never** a guessed default."""
    provider = (env.get("JASPER_VOICE_PROVIDER") or "").strip()
    return provider if provider in VALID_PROVIDER_IDS else ""


def read_active_provider(path: str | None = None) -> str:
    """``""`` when unconfigured, or when the file is missing or unreadable."""
    return read_active_provider_state(path).provider


def read_active_provider_state(path: str | None = None) -> ActiveProviderState:
    """Unlike :func:`read_active_provider`, this tells first-time setup from a
    file that this process cannot read."""
    resolved = _resolve_path(path)
    file_state = read_env_file_state(resolved)
    if file_state.status == "missing":
        return ActiveProviderState("", "missing", resolved)
    if file_state.status == "unreadable":
        return ActiveProviderState(
            "",
            "unreadable",
            resolved,
            error=file_state.error,
        )

    env = file_state.values
    raw = (env.get("JASPER_VOICE_PROVIDER") or "").strip()
    provider = resolve_active_provider(env)
    if not provider:
        return ActiveProviderState(
            "",
            "invalid" if raw else "unset",
            resolved,
            raw_provider=raw,
        )

    return ActiveProviderState(
        provider,
        "configured",
        resolved,
        raw_provider=raw,
    )


def read_active_model_from_env_files(
    provider: str, paths: "tuple[str, ...] | None" = None,
) -> str:
    """The model ``provider`` resolves to from the merged env FILES, else the
    catalog default; ``""`` for an unknown provider id.

    Never from ``os.environ``: a calling-shell export of
    ``JASPER_GEMINI_MODEL`` (``sudo -E jasper-doctor``, say) would name a model
    ``jasper-voice`` does not actually run (issue #3133). All the files,
    because an operator may pin the model only in ``jasper.env``."""
    entry = provider_by_id(provider)
    if entry is None:
        return ""
    value = merged_env_files(paths).get(entry.model_env, "").strip()
    return value or default_model_id(provider)


class VoiceSelectionRefused(ValueError):
    """:func:`select_voice` declined; ``reason`` is the slug a front end prints."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


@dataclass(frozen=True)
class VoiceSelection:
    provider: str
    model: str
    changed: tuple[str, ...]
    voice: str
    barge_in: bool


def voice_env_files(
    path: str | None = None, keys_path: str | None = None,
) -> tuple[str, ...]:
    """In ``jasper-voice``'s ``EnvironmentFile=`` order (later wins)."""
    return (BASE_ENV_PATH, _resolve_path(path), keys_path or KEYS_FILE)


def keys_set(paths: tuple[str, ...]) -> frozenset[str]:
    """The provider key variables ``paths`` set to a non-empty value.

    Names only: no key value leaves this function. An unreadable file raises
    OSError rather than reading as "unset".
    """
    env = merged_env_files(paths, require_readable=True)
    return frozenset(p.key_env for p in PROVIDERS if env.get(p.key_env, "").strip())


def offered_models(
    provider: ProviderCatalogEntry,
    discovered: model_discovery.DiscoverySnapshot | None,
) -> list[str]:
    """The models the voice wizard offers for ``provider``: the catalog's,
    then those its Refresh discovered."""
    return list(dict.fromkeys([
        *(model.id for model in provider.models),
        *(discovered.models if discovered else ()),
    ]))


def select_voice(
    provider: str | None = None,
    model: str | None = None,
    *,
    via: str,
    voice: str | None = None,
    barge_in: bool | None = None,
    client: str | None = None,
    path: str | None = None,
    keys_path: str | None = None,
    discovery_path: str | None = None,
) -> VoiceSelection:
    """Save a selection; an omitted ``provider`` or ``model`` stays as it is.

    The catalog is not a runtime allow-list, so a model is accepted when the
    wizard offers it (:func:`offered_models`) or it is already in effect.
    ``via`` names the front end on the ``event=voice.save`` line. Raises
    OSError when a file cannot be read or written.
    """
    path = _resolve_path(path)
    files = voice_env_files(path, keys_path)
    before = read_active_provider_state(path).provider
    target = before if provider is None else provider
    entry = provider_by_id(target)
    if entry is None:
        if provider is None:
            raise VoiceSelectionRefused(
                "provider_unset", "No voice provider is selected yet; name one.",
            )
        raise VoiceSelectionRefused(
            "unknown_provider",
            f"Unknown provider {provider!r}; choose one of: "
            f"{', '.join(sorted(VALID_PROVIDER_IDS))}.",
        )
    keys = keys_set(files)
    in_effect = read_active_model_from_env_files(target, files)
    old = read_active_model_from_env_files(before, files) or None
    if model is not None and model != in_effect:
        offered = offered_models(entry, model_discovery.load_cache(
            discovery_path or model_discovery.DEFAULT_CACHE_PATH,
        ).get(target))
        if model not in offered:
            raise VoiceSelectionRefused(
                "unknown_model",
                f"{entry.label} offers no model {model!r}; choose one of: "
                f"{', '.join(offered)}.",
            )
    if entry.key_env not in keys:
        raise VoiceSelectionRefused(
            "key_unset",
            f"{entry.label} has no API key configured yet. Paste a "
            f"{entry.key_env} value at /assistant/voice/ before selecting it "
            "as active.",
        )
    settings = merged_env_files(files[:2], require_readable=True)
    old_voice = settings.get(entry.voice_env) or default_voice_id(target)
    old_barge_in = resolve_barge_in_enabled(target, settings)
    if voice is not None and voice != old_voice and voice not in {option.id for option in entry.voices}:
        raise VoiceSelectionRefused("unknown_voice", f"{entry.label} offers no voice {voice!r}.")
    updates = {"JASPER_VOICE_PROVIDER": target}
    if model is not None:
        updates[entry.model_env] = model
    if voice is not None:
        updates[entry.voice_env] = voice
    if barge_in is not None:
        updates[barge_in_env_key(target)] = "true" if barge_in else "false"
    locked_update_env_file(
        path, updates, mode=PROVIDER_FILE_MODE, owner=VOICE_PROVIDER_ENV_OWNER,
    )
    after = in_effect if model is None else model
    log_event(logger, "voice.save", provider=target, model=after, via=via, client=client)
    chosen_voice = old_voice if voice is None else voice
    chosen_barge_in = old_barge_in if barge_in is None else barge_in
    changed = tuple(
        name for name, was, now in (("provider", before, target), ("model", old, after),
                                   ("voice", old_voice, chosen_voice), ("barge_in", old_barge_in, chosen_barge_in))
        if was != now
    )
    return VoiceSelection(target, after, changed, chosen_voice, chosen_barge_in)


# The per-provider barge-in toggle lives in this file, NOT in the typed
# ``Config``: jasper-control's ``/state`` is not restarted on a wizard save and
# would otherwise show a stale value.


def barge_in_env_key(provider: str) -> str:
    """E.g. ``JASPER_BARGE_IN_GEMINI``."""
    return f"JASPER_BARGE_IN_{provider.upper()}"


def resolve_barge_in_enabled(provider: str, env: Mapping[str, str]) -> bool:
    """Resolve the saved toggle, or the adapter's declared default."""
    entry = provider_by_id(provider)
    if entry is None:
        return False
    raw = env.get(barge_in_env_key(provider), "true" if entry.barge_in_default else "")
    return parse_bool_value(raw) is True


# read_barge_in_enabled runs once per turn-open on jasper-voice's event loop.
# Keyed on mtime+size, the steady state is a single os.stat instead of a full
# read that a stalled /var/lib could hold up.
_ENV_FILE_STATE_CACHE: dict[str, tuple[tuple[int, int], object]] = {}


def _read_env_file_state_mtime_cached(path: str):
    try:
        st = os.stat(path)
    except OSError:
        # The uncached reader returns its fail-soft EnvFileState (not loaded).
        _ENV_FILE_STATE_CACHE.pop(path, None)
        return read_env_file_state(path)
    key = (st.st_mtime_ns, st.st_size)
    cached = _ENV_FILE_STATE_CACHE.get(path)
    if cached is not None and cached[0] == key:
        return cached[1]
    state = read_env_file_state(path)
    _ENV_FILE_STATE_CACHE[path] = (key, state)
    return state


def read_barge_in_enabled(provider: str, path: str | None = None) -> bool:
    """Read the saved barge-in toggle fresh, using the catalog default when unset."""
    if provider not in VALID_PROVIDER_IDS:
        return False
    file_state = _read_env_file_state_mtime_cached(_resolve_path(path))
    if not file_state.loaded:
        return resolve_barge_in_enabled(provider, {})
    return resolve_barge_in_enabled(provider, file_state.values)
