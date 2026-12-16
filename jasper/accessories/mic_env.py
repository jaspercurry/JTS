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

from jasper.platform.env_load import ACCESSORY_MIC_ENV_FILE as DEFAULT_ACCESSORY_MIC_ENV_FILE



def adapter_plan_path(env_file: str) -> str:
    """jasper-input's adapter plan, which lives beside the armed file."""
    return os.path.join(os.path.dirname(env_file), "accessory-adapters.env")


DEFAULT_ACCESSORY_ADAPTER_PLAN_FILE = adapter_plan_path(DEFAULT_ACCESSORY_MIC_ENV_FILE)
ADAPTER_PLAN_HEADER = (
    "# Single writer: jasper-accessory-reconcile (ADR-0372). "
    "Read by jasper-input.\n"
)

# Must match the key jasper/voice/config.py parses into Config.manual_mic_sources.
MANUAL_MIC_SOURCES_KEY = "JASPER_MANUAL_MIC_SOURCES"


class ManualMicSourcesError(ValueError):
    """The published file exists and was read, but its content is not parsable.

    A ``ValueError`` subclass on purpose: display surfaces
    (``jasper.voice.mic_presence``) already degrade the whole "I could not determine
    the accessory half" family to "no accessory" behind one
    ``except (OSError, UnicodeDecodeError, ValueError)``, so they need no edit
    to keep never raising. The gate writer, which must tell the two apart, does
    not catch it.
    """


def accessory_mic_env_path() -> str:
    """Resolved accessory-mic env path (env override wins, for tests)."""
    return os.environ.get(
        "JASPER_ACCESSORY_MIC_ENV_FILE",
        DEFAULT_ACCESSORY_MIC_ENV_FILE,
    )


def render_manual_mic_env(sources: Mapping[str, str], *, header: str = "") -> str:
    """The exact file body for ``sources`` — empty string means "no file".

    Empty sources render to ``""`` rather than an empty assignment: the writer
    unlinks the file instead, so a reader never sees a published key with no
    value.
    """
    if not sources:
        return ""
    value = ",".join(
        f"{source}={device}" for source, device in sorted(sources.items())
    )
    return f"{header}{MANUAL_MIC_SOURCES_KEY}={value}\n"


def parse_manual_mic_sources(body: str) -> tuple[str, ...]:
    """Source ids in ``body``, or ``()`` when it publishes none.

    Raises ``ManualMicSourcesError`` when the key IS present with a value that
    does not parse exactly. That is a different fact from "publishes none", and
    the caller that writes the gate marker says which one it saw out loud.

    Mirrors ``jasper.voice.config._env_mapping``'s validation — same three
    conditions, same three messages — so this reader and the daemon's own
    parser can never disagree about whether a file is usable *or about why*.
    An absent key, an empty value, and a value of only separators all publish
    nothing without raising: those are answers, not failures.
    """
    raw: str | None = None
    for line in body.splitlines():
        line = line.strip()
        if line.startswith(f"{MANUAL_MIC_SOURCES_KEY}="):
            # Last assignment wins, mirroring systemd EnvironmentFile=.
            raw = line[len(MANUAL_MIC_SOURCES_KEY) + 1:].strip()
    if raw is None:
        return ()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1]
    ids: list[str] = []
    for part in raw.replace("\n", ",").split(","):
        item = part.strip()
        if not item:
            continue
        key, separator, value = item.partition("=")
        key = key.strip()
        value = value.strip()
        if not separator or not key or not value:
            raise ManualMicSourcesError(
                f"{MANUAL_MIC_SOURCES_KEY} entries must be source_id=device, "
                "separated by commas"
            )
        if any(ch.isspace() for ch in key):
            raise ManualMicSourcesError(
                f"{MANUAL_MIC_SOURCES_KEY} source ids must not contain whitespace"
            )
        if key in ids:
            raise ManualMicSourcesError(
                f"{MANUAL_MIC_SOURCES_KEY} contains duplicate source id {key!r}"
            )
        ids.append(key)
    return tuple(ids)


def read_accessory_mic_sources(path: str | None = None) -> tuple[str, ...]:
    """Source ids currently published by ``jasper-accessory-reconcile``.

    Read FRESH from disk on every call, never from ``os.environ``: the status
    daemons (``jasper-control``, ``jasper-doctor``) load their environment once
    at start and are not restarted when a remote is paired or forgotten, so a
    cached value goes stale exactly when it matters.

    Three outcomes, deliberately NOT collapsed into one. Every one of them
    parks voice, so the *verdict* is the same; the *fact* is not, and the fact
    is what reaches an operator through the doctor headline:

    * **No file, or a file that publishes nothing** → ``()``. A real answer: no
      accessory microphone is paired.
    * **A file that exists but cannot be read** (``EACCES``, ``EIO``,
      undecodable bytes) → the ``OSError``/``UnicodeDecodeError``
      **propagates**. "I could not look" is not "I looked and there is
      nothing".
    * **A file that reads but does not parse** → ``ManualMicSourcesError``.
      "I read it and it is corrupt" is not "no remote is paired" either — and
      that collapse is the one that told an operator no remote was paired while
      a file naming their remote sat on disk.

    Display surfaces that must never raise (``jasper.voice.mic_presence``) catch all
    three themselves and degrade to ``()``.
    """
    target = path or accessory_mic_env_path()
    try:
        with open(target, encoding="utf-8") as handle:
            body = handle.read()
    except FileNotFoundError:
        return ()
    return parse_manual_mic_sources(body)

