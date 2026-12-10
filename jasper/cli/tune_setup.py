# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune setup``: the rare facts a run needs first, the microphone's calibration and where the speaker and
microphone stand, and what Save to speaker would apply (ADR-0460)."""
from __future__ import annotations

import argparse

from . import basic_profile, declare_geometry, mic_calibration

VERB = "setup"
#: The setup verbs, by their last word, that read none of the speaker's local state.
NO_STATE_VERBS = ("models", "profile")


def add_parser(sub: argparse._SubParsersAction) -> None:
    setup = sub.add_parser(VERB, help="first-time steps: the microphone's calibration, the rig geometry, and what "
                                      "Save to speaker applies")
    parts = setup.add_subparsers(dest="setup_part", required=True)
    for module in (mic_calibration, declare_geometry, basic_profile):
        module.add_parser(parts)
