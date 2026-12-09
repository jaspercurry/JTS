# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What a test says the speaker IS, before it says anything about measuring it.
"""

from __future__ import annotations

#: The two roles a v2 session designs across. The engine is a 2-way flow.
ROLE_WOOFER = "woofer"
ROLE_TWEETER = "tweeter"
ROLES = (ROLE_WOOFER, ROLE_TWEETER)

#: The crossover corner these declarations are built around, in Hz.
FC_HZ = 1600.0

#: Each role's usable band, in Hz. The tweeter's floor sits well under
#: :data:`FC_HZ` so a fixture speaker is never asked to cross below it.
ROLE_BANDS_HZ = {
    ROLE_WOOFER: (150.0, 6000.0),
    ROLE_TWEETER: (300.0, 20000.0),
}

#: Per-role peak cap, dBFS. The tweeter's is far below the woofer's because a
#: compression driver behind a horn needs it to be, and a fixture that made
#: them equal would let a test pass a stimulus plan no real speaker would.
DRIVER_CAPS_DBFS = {
    ROLE_WOOFER: 0.0,
    ROLE_TWEETER: -65.0,
}

#: The ONE declared fader level a session measures at, dB. Ruling S8's recipe
#: turns on it being one: *same drive voltage across every per-driver
#: measurement, no gain touched between them.* Under 0 dB, which is the
#: hearing clamp the engine never relaxes.
SESSION_VOLUME_DB = -20.0

#: The horizontal walk a fixture session takes, in signed whole degrees.
#: Negative is LEFT of the design axis as seen from the microphone looking at
#: the speaker — ``spatial.PositionGeometry``'s frame, quoted not re-decided.
WALK_DEG = (-22, 0, 22)

#: What the mover was told, one per :data:`WALK_DEG` entry. Carried because
#: MS-17 puts the prompt on the shared record shape whichever mover satisfied
#: the precondition — an arm-driven record keeps the field rather than growing
#: a second shape.
WALK_PROMPTS = (
    "stand 22 degrees left of the mark",
    "stand at the mark",
    "stand 22 degrees right of the mark",
)

#: A speaker identity and a session identity, so a record's provenance fields
#: are distinguishable in an assertion rather than all being "".
SPEAKER_ID = "twin-speaker"
SESSION_ID = "twin-session"

#: A graph fingerprint. Provenance on a record, never a gate — the engine
#: accepts ``""`` from a host that cannot name its graph, and a test that wants
#: to exercise that path passes ``""`` rather than needing a second constant.
GRAPH_FINGERPRINT = "twin-graph-0001"
