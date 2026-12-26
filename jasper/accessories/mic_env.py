# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Accessory push-to-talk mic sources: the published env file's path and format.

``jasper-accessory-reconcile`` is the one writer; jasper-voice and the voice
input gate read it. The file is the accessory verdict: readers must not
re-derive it from BlueZ. ``accessory-adapters.env`` leads the armed file in
both directions, so no source is armed before its producer runs (issue #3346).
A malformed file raises, as the daemon's parser does, and never opens the gate.
"""
from __future__ import annotations

import os
from collections.abc import Mapping

from jasper.platform.env_file import parse_env_mapping
from jasper.platform.env_load import ACCESSORY_MIC_ENV_FILE as DEFAULT_ACCESSORY_MIC_ENV_FILE


def adapter_plan_path(env_file: str) -> str:
    """jasper-input's adapter plan, which lives beside the armed file."""
    return os.path.join(os.path.dirname(env_file), "accessory-adapters.env")


DEFAULT_ACCESSORY_ADAPTER_PLAN_FILE = adapter_plan_path(DEFAULT_ACCESSORY_MIC_ENV_FILE)
ADAPTER_PLAN_HEADER = (
    "# Single writer: jasper-accessory-reconcile (ADR-0372). "
    "Read by jasper-input.\n"
)

MANUAL_MIC_SOURCES_KEY = "JASPER_MANUAL_MIC_SOURCES"


class ManualMicSourcesError(ValueError):
    """The published value was read, but it is not parsable.

    A ``ValueError`` subclass, so display surfaces such as
    ``jasper.voice.mic_presence`` degrade it to "no accessory" with their
    ``except (OSError, UnicodeDecodeError, ValueError)``.
    """


def accessory_mic_env_path() -> str:
    """The env override wins, for tests."""
    return os.environ.get(
        "JASPER_ACCESSORY_MIC_ENV_FILE",
        DEFAULT_ACCESSORY_MIC_ENV_FILE,
    )


def render_manual_mic_env(sources: Mapping[str, str], *, header: str = "") -> str:
    """The exact file body for ``sources``; "" means "no file": the writer unlinks
    it, so a reader never sees a published key with no value."""
    if not sources:
        return ""
    value = ",".join(
        f"{source}={device}" for source, device in sorted(sources.items())
    )
    return f"{header}{MANUAL_MIC_SOURCES_KEY}={value}\n"


def parse_manual_mic_value(raw: str) -> dict[str, str]:
    """``source_id=device`` pairs from the key's value; empty when it holds none."""
    sources: dict[str, str] = {}
    for part in raw.replace("\n", ",").split(","):
        item = part.strip()
        if not item:
            continue
        key, _, device = (field.strip() for field in item.partition("="))
        if not key or not device:
            raise ManualMicSourcesError(
                f"{MANUAL_MIC_SOURCES_KEY} entries must be source_id=device, "
                "separated by commas"
            )
        if any(ch.isspace() for ch in key):
            raise ManualMicSourcesError(
                f"{MANUAL_MIC_SOURCES_KEY} source ids must not contain whitespace"
            )
        if key in sources:
            raise ManualMicSourcesError(
                f"{MANUAL_MIC_SOURCES_KEY} contains duplicate source id {key!r}"
            )
        sources[key] = device
    return sources


def parse_manual_mic_sources(body: str) -> tuple[str, ...]:
    """Source ids in the env file ``body``; ``()`` when it publishes none."""
    return tuple(parse_manual_mic_value(
        parse_env_mapping(body).get(MANUAL_MIC_SOURCES_KEY, ""),
    ))


def read_accessory_mic_sources(path: str | None = None) -> tuple[str, ...]:
    """Source ids currently published by ``jasper-accessory-reconcile``.

    Read FRESH from disk on every call, never from ``os.environ``:
    ``jasper-control`` is not restarted when a remote is paired or forgotten.

    No file, or a file that publishes nothing, is ``()``: no accessory microphone
    is paired. A file that cannot be read raises
    ``OSError``/``UnicodeDecodeError``, and one that does not parse raises
    ``ManualMicSourcesError``. All three park voice, but the doctor must report
    which one it was.
    """
    target = path or accessory_mic_env_path()
    try:
        with open(target, encoding="utf-8") as handle:
            body = handle.read()
    except FileNotFoundError:
        return ()
    return parse_manual_mic_sources(body)

