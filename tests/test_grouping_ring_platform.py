# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Contracts for the grouping-ingress ring platform (#2508, PR-1).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from jasper.dsp_control import ring_conf
from jasper.platform import ring_header
from jasper.cli.doctor import audio_runtime_ring
from jasper.dsp_control.fanin_coupling import RING_SLOT_FRAMES
from jasper.multiroom.config import GroupingConfig
from jasper.multiroom.grouping_ring import (
    GROUPING_RING_CHANNELS,
    GROUPING_RING_CONF_D,
    GROUPING_RING_FILE,
    GROUPING_RING_FORMAT,
    GROUPING_RING_PCM,
    GROUPING_RING_PERIOD_FRAMES,
    GROUPING_RING_SLOTS,
)
from jasper.multiroom.reconcile_plan import snapserver_argv
from tests.ring_abi import ring_abi

_REPO = Path(__file__).resolve().parents[1]
_GROUPING_CONF = _REPO / "deploy" / "alsa" / "conf.d" / "62-jts-ring-grouping.conf"
_IOPLUG_C = _REPO / "c" / "jts-ring-ioplug" / "pcm_jts_ring.c"
_IOPLUG_H = _REPO / "c" / "jts-ring-ioplug" / "jts_ring_shm.h"
_RING_PLATFORM_SH = _REPO / "deploy" / "lib" / "install" / "ring-platform.sh"
_SNAPCLIENT_UNIT = _REPO / "deploy" / "systemd" / "jasper-snapclient.service"


def _read(path: Path) -> str:
    assert path.exists(), f"source not present: {path}"
    return path.read_text(encoding="utf-8")


def _c_define(name: str, text: str) -> int:
    """One ``#define <name> <int>[u]`` from a C header, or a loud failure."""
    m = re.search(rf"#define\s+{re.escape(name)}\s+(\d+)u?\b", text)
    assert m is not None, f"could not find #define {name}"
    return int(m.group(1))


# --- T-1: the conf.d is a block the ioplug can parse ------------------------


def test_the_grouping_confd_declares_exactly_one_pcm_and_it_is_the_grouping_ring():
    """One file, one block, and its name is the one Python hands consumers.
    """
    conf = _read(_GROUPING_CONF)
    declared = re.findall(r"^\s*pcm\.([A-Za-z0-9_]+)\s*\{", conf, re.MULTILINE)
    assert declared == [GROUPING_RING_PCM], (
        f"{_GROUPING_CONF.name} must declare exactly pcm.{GROUPING_RING_PCM}; "
        f"found {declared}"
    )
    # The conf.d path this file installs to is the one Python names.
    assert GROUPING_RING_CONF_D == f"/etc/alsa/conf.d/{_GROUPING_CONF.name}"


def _strip_conf_comments(text: str) -> str:
    """Drop ``#``-to-end-of-line comments that are not inside a quoted string.
    """
    out: list[str] = []
    in_quote = False
    in_comment = False
    for ch in text:
        if ch == "\n":
            in_comment = False
            out.append(ch)
            continue
        if in_comment:
            continue
        if ch == '"':
            in_quote = not in_quote
        elif ch == "#" and not in_quote:
            in_comment = True
            continue
        out.append(ch)
    return "".join(out)


@pytest.mark.parametrize(
    ("path", "expected", "expected_depth"),
    [
        (
            _REPO / "deploy/alsa/conf.d/60-jts-ring.conf",
            ring_conf.RING_CONF_PCMS,
            1,
        ),
        (_GROUPING_CONF, (GROUPING_RING_PCM,), 1),
    ],
)
def test_ring_confd_files_have_only_expected_top_level_blocks(
    path, expected, expected_depth,
):
    """Every non-comment top-level token is one complete PCM declaration.
    """
    stripped = _strip_conf_comments(_read(path))
    assert stripped.count('"') % 2 == 0, f"unterminated string in {path.name}"
    structural = re.sub(r'"[^"\n]*"', '""', stripped)
    depth = 0
    max_depth = 0
    declared = []
    for raw in structural.splitlines():
        line = raw.strip()
        if not line:
            continue
        before = depth
        if depth == 0:
            match = re.fullmatch(r"pcm\.([A-Za-z0-9_]+)\s*\{", line)
            assert match is not None, f"unexpected top-level text in {path.name}: {line!r}"
            declared.append(match.group(1))
        depth += line.count("{") - line.count("}")
        max_depth = max(max_depth, depth)
        assert depth >= 0, f"stray closing brace in {path.name}"
        if before > 0 and depth == 0:
            assert line == "}", f"text follows a block in {path.name}: {line!r}"
    assert depth == 0, f"unclosed block in {path.name}"
    assert max_depth == expected_depth, f"unexpected block nesting in {path.name}"
    assert tuple(declared) == expected


