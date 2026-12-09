# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Contracts for the DAC-content return ring platform (#3118, PR-1).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from jasper.dsp_control import ring_conf
from jasper.dsp_control.fanin_coupling import RING_SLOT_FRAMES
from jasper.multiroom.dac_content_ring import (
    DAC_CONTENT_RING_CHANNELS,
    DAC_CONTENT_RING_CONF_D,
    DAC_CONTENT_RING_FILE,
    DAC_CONTENT_RING_FORMAT,
    DAC_CONTENT_RING_PCM,
    DAC_CONTENT_RING_PERIOD_FRAMES,
    DAC_CONTENT_RING_SLOTS,
)

# One owner for "how a jts_ring conf.d block is scanned" and for "how an int is
# read out of the C header": the grouping platform's test already owns both, and
# a second copy here would drift the first time either moved.
from tests.test_grouping_ring_platform import _c_define, _strip_conf_comments

# Same rule for "how a Rust declaration is read": the slot's own pin owns both
# helpers, so the anchoring that keeps a doc comment from satisfying them is
# written once.
from tests.ring_abi import ring_abi
from tests.test_ring_emitter_ioplug_negotiation import (
    _rust_declares_line,
    _rust_ring_slot_frames,
)

_REPO = Path(__file__).resolve().parents[1]
_DAC_CONTENT_CONF = _REPO / "deploy" / "alsa" / "conf.d" / "63-jts-ring-dac-content.conf"
_IOPLUG_C = _REPO / "c" / "jts-ring-ioplug" / "pcm_jts_ring.c"
_IOPLUG_H = _REPO / "c" / "jts-ring-ioplug" / "jts_ring_shm.h"
_RING_PLATFORM_SH = _REPO / "deploy" / "lib" / "install" / "ring-platform.sh"
_OUTPUTD_CONFIG_RS = _REPO / "rust" / "jasper-outputd" / "src" / "config.rs"
_OUTPUTD_DAC_CONTENT_RS = _REPO / "rust" / "jasper-outputd" / "src" / "dac_content.rs"

#: The one rate this box runs, as this file's timing claims spell it. Neither
#: the conf.d block nor the Python identity declares it — the ioplug inherits it
#: and every ring geometry takes it from `jasper_ring::RATE_HZ` — so it is
#: spelled here once and pinned against the generated ring ABI below.
_RING_RATE_HZ = 48_000
RING_ABI = ring_abi()


def _read(path: Path) -> str:
    assert path.exists(), f"source not present: {path}"
    return path.read_text(encoding="utf-8")


def _rust_production_half(path: Path) -> str:
    """A Rust source with its ``#[cfg(test)]`` module cut off.
    """
    return re.split(
        r"^#\[cfg\(test\)\]", _read(path), maxsplit=1, flags=re.MULTILINE
    )[0]


# --- T-1: the conf.d is a block the ioplug can parse ------------------------


def test_the_dac_content_confd_declares_exactly_one_pcm_and_it_is_the_return_ring():
    """One file, one block, and its name is the one Python hands consumers.
    """
    conf = _read(_DAC_CONTENT_CONF)
    declared = re.findall(r"^\s*pcm\.([A-Za-z0-9_]+)\s*\{", conf, re.MULTILINE)
    assert declared == [DAC_CONTENT_RING_PCM], (
        f"{_DAC_CONTENT_CONF.name} must declare exactly pcm.{DAC_CONTENT_RING_PCM}; "
        f"found {declared}"
    )
    # The conf.d path this file installs to is the one Python names.
    assert DAC_CONTENT_RING_CONF_D == f"/etc/alsa/conf.d/{_DAC_CONTENT_CONF.name}"


