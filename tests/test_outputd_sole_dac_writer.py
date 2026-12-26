# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pin the README invariant: ``jasper-outputd`` is the only normal writer to
the physical DAC.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SYSTEMD_DIR = REPO / "deploy" / "systemd"
RUST_DIR = REPO / "rust"

# The one ALSA PCM alias that the outputd topology wires to the physical DAC
# (``type hw; card <detected>`` — see deploy/lib/jasper-asound-render.sh).
PHYSICAL_DAC_PCM = "outputd_dac"

# The retired pre-outputd rollback alias for the same physical card
# (``pcm.jasper_out`` → ``hw:CARD=<dongle>,DEV=0``, removed from the ALSA
# template by issue #2240). No longer defined, but the name must stay unwired
# from every daemon forever: wiring it back in would create a second writer
# to the physical sink. Matched at a word boundary so it never collides with
# the ``jasper-outputd`` unit name or ``JASPER_OUTPUTD_`` env prefix.
ROLLBACK_DAC_PCM_RE = re.compile(r"\bjasper_out\b")


def _non_comment_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def _unit_text(name: str) -> str:
    return (SYSTEMD_DIR / name).read_text()


def _all_units() -> dict[str, str]:
    return {p.name: p.read_text() for p in sorted(SYSTEMD_DIR.glob("*.service"))}


def test_only_outputd_names_the_physical_dac():
    """jasper-outputd opens ``outputd_dac`` by a constant in its own source. No
    unit names it, so no other daemon can be pointed at the card from there, and
    no other Rust daemon names it either.
    """
    units = _all_units()
    assert units, "expected shipped systemd units under deploy/systemd/"
    assert not {
        name
        for name, text in units.items()
        if any(PHYSICAL_DAC_PCM in line for line in _non_comment_lines(text))
    }

    sources = {
        path.relative_to(RUST_DIR): path.read_text()
        for path in RUST_DIR.glob("*/src/**/*.rs")
    }
    assert {
        path.parts[0]
        for path, text in sources.items()
        if f'"{PHYSICAL_DAC_PCM}"' in text
    } == {"jasper-outputd"}
    assert (
        f'pub const DAC_PCM: &str = "{PHYSICAL_DAC_PCM}";'
        in sources[Path("jasper-outputd/src/config.rs")]
    )


def test_rollback_dac_alias_is_wired_into_no_unit():
    """``pcm.jasper_out`` (the pre-outputd rollback alias for the raw physical
    card, retired from the ALSA template by issue #2240) must never be wired
    into any daemon unit — a name denylist that outlives the alias itself.
    """
    offenders = {
        name
        for name, text in _all_units().items()
        if any(ROLLBACK_DAC_PCM_RE.search(line) for line in _non_comment_lines(text))
    }
    assert not offenders, (
        "rollback alias 'jasper_out' must not be wired into any systemd unit; "
        f"found in: {sorted(offenders)}"
    )


def test_voice_routes_assistant_audio_through_a_socket_not_the_dac():
    """jasper-voice hands assistant TTS/cues to a local socket transport
    (fan-in solo, outputd when bonded) — the "voice/cues route through
    fan-in/outputd sockets, not the DAC" half of the invariant.
    """
    non_comment = "\n".join(_non_comment_lines(_unit_text("jasper-voice.service")))
    # The socket endpoint lives under a daemon runtime dir, never a hw device.
    socket_line = next(
        (
            line
            for line in non_comment.splitlines()
            if "JASPER_TTS_OUTPUTD_SOCKET=" in line
        ),
        None,
    )
    assert socket_line is not None, "voice must set JASPER_TTS_OUTPUTD_SOCKET"
    assert "/run/jasper-fanin/" in socket_line or "/run/jasper-outputd/" in socket_line, (
        f"voice TTS socket must be a fan-in/outputd runtime socket: {socket_line.strip()!r}"
    )
    assert PHYSICAL_DAC_PCM not in socket_line
