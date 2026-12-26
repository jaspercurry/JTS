#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Rewrite the UAC2 gadget module's AudioStreaming interface strings.

Stdlib only, no ``jasper`` import: this runs under ``/usr/bin/python3`` in
``jasper-usbgadget``'s ``ExecStartPre``, before the venv is guaranteed usable.

``drivers/usb/gadget/function/f_uac2.c`` hardcodes these alt-setting strings::

    STR_AS_OUT_ALT0 = "Playback Inactive"   (17 chars)
    STR_AS_OUT_ALT1 = "Playback Active"     (15 chars)
    STR_AS_IN_ALT0  = "Capture Inactive"    (16 chars)
    STR_AS_IN_ALT1  = "Capture Active"      (14 chars)

macOS shows this string as the device name, in preference to ``iProduct``. On
Raspberry Pi OS Trixie's 6.12 kernel configfs exposes every other gadget string
but not these, so the compiled module is the only lever. The bytes are
overwritten in place, with the length of each region kept.

The search is by the null-terminated token, not by offset, so it survives a
move between kernel builds. If a kernel renames a string, the token is reported
missing and the caller keeps the stock module: only the name is lost.

Each direction's idle/streaming pair carries one label, so that macOS does not
flicker between names when a stream opens.
"""

from __future__ import annotations

import sys

# The trailing NUL makes the match exact ("Playback Active" is not a substring
# of "Playback Inactive"). The slot to overwrite is the token *including* that
# NUL, never one byte more, or the next string is damaged.
_PRIMARY = b"Playback Inactive\x00"   # alt0 — the idle label macOS shows
_SECONDARY = b"Playback Active\x00"    # alt1 — streaming label
_CAPTURE_PRIMARY = b"Capture Inactive\x00"
_CAPTURE_SECONDARY = b"Capture Active\x00"
_PLAYBACK_TARGETS = (_PRIMARY, _SECONDARY)
_CAPTURE_TARGETS = (_CAPTURE_PRIMARY, _CAPTURE_SECONDARY)
_TARGETS = _PLAYBACK_TARGETS + _CAPTURE_TARGETS

# The shortest slot ("Capture Active") without its terminating NUL.
MAX_NAME_BYTES = 14
MIC_SUFFIX = " Mic"

DEFAULT_NAME = "JTS"

# The charset of jasper/identity/speaker_name.py. Applied here again, so that a
# speaker_name.env edited by hand cannot put control or non-ASCII bytes into a
# USB string descriptor.
_ALLOWED = set(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 .,'&()+-_#"
)


def sanitize_name(name: str) -> str:
    """Reduce ``name`` to the allowed charset and ``MAX_NAME_BYTES``.

    Returns ``DEFAULT_NAME`` if nothing usable remains.
    """
    cleaned = "".join(ch for ch in (name or "") if ch in _ALLOWED)
    cleaned = " ".join(cleaned.split())  # collapse runs of whitespace
    cleaned = cleaned[:MAX_NAME_BYTES].strip()
    return cleaned or DEFAULT_NAME


def microphone_name(name: str) -> str:
    """Return ``<speaker name> Mic`` within the USB slot limit.

    A long name is shortened, never the suffix: the host must always show which
    device is the input.
    """

    base = sanitize_name(name)
    base_limit = MAX_NAME_BYTES - len(MIC_SUFFIX)
    base = base[:base_limit].rstrip()
    if not base:  # pragma: no cover - DEFAULT_NAME always fits defensively
        base = DEFAULT_NAME[:base_limit].rstrip()
    return f"{base}{MIC_SUFFIX}"


class PatchResult:
    """Outcome of a patch attempt.

    ``ok`` is True only when all four alt-setting strings were replaced exactly
    once; a partial patch must not be published.
    """

    def __init__(
        self, blob: bytes, name: str, mic_name: str,
        replaced, missing, ambiguous,
    ):
        self.blob = blob
        self.name = name
        self.mic_name = mic_name
        self.replaced = replaced
        self.missing = missing
        self.ambiguous = ambiguous

    @property
    def ok(self) -> bool:
        return (
            len(self.replaced) == len(_TARGETS)
            and not self.missing
            and not self.ambiguous
        )


def patch_module_bytes(blob: bytes, name: str) -> PatchResult:
    """Return a copy with output set to ``name`` and input to ``name + ' Mic'``.

    A token that occurs zero or several times is reported in
    ``missing``/``ambiguous`` and left untouched, never guessed.
    """
    safe = sanitize_name(name)
    mic_safe = microphone_name(name)
    out = bytearray(blob)
    replaced, missing, ambiguous = [], [], []

    for token in _TARGETS:
        replacement = mic_safe if token in _CAPTURE_TARGETS else safe
        name_bytes = replacement.encode("ascii")
        label = token.rstrip(b"\x00").decode()
        # Search the stock blob, not the mutated output: a Speaker Name can equal
        # another stock label ("Capture Active") and then look ambiguous.
        first = blob.find(token)
        if first == -1:
            missing.append(label)
            continue
        if blob.find(token, first + 1) != -1:
            ambiguous.append(label)
            continue
        slot = len(token)  # chars + the trailing NUL we may consume
        # Both labels fit the shortest token, so a terminating NUL always fits.
        padded = name_bytes + b"\x00" * (slot - len(name_bytes))
        out[first : first + slot] = padded
        replaced.append(label)

    # The caller's check before it publishes is "same size as stock": another
    # size would mean another ELF layout and a module that cannot load.
    if len(out) != len(blob):  # pragma: no cover - defensive
        raise AssertionError(
            f"patch changed module size {len(blob)} -> {len(out)}"
        )
    return PatchResult(
        bytes(out), safe, mic_safe, replaced, missing, ambiguous,
    )


def _main(argv) -> int:
    """CLI: ``uac2_name_patch.py <raw-stock.ko> <name> <out.ko>``.

    ``raw-stock.ko`` is a decompressed module. ``out.ko`` is written only when all
    four strings were replaced. One summary line goes to stdout.

    Exit codes: 0 = complete patch; 3 = incomplete patch (keep the stock module);
    2 = usage or IO error.
    """
    if len(argv) != 4:
        print("usage: uac2_name_patch.py <raw-stock.ko> <name> <out.ko>",
              file=sys.stderr)
        return 2
    stock_path, name, out_path = argv[1], argv[2], argv[3]
    try:
        blob = open(stock_path, "rb").read()
    except OSError as exc:
        print(f"error reading {stock_path}: {exc}", file=sys.stderr)
        return 2

    res = patch_module_bytes(blob, name)
    # `applied_name`, because the caller's own event line already has `name=`.
    summary = (
        f"applied_name={res.name!r} "
        f"applied_mic_name={res.mic_name!r} "
        f"replaced={','.join(res.replaced) or '-'} "
        f"missing={','.join(res.missing) or '-'} "
        f"ambiguous={','.join(res.ambiguous) or '-'}"
    )
    print(summary)

    if not res.ok:
        return 3
    try:
        with open(out_path, "wb") as fh:
            fh.write(res.blob)
    except OSError as exc:
        print(f"error writing {out_path}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