def test_the_dac_content_confd_is_structurally_one_block_and_nothing_else():
    """Catches MALFORMATION and the ALIAS form, which key names cannot.
    """
    stripped = _strip_conf_comments(_read(_DAC_CONTENT_CONF))
    assert stripped.count('"') % 2 == 0, (
        f"{_DAC_CONTENT_CONF.name} has an odd number of double quotes — an "
        "unterminated string makes the whole drop-in unparseable"
    )
    assert stripped.count("{") == stripped.count("}") == 1, (
        f"{_DAC_CONTENT_CONF.name} must be exactly one unnested PCM block; found "
        f"{stripped.count('{')} '{{' and {stripped.count('}')} '}}'. A stray "
        "brace makes alsa-lib fail to parse the directory on every PCM open."
    )
    prefix = stripped[: stripped.index("{")].strip()
    suffix = stripped[stripped.index("}") + 1 :].strip()
    assert prefix == f"pcm.{DAC_CONTENT_RING_PCM}", (
        f"the only thing before the block may be `pcm.{DAC_CONTENT_RING_PCM}`; "
        f"found {prefix!r}"
    )
    assert suffix == "", (
        f"nothing may follow the block; found {suffix!r}. An ALSA alias line "
        "here declares no braces, so the block-shaped guards cannot see it — "
        "and this file sorts after 60-/61-/62-, so it would win."
    )


def test_the_dac_content_confd_uses_only_keys_the_ioplug_accepts():
    """Every key in the block is one the C parser handles, derived from the C.
    """
    accepted = set(re.findall(r'strcmp\(id,\s*"([A-Za-z0-9_]+)"\)', _read(_IOPLUG_C)))
    assert {
        "path",
        "period_frames",
        "n_slots",
        "format",
        "channels",
        "pace_nominal",
        "type",
    } <= accepted, (
        "the ioplug key scan found an implausibly small set — the parse loop's "
        f"shape has changed and this derivation needs re-deriving: {sorted(accepted)}"
    )

    conf = _read(_DAC_CONTENT_CONF)
    body = conf[conf.index("{") + 1 : conf.rindex("}")]
    used = {
        m.group("key")
        for m in re.finditer(r"^\s*(?P<key>[A-Za-z0-9_]+)\s+\S", body, re.MULTILINE)
    }
    assert used <= accepted, (
        f"{_DAC_CONTENT_CONF.name} declares key(s) the ioplug refuses at open with "
        f"-EINVAL: {sorted(used - accepted)}. Accepted: {sorted(accepted)}"
    )
    # `type jts_ring` is what resolves the block to the plugin at all.
    assert re.search(r"^\s*type\s+jts_ring\s*$", body, re.MULTILINE), (
        f"{_DAC_CONTENT_CONF.name} must declare `type jts_ring`"
    )


