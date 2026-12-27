# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

import pytest

from jasper.route import ring_assets
from jasper.fanin.ring_header import MAX_RING_CHANNELS
from jasper.fanin.coupling import DEFAULT_OUTPUTD_RING_SLOTS, RING_SLOT_FRAMES
from tests.ring_abi import ring_abi

RING_ABI = ring_abi()


def test_asset_path_constants_match_p1_ship_locations():
    # These MUST match what P1's ring-platform.sh installs / the conf.d ships.
    assert ring_assets.RING_IOPLUG_SO == "libasound_module_pcm_jts_ring.so"
    assert ring_assets.RING_CONF_D == "/etc/alsa/conf.d/60-jts-ring.conf"
    assert ring_assets.RING_SHM_DIR == "/dev/shm/jts-ring"
    assert ring_assets.RING_ALSA_PLUGIN_DIR == "/usr/lib/aarch64-linux-gnu/alsa-lib"
    assert ring_assets.ring_ioplug_so_path().endswith(
        "/alsa-lib/libasound_module_pcm_jts_ring.so"
    )


@pytest.mark.parametrize("absent", [(), ("so",), ("conf",), ("shm",), ("so", "conf", "shm")])
def test_each_absent_asset_is_named_and_none_is_created(monkeypatch, tmp_path, absent):
    conf, shm = tmp_path / "60-jts-ring.conf", tmp_path / "jts-ring"
    monkeypatch.setattr(ring_assets, "RING_ALSA_PLUGIN_DIR", str(tmp_path))
    monkeypatch.setattr(ring_assets, "RING_CONF_D", str(conf))
    monkeypatch.setattr(ring_assets, "RING_SHM_DIR", str(shm))
    paths = {"so": tmp_path / ring_assets.RING_IOPLUG_SO, "conf": conf, "shm": shm}
    for name in set(paths) - set(absent):
        paths[name].mkdir() if name == "shm" else paths[name].touch()

    missing = ring_assets.missing_ring_assets()

    assert len(missing) == len(absent)
    assert all(str(paths[name]) in line for name, line in zip(absent, missing))
    assert {name for name, path in paths.items() if not path.exists()} == set(absent)


def test_python_ring_constants_match_the_generated_abi():
    assert RING_SLOT_FRAMES == RING_ABI["ring_slot_frames"]
    assert DEFAULT_OUTPUTD_RING_SLOTS == RING_ABI["ring_slots"]
    assert MAX_RING_CHANNELS == RING_ABI["max_ring_channels"]
    assert ring_assets.RING_WRITER_LOCK_SUFFIX == RING_ABI["writer_lock_suffix"]