def test_the_grouping_confd_uses_only_keys_the_ioplug_accepts():
    """Every key in the block is one the C parser handles, derived from the C.
    """
    accepted = set(re.findall(r'strcmp\(id,\s*"([A-Za-z0-9_]+)"\)', _read(_IOPLUG_C)))
    assert {"path", "period_frames", "n_slots", "format", "channels", "type"} <= accepted, (
        "the ioplug key scan found an implausibly small set — the parse loop's "
        f"shape has changed and this derivation needs re-deriving: {sorted(accepted)}"
    )

    conf = _read(_GROUPING_CONF)
    body = conf[conf.index("{") + 1 : conf.rindex("}")]
    used = {
        m.group("key")
        for m in re.finditer(
            r"^\s*(?P<key>[A-Za-z0-9_]+)\s+\S", body, re.MULTILINE
        )
    }
    assert used <= accepted, (
        f"{_GROUPING_CONF.name} declares key(s) the ioplug refuses at open with "
        f"-EINVAL: {sorted(used - accepted)}. Accepted: {sorted(accepted)}"
    )
    # `type jts_ring` is what resolves the block to the plugin at all.
    assert re.search(r"^\s*type\s+jts_ring\s*$", body, re.MULTILINE), (
        f"{_GROUPING_CONF.name} must declare `type jts_ring`"
    )


def test_the_grouping_ring_slot_count_is_inside_the_plugins_bounds():
    """``n_slots`` is range-checked by the C at open, so CI checks it first.
    """
    header = _read(_IOPLUG_H)
    min_slots = _c_define("JTS_RING_MIN_SLOTS", header)
    max_slots = _c_define("JTS_RING_MAX_SLOTS", header)
    assert min_slots <= GROUPING_RING_SLOTS <= max_slots, (
        f"n_slots={GROUPING_RING_SLOTS} is outside the ioplug's "
        f"{min_slots}..{max_slots} — the PCM would fail to open with -EINVAL"
    )
    assert GROUPING_RING_SLOTS == max_slots, (
        f"the grouping ring is specified at the plugin's slot ceiling "
        f"({max_slots}); it now reads {GROUPING_RING_SLOTS}. Raising the C "
        "ceiling does not automatically mean this ring should get deeper — "
        "re-decide it (design §3.2) and move this line in the same commit."
    )


# --- T-2: one source of truth for the geometry and the wire -----------------


def _confd_field(key: str) -> str:
    """The single value the grouping block declares for ``key``.
    """
    readers = {
        "period_frames": lambda: ring_conf.ring_conf_period_frames(str(_GROUPING_CONF)),
        "n_slots": lambda: ring_conf.ring_conf_n_slots(
            GROUPING_RING_PCM, str(_GROUPING_CONF)
        ),
        "channels": lambda: ring_conf.ring_conf_channels(
            GROUPING_RING_PCM, str(_GROUPING_CONF)
        ),
        "format": lambda: ring_conf.ring_conf_format(
            GROUPING_RING_PCM, str(_GROUPING_CONF)
        ),
    }
    value = readers[key]()
    assert value is not None, (
        f"{_GROUPING_CONF.name} declares no single `{key}` for "
        f"pcm.{GROUPING_RING_PCM} — absent, unreadable, or torn"
    )
    return str(value)


@pytest.mark.parametrize(
    ("key", "constant"),
    [
        ("period_frames", GROUPING_RING_PERIOD_FRAMES),
        ("n_slots", GROUPING_RING_SLOTS),
        ("channels", GROUPING_RING_CHANNELS),
        ("format", GROUPING_RING_FORMAT),
    ],
)
def test_the_confd_block_and_the_python_constants_agree(key, constant):
    """The ALSA file and :mod:`jasper.multiroom.grouping_ring` are one fact.
    """
    assert _confd_field(key) == str(constant), (
        f"{_GROUPING_CONF.name}'s `{key}` and grouping_ring.py disagree: "
        f"conf.d={_confd_field(key)!r} vs constant={constant!r}"
    )


