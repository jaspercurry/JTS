# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.multiroom import role_stash


def test_role_stash_round_trip(tmp_path):
    path = str(tmp_path / "grouping-prior-camilla.txt")
    assert role_stash.read_stash(path) is None  # missing file -> None, no raise
    role_stash.write_stash("/var/lib/camilladsp/configs/sound_current.yml", path)
    assert role_stash.read_stash(path) == "/var/lib/camilladsp/configs/sound_current.yml"
    role_stash.clear_stash(path)
    assert role_stash.read_stash(path) is None
    role_stash.clear_stash(path)  # idempotent
