# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The tuning programs' names and the one speller of their calls (ADR-0460). A leaf: it imports no tuning module."""
from __future__ import annotations

import shlex
from collections.abc import Sequence

#: Installed console-script paths, not bare names: an SSH session gets no
#: ``EnvironmentFile=`` and /opt/jasper/.venv is not on the default PATH.
BIN = "/opt/jasper/.venv/bin"

#: The one tuning program (ADR-0460).
TUNE = "jts-tune"

#: The first step of the rear stage, and why: a pair take is optional (ADR-0479).
FIT_REAR: tuple[tuple[str, ...], str] = (("fit", "rear", "--out", "<document.json>"),
                                         "computes the rear stage from the declared cabinet; no microphone")

#: Each declared geometry field's ``setup geometry set`` flag, its placeholder, and what the person measures for it.
GEOMETRY_FLAGS = {
    "speaker_height_m": ("--speaker-height-m", "<m>", "speaker acoustic-centre height, from the floor"),
    "mic_height_m": ("--mic-height-m", "<m>", "microphone capsule height, from the floor"),
    "distance_m": ("--distance-m", "<m>", "horizontal distance from the speaker's acoustic centre to the microphone capsule"),
    "ceiling_height_m": ("--ceiling-height-m", "<m>", "ceiling height"),
    "cabinet_back_wall_m": ("--cabinet-back-wall-mm", "<mm>", "gap from the cabinet's rear-panel centre to the wall behind it"),
    "cabinet_depth_m": ("--cabinet-depth-mm", "<mm>", "cabinet depth, rear panel to front panel"),
    "cabinet_width_m": ("--cabinet-width-mm", "<mm>", "cabinet outside width"),
    "cabinet_height_m": ("--cabinet-height-mm", "<mm>", "cabinet outside height"),
    "toe_in_degrees": ("--toe-in-degrees", "<degrees>", "toe-in angle from the wall normal, where 0 faces straight away"),
    "side_wall_m": ("--side-wall-m", "<m>", "speaker to the nearest side wall"),
}


def program_call(program: str, *words: str, installed: bool = False) -> str:
    """How a call of ``program`` is spelled; ``installed`` spells it as an SSH session runs it."""
    return shlex.join([*(("sudo", f"{BIN}/{program}") if installed else (program,)), *words])


def tune_call(*words: str, installed: bool = False) -> str:
    """How a ``jts-tune`` call is spelled (see :func:`program_call`)."""
    return program_call(TUNE, *words, installed=installed)


def geometry_set_words(missing: Sequence[str]) -> tuple[str, ...]:
    """The ``setup geometry set`` call that asks for each ``missing`` field."""
    return (TUNE, "setup", "geometry", "set",
            *(word for name, (*words, _) in GEOMETRY_FLAGS.items() if name in missing for word in words))


def geometry_person(missing: Sequence[str]) -> str:
    """What the person measures for that call."""
    return f"measure: {'; '.join(what for name, (*_, what) in GEOMETRY_FLAGS.items() if name in missing)}"