def test_only_the_rings_snapclient_writes_ask_to_be_paced():
    """``pace_nominal 1`` is here, and nowhere a clock-carrying writer writes.
    """
    conf = _read(_GROUPING_CONF)
    body = conf[conf.index("{") + 1 : conf.rindex("}")]
    assert re.search(r"^\s*pace_nominal\s+1\s*$", body, re.MULTILINE), (
        f"{_GROUPING_CONF.name} must declare `pace_nominal 1` — without it the "
        "grouping ring's writer is unpaced against a stalled or dead reader"
    )

    conf_dir = _GROUPING_CONF.parent
    declaring = sorted(
        path.name
        for path in conf_dir.glob("*.conf")
        if re.search(
            r"^\s*pace_nominal\s+\S", _strip_conf_comments(_read(path)), re.MULTILINE
        )
    )
    assert declaring == [
        _GROUPING_CONF.name,
        "63-jts-ring-dac-content.conf",
    ], (
        "pace_nominal is scoped to the rings snapclient writes; the conf.d "
        f"files declaring it are now: {declaring}"
    )


def test_the_governor_is_armed_from_prepare_and_not_from_start():
    """The pace bucket is armed in the PREPARE callback, never in START.
    """
    c = _read(_IOPLUG_C)

    def _body(fn: str) -> str:
        m = re.search(rf"^static int {re.escape(fn)}\(.*?^}}", c, re.MULTILINE | re.DOTALL)
        assert m is not None, f"could not find {fn} in {_IOPLUG_C.name}"
        return m.group(0)

    prepare = _body("jts_ring_prepare")
    start = _body("jts_ring_start")
    assert "jts_ring_pointer_prepare(" in prepare, (
        "the playback prepare callback must arm the governor via "
        "jts_ring_pointer_prepare; without it a PREPARED writer free-runs"
    )
    for fn in ("jts_ring_pace_arm(", "jts_ring_pointer_prepare("):
        assert fn not in start, (
            f"{fn} must not be called from jts_ring_start — arming there is the "
            "defect this pin exists to catch (a PREPARED stream never reaches it)"
        )

    # The bind/release ledger is DERIVED from pace_bound_ns, which the arming line
    # above zeroes, so the log state has to be cleared in the same callback. A
    # prepare while a bind is standing is ordinary XRUN recovery against a dead
    # reader; leaving these behind makes the next call emit a release attributed to
    # the previous incarnation, with a delta underflowed through zero. Both fields
    # live in the .c, so this is the half the host suite cannot see.
    assert re.search(r"memset\(&p->pace_log,\s*0,\s*sizeof\(p->pace_log\)\)", prepare), (
        "jts_ring_prepare must clear p->pace_log — a stale ledger turns the "
        "pace_bound_ns reset into a phantom release"
    )
    assert re.search(r"p->pace_bind_bound_ns\s*=\s*0", prepare), (
        "jts_ring_prepare must clear p->pace_bind_bound_ns — a stale anchor makes "
        "the next delta underflow"
    )


def test_the_grouping_ring_slot_is_one_ring_slot():
    """The chunk this ring's period reads is itself the box's ring slot.
    """
    assert GROUPING_RING_PERIOD_FRAMES == RING_SLOT_FRAMES, (
        f"the grouping ring's slot ({GROUPING_RING_PERIOD_FRAMES}, the ring "
        f"path's CamillaDSP chunk) and the ring slot ({RING_SLOT_FRAMES}) have "
        "to be one number; changing either alone re-introduces a chunk that "
        "spans a different number of slots than the geometry was derived for"
    )


def test_the_grouping_ring_wire_is_the_snapcast_streams_wire():
    """The ring carries what snapclient decodes to — asserted from the ARGV.
    """
    cfg = GroupingConfig(
        enabled=True,
        role="leader",
        channel="stereo",
        bond_id="pin",
        leader_addr="",
        buffer_ms=400,
        codec="flac",
        error=None,
    )
    argv = snapserver_argv(cfg)
    m = re.search(r"sampleformat=(\d+):(\d+):(\d+)", " ".join(argv))
    assert m is not None, f"snapserver_argv pins no sampleformat: {argv}"
    _rate, stream_bits, stream_channels = (int(g) for g in m.groups())

    ring_bits = re.fullmatch(r"S(\d+)_LE", GROUPING_RING_FORMAT)
    assert ring_bits is not None, (
        f"GROUPING_RING_FORMAT={GROUPING_RING_FORMAT!r} is not an S<bits>_LE token"
    )
    assert int(ring_bits.group(1)) == stream_bits, (
        f"the grouping ring is {GROUPING_RING_FORMAT} but snapserver streams "
        f"{stream_bits}-bit — snapclient's ALSA write would not negotiate"
    )
    assert GROUPING_RING_CHANNELS == stream_channels, (
        f"the grouping ring is {GROUPING_RING_CHANNELS}ch but snapserver streams "
        f"{stream_channels}ch"
    )


