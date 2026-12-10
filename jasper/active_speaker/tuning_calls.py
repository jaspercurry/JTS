# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The tuning programs' names and the one speller of their calls (ADR-0460). A leaf: it imports no tuning module."""
from __future__ import annotations

import shlex

#: Installed console-script paths, not bare names: an SSH session gets no
#: ``EnvironmentFile=`` and /opt/jasper/.venv is not on the default PATH.
BIN = "/opt/jasper/.venv/bin"

#: The one tuning program (ADR-0460).
TUNE = "jts-tune"
#: The tuning programs not yet moved into ``jts-tune`` (plan #6400): each name is said here only.
PRESCRIBER = "jasper-crossover-prescriber"
ROUND = "jasper-round"


def program_call(program: str, *words: str, installed: bool = False) -> str:
    """How a call of ``program`` is spelled; ``installed`` spells it as an SSH session runs it."""
    return shlex.join([*(("sudo", f"{BIN}/{program}") if installed else (program,)), *words])


def tune_call(*words: str, installed: bool = False) -> str:
    """How a ``jts-tune`` call is spelled (see :func:`program_call`)."""
    return program_call(TUNE, *words, installed=installed)