def test_the_dac_content_ring_geometry_is_inside_the_plugins_bounds():
    """``n_slots`` and the slot BYTE size are range-checked by the C at open.
    """
    header = _read(_IOPLUG_H)
    min_slots = _c_define("JTS_RING_MIN_SLOTS", header)
    max_slots = _c_define("JTS_RING_MAX_SLOTS", header)
    assert min_slots <= DAC_CONTENT_RING_SLOTS <= max_slots, (
        f"n_slots={DAC_CONTENT_RING_SLOTS} is outside the ioplug's "
        f"{min_slots}..{max_slots} — the PCM would fail to open with -EINVAL"
    )
    assert DAC_CONTENT_RING_SLOTS == max_slots, (
        f"the DAC-content ring is specified at the plugin's slot ceiling "
        f"({max_slots}); it now reads {DAC_CONTENT_RING_SLOTS}. Raising the C "
        "ceiling does not automatically mean this ring should get deeper — "
        "re-decide it and move this line in the same commit."
    )

    bits = re.fullmatch(r"S(\d+)_LE", DAC_CONTENT_RING_FORMAT)
    assert bits is not None, (
        f"DAC_CONTENT_RING_FORMAT={DAC_CONTENT_RING_FORMAT!r} is not an S<bits>_LE token"
    )
    slot_bytes = (
        DAC_CONTENT_RING_PERIOD_FRAMES
        * DAC_CONTENT_RING_CHANNELS
        * (int(bits.group(1)) // 8)
    )
    max_slot_bytes = _c_define("JTS_RING_MAX_SLOT_BYTES", header)
    assert slot_bytes <= max_slot_bytes, (
        f"one slot is {slot_bytes} B, over the ioplug's {max_slot_bytes} B "
        "ceiling — the PCM would fail to open with -EINVAL"
    )


# --- T-2: one source of truth for the geometry and the wire -----------------


def _confd_field(key: str) -> str:
    """The single value the DAC-content block declares for ``key``.
    """

    readers = {
        "period_frames": lambda: ring_conf.ring_conf_period_frames(
            str(_DAC_CONTENT_CONF)
        ),
        "n_slots": lambda: ring_conf.ring_conf_n_slots(
            DAC_CONTENT_RING_PCM, str(_DAC_CONTENT_CONF)
        ),
        "channels": lambda: ring_conf.ring_conf_channels(
            DAC_CONTENT_RING_PCM, str(_DAC_CONTENT_CONF)
        ),
        "format": lambda: ring_conf.ring_conf_format(
            DAC_CONTENT_RING_PCM, str(_DAC_CONTENT_CONF)
        ),
    }
    value = readers[key]()
    assert value is not None, (
        f"{_DAC_CONTENT_CONF.name} declares no single `{key}` for "
        f"pcm.{DAC_CONTENT_RING_PCM} — absent, unreadable, or torn"
    )
    return str(value)


@pytest.mark.parametrize(
    ("key", "constant"),
    [
        ("period_frames", DAC_CONTENT_RING_PERIOD_FRAMES),
        ("n_slots", DAC_CONTENT_RING_SLOTS),
        ("channels", DAC_CONTENT_RING_CHANNELS),
        ("format", DAC_CONTENT_RING_FORMAT),
    ],
)
def test_the_confd_block_and_the_python_constants_agree(key, constant):
    """The ALSA file and :mod:`jasper.multiroom.dac_content_ring` are one fact.
    """
    assert _confd_field(key) == str(constant), (
        f"{_DAC_CONTENT_CONF.name}'s `{key}` and dac_content_ring.py disagree: "
        f"conf.d={_confd_field(key)!r} vs constant={constant!r}"
    )


def test_the_dac_content_ring_slot_is_the_boxs_ring_slot():
    """SLOT == READER PERIOD, and that period is the box's ring slot (#3656).
    """
    assert DAC_CONTENT_RING_PERIOD_FRAMES == RING_SLOT_FRAMES

    from jasper.audio_hardware.dac import all_profiles

    floors = {
        p.latency_floor.outputd_period_frames
        for p in all_profiles()
        if p.latency_floor is not None
    }
    assert floors == {RING_SLOT_FRAMES}, (
        f"a DAC profile declares an outputd period outside {RING_SLOT_FRAMES}: "
        f"{sorted(floors)}. The return ring's slot is that period — re-decide "
        "this ring's geometry in the same commit."
    )


@pytest.mark.parametrize(
    ("rust_const", "rust_type", "constant"),
    [
        ("DEFAULT_DAC_CONTENT_RING_PATH", "&str", DAC_CONTENT_RING_FILE),
        ("DAC_CONTENT_RING_SLOTS", "u32", DAC_CONTENT_RING_SLOTS),
    ],
)
def test_the_reader_side_rust_constants_agree_with_the_python_ones(
    rust_const, rust_type, constant
):
    """The THIRD declarer the module docstring names: outputd's Rust config.
    """
    literal = f'"{constant}"' if rust_type == "&str" else str(constant)
    needle = f"pub const {rust_const}: {rust_type} = {literal};"
    assert _rust_declares_line(_OUTPUTD_CONFIG_RS, needle), (
        f"{_OUTPUTD_CONFIG_RS.name} must spell `{needle}` as a declaration — "
        f"outputd's reader and jasper.multiroom.dac_content_ring disagree about "
        f"{rust_const}"
    )


def test_the_reader_side_period_is_read_from_the_shared_crate_not_respelled():
    """The PERIOD, unlike the path and the depth, is not spelled per daemon.
    """
    needle = "pub const DAC_CONTENT_RING_PERIOD_FRAMES: u32 = jasper_ring::RING_SLOT_FRAMES;"
    assert _rust_declares_line(_OUTPUTD_CONFIG_RS, needle), (
        f"{_OUTPUTD_CONFIG_RS.name} must spell `{needle}` as a declaration — the "
        "return ring's slot is READ from jasper-ring, never re-declared as a literal"
    )
    assert _rust_ring_slot_frames() == RING_SLOT_FRAMES, (
        "rust/jasper-ring/src/layout.rs must declare the slot equal to "
        f"{RING_SLOT_FRAMES}; without it the needle above resolves to nothing"
    )


def test_the_rust_ring_arm_opens_the_wire_python_and_the_confd_declare():
    """FORMAT and CHANNELS, pinned where the reader actually spells them.
    """
    calls = re.findall(
        r"ShmRingSource::new\(\s*[^,]+,\s*[^,]+,\s*(\d+),\s*SampleFormat::(\w+)\s*,",
        _rust_production_half(_OUTPUTD_DAC_CONTENT_RS),
    )
    assert len(calls) == 1, (
        f"{_OUTPUTD_DAC_CONTENT_RS.name} must build the ring reader exactly "
        f"once for this pin to guard it; found {len(calls)}. A second call "
        "site of the same shape would leave this checking only the first."
    )
    channels, sample_format = calls[0]
    assert int(channels) == DAC_CONTENT_RING_CHANNELS, (
        f"the reader opens {channels} channels where the conf.d block and "
        f"jasper.multiroom.dac_content_ring declare {DAC_CONTENT_RING_CHANNELS}"
    )
    assert sample_format.replace("_", "").lower() == (
        DAC_CONTENT_RING_FORMAT.replace("_", "").lower()
    ), (
        f"the reader opens SampleFormat::{sample_format} where the conf.d "
        f"block and jasper.multiroom.dac_content_ring declare "
        f"{DAC_CONTENT_RING_FORMAT}"
    )


def test_the_ring_readers_rate_is_the_one_rate_this_box_runs():
    """The RATE axis — the only one no declarer but the reader carries.
    """
    assert RING_ABI["rate_hz"] == _RING_RATE_HZ, (
        f"the ring ABI carries {RING_ABI['rate_hz']} Hz where this file's "
        f"timing claims are computed at {_RING_RATE_HZ} Hz"
    )


def test_the_dac_content_ring_asks_to_be_paced():
    """``pace_nominal 1``, for the same reason the grouping ring declares it.
    """
    conf = _read(_DAC_CONTENT_CONF)
    body = conf[conf.index("{") + 1 : conf.rindex("}")]
    assert re.search(r"^\s*pace_nominal\s+1\s*$", body, re.MULTILINE), (
        f"{_DAC_CONTENT_CONF.name} must declare `pace_nominal 1` — without it "
        "the return ring's writer is unpaced against a stalled or dead reader"
    )


def test_the_confd_path_key_is_the_ring_file_python_names():
    conf = _read(_DAC_CONTENT_CONF)
    m = re.search(r'^\s*path\s+"([^"]+)"\s*$', conf, re.MULTILINE)
    assert m is not None, f"{_DAC_CONTENT_CONF.name} declares no quoted `path`"
    assert m.group(1) == DAC_CONTENT_RING_FILE


# --- T-3: install coverage, and the deliberate rm -f membership -------------


def test_the_installer_ships_the_dac_content_confd():
    """Placed by the same helper as its three siblings, at the same mode.
    """
    platform = _read(_RING_PLATFORM_SH)
    assert "63-jts-ring-dac-content.conf" in platform
    assert re.search(
        r'install -m 0644 "\$\{dac_content_src\}" '
        r"/etc/alsa/conf\.d/63-jts-ring-dac-content\.conf",
        platform,
    ), (
        "the DAC-content ring PCM must be installed system-wide at 0644 so any "
        "user can resolve the name"
    )


def test_the_outputd_reader_unit_escalates_to_reboot():
    unit = _read(_REPO / "deploy" / "systemd" / "jasper-outputd.service")
    assert re.search(r"^StartLimitAction=reboot$", unit, re.MULTILINE), (
        "jasper-outputd no longer reboots on a start-limit burst — re-decide "
        "whether dac-content.ring still belongs in the deploy's rm -f list"
    )