def test_the_confd_path_key_is_the_ring_file_python_names():
    conf = _read(_GROUPING_CONF)
    m = re.search(r'^\s*path\s+"([^"]+)"\s*$', conf, re.MULTILINE)
    assert m is not None, f"{_GROUPING_CONF.name} declares no quoted `path`"
    assert m.group(1) == GROUPING_RING_FILE


def test_the_doctor_stall_check_judges_the_grouping_ring(monkeypatch, tmp_path):
    """The grouping ring is in ``check_ring_reader_stall``'s hand-kept tuple.
    """
    # An absent file is not present -> the check skips it. The inertness claim.
    assert ring_header.ring_stall_verdict(str(tmp_path / "absent.ring")).present is False

    asked: list[str] = []

    def _spy(path: str, **kwargs: object) -> ring_header.RingStallVerdict:
        asked.append(path)
        return ring_header.RingStallVerdict(present=False, detail="absent (test)")

    monkeypatch.setattr(ring_header, "ring_stall_verdict", _spy)
    result = audio_runtime_ring.check_ring_reader_stall()

    assert GROUPING_RING_FILE in asked, (
        "check_ring_reader_stall must judge the grouping ring — its tuple is "
        f"hand-kept, and it only asked about {asked}"
    )
    assert result.status == "skipped"
    assert result.reason == audio_runtime_ring.REASON_RING_READER_NO_LIVE_RING


# --- T-3: install coverage, and the deliberate rm -f asymmetry --------------


def test_the_installer_ships_the_grouping_confd():
    """Placed by the same helper as its two siblings, at the same mode.
    """
    platform = _read(_RING_PLATFORM_SH)
    assert "62-jts-ring-grouping.conf" in platform
    assert re.search(
        r'install -m 0644 "\$\{grouping_src\}" '
        r"/etc/alsa/conf\.d/62-jts-ring-grouping\.conf",
        platform,
    ), (
        "the grouping ring PCM must be installed system-wide at 0644 so any "
        "user can resolve the name"
    )


# --- T-6: the writer's unit adopts the ring-writer contract -----------------


def _ring_liveness_window_sec() -> float:
    """The secondary guard's window, from the generated ring ABI."""
    return ring_abi()["writer_liveness_timeout_ns"] / 1_000_000_000.0


def test_snapclient_restarts_slower_than_the_ring_liveness_window():
    """The grouping ring's WRITER must clear the ring's own liveness window.
    """
    text = _read(_SNAPCLIENT_UNIT)
    m = re.search(r"^RestartSec=(\d+(?:\.\d+)?)s?$", text, re.M)
    assert m, "jasper-snapclient.service declares no RestartSec"
    window = _ring_liveness_window_sec()
    assert float(m.group(1)) > window, (
        f"jasper-snapclient.service restarts in {m.group(1)}s but a killed ring "
        f"writer stays refused for up to {window}s"
    )


def test_snapclient_tolerates_a_burst_of_ring_refusals():
    """RestartSec alone does not save the unit: systemd's default limit (5 starts
    in 10 s) is what turns a transient refusal loop into a PARKED unit, and a
    parked snapclient is a bonded endpoint that stays silent until an operator
    intervenes.
    """
    text = _read(_SNAPCLIENT_UNIT)
    burst = re.search(r"^StartLimitBurst=(\d+)$", text, re.M)
    interval = re.search(r"^StartLimitIntervalSec=(\d+)$", text, re.M)
    assert burst and interval, "jasper-snapclient.service declares no start limit"
    assert int(burst.group(1)) > 5, (
        f"StartLimitBurst={burst.group(1)} is no better than systemd's default"
    )
    # A DIRECTIVE line, not a substring: the unit's own comment explains the
    # default in prose, and a substring test would read that as a declaration.
    assert re.search(r"^StartLimitAction=", text, re.M) is None, (
        "a follower degrades, visible; it never reboots the household"
    )


def test_snapclient_creates_the_ring_group_writable():
    """``UMask=0007``, because whichever end opens first CREATES the ring file.
    """
    assert re.search(r"^UMask=0007$", _read(_SNAPCLIENT_UNIT), re.M), (
        "jasper-snapclient.service writes a ring and must set UMask=0007"
    )
