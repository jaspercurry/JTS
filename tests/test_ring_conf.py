# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""ALSA ring config parsing and rendering."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from jasper.fanin import ring_conf
from jasper.fanin.coupling import DEFAULT_FANIN_RING_SLOTS, RING_SLOT_FRAMES
from jasper.active_speaker.graph.ring_wire import resolve_ring_wire
from tests.active_speaker_fixtures import _full_range_mono, _full_range_stereo, _topology

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIPPED_RING_CONF = REPO_ROOT / "deploy" / "alsa" / "conf.d" / "60-jts-ring.conf"
SHIPPED = SHIPPED_RING_CONF.read_text(encoding="utf-8")
A, B, ACTIVE = ring_conf.RING_CONF_PCMS
WIDE, NARROW = "S32_LE", "S16_LE"


def _block(pcm: str, *lines: str) -> str:
    return f"pcm.{pcm} {{\n" + "".join(f"    {line}\n" for line in lines) + "}\n"


#: A box that somebody edited: a nested block ahead of the wire, in both spellings of a token.
NESTED = _block(A, "period_frames 128", "n_slots 2", "hint {", "    show on", '    description "JTS } ring A"', "}",
                "format S16_LE", "channels 6") + _block(B, "period_frames 128", "n_slots 2", 'format "S32_LE"', "channels 4")


@pytest.fixture
def conf(tmp_path) -> Path:
    path = tmp_path / "60-jts-ring.conf"
    path.write_text(SHIPPED, encoding="utf-8")
    path.chmod(0o644)
    return path


def _declared(conf: Path) -> tuple:
    """The one period, then (slots, channels, format) of each ring."""
    return ring_conf.ring_conf_period_frames(str(conf)), *(
        (ring_conf.ring_conf_n_slots(pcm, str(conf)), ring_conf.ring_conf_channels(pcm, str(conf)),
         ring_conf.ring_conf_format(pcm, str(conf))) for pcm in ring_conf.RING_CONF_PCMS)


UNREAD = (None, None, None)


@pytest.mark.parametrize(("text", "declared"), [
    # The two rings that outputd reads have the depth of its crate; Ring A has fan-in's.
    (SHIPPED, (RING_SLOT_FRAMES, (DEFAULT_FANIN_RING_SLOTS, 2, WIDE), (2, 2, WIDE), (2, 2, WIDE))),
    (NESTED, (128, (2, 6, NARROW), (2, 4, WIDE), UNREAD)),
    # A key that is not there means the default of the plugin, except a depth or a period.
    (_block(A, "type jts_ring"), (None, (None, 2, NARROW), UNREAD, UNREAD)),
    # Two answers are none.
    (_block(A, "period_frames 128", "n_slots 2", "channels 2", "channels 6") + _block(B, "period_frames 1024", "n_slots 2"),
     (None, (2, None, NARROW), (2, 2, NARROW), UNREAD)),
    # The block never closes.
    (f"pcm.{A} {{\n    period_frames 128\n    n_slots 2\n", (128, UNREAD, UNREAD, UNREAD)),
    (None, (None, UNREAD, UNREAD, UNREAD)),
], ids=["shipped", "nested", "defaults", "torn", "unbalanced", "no-file"])
def test_the_wire_that_each_ring_declares(conf, text, declared):
    if text is None:
        conf.unlink()
    else:
        conf.write_text(text, encoding="utf-8")
    assert _declared(conf) == declared


def test_conf_defaults_match_the_c_ioplug():
    """The absent-key meaning is the ioplug's, not ours to choose."""
    c_src = (REPO_ROOT / "c" / "jts-ring-ioplug" / "pcm_jts_ring.c").read_text(encoding="utf-8")
    assert "#define JTS_RING_DEFAULT_FORMAT JTS_RING_SAMPLE_FORMAT_S16LE" in c_src
    assert ring_conf.RING_CONF_DEFAULT_FORMAT == "S16_LE"
    assert "#define JTS_RING_DEFAULT_CHANNELS 2" in c_src
    assert ring_conf.RING_CONF_DEFAULT_CHANNELS == 2


# --- the renderer ------------------------------------------------------------------------------


def _render(conf: Path, wire=None, **overrides):
    return ring_conf.render_ring_conf_wire(replace(wire or resolve_ring_wire(), **overrides), conf_d=str(conf))


def _lines(text: str, *names: str) -> Counter:
    return Counter(line for line in text.splitlines() if not names or line.strip().split(" ")[0] in names)


@pytest.mark.parametrize("topology", [None, _topology([]), _full_range_stereo(), _full_range_mono()],
                         ids=["none", "unconfigured", "stereo", "mono"])
@pytest.mark.parametrize("active_channels", [None, 2])
def test_a_conf_that_fits_already_is_not_written(conf, topology, active_channels):
    """A reconcile runs at every boot and udev event."""
    before = conf.stat().st_mtime_ns
    outcome = _render(conf, resolve_ring_wire(topology), ring_active_channels=active_channels)
    assert (outcome.changed, outcome.period_frames, outcome.previous_period_frames) == (False, RING_SLOT_FRAMES, RING_SLOT_FRAMES)
    assert (conf.read_text(encoding="utf-8"), conf.stat().st_mtime_ns) == (SHIPPED, before)


DRIFTED = SHIPPED.replace("period_frames 128", "period_frames 1024")
OTHER_DEPTH = SHIPPED.replace("n_slots 2", "n_slots 8").replace(f"n_slots {DEFAULT_FANIN_RING_SLOTS}", "n_slots 8")
NO_DEPTH = "".join(line for line in SHIPPED.splitlines(keepends=True) if not line.strip().startswith("n_slots "))
A_WIDE, WIDE_2 = (DEFAULT_FANIN_RING_SLOTS, 2, WIDE), (2, 2, WIDE)


@pytest.mark.parametrize(("text", "wire", "previous", "declared", "added", "removed"), [
    (DRIFTED, {}, 1024, (128, A_WIDE, WIDE_2, WIDE_2), {"    period_frames 128": 3}, {"    period_frames 1024": 3}),
    # One ring of two moved: there is no one previous period.
    (SHIPPED.replace("period_frames 128", "period_frames 1024", 1), {}, None, (128, A_WIDE, WIDE_2, WIDE_2),
     {"    period_frames 128": 1}, {"    period_frames 1024": 1}),
    # The depth of Ring A belongs to jasper-fanin: an operator's own value
    # stays, and a missing one is not made up.
    (OTHER_DEPTH, {}, 128, (128, (8, 2, WIDE), WIDE_2, WIDE_2), {"    n_slots 2": 2}, {"    n_slots 8": 2}),
    (NO_DEPTH, {}, 128, (128, (None, 2, WIDE), WIDE_2, WIDE_2), {"    n_slots 2": 2}, {}),
    # Only a width that is not the default of the plugin is written, in its own ring.
    (SHIPPED, {"ring_b_channels": 6}, 128, (128, A_WIDE, (2, 6, WIDE), WIDE_2), {"    channels 6": 1}, {}),
    (SHIPPED, {"ring_active_channels": 6}, 128, (128, A_WIDE, WIDE_2, (2, 6, WIDE)), {"    channels 6": 1}, {}),
    # And back to the narrow wire.
    (SHIPPED.replace("format S32_LE", "format S32_LE\n    channels 6"), {"sample_format": NARROW, "ring_active_channels": 2}, 128,
     (128, (DEFAULT_FANIN_RING_SLOTS, 2, NARROW), (2, 2, NARROW), (2, 2, NARROW)),
     {"    format S16_LE": 3, "    channels 2": 3}, {"    format S32_LE": 3, "    channels 6": 3}),
    # The nested block hides nothing after it, and stays.
    (NESTED, {"ring_b_channels": 6}, 128, (128, (2, 2, WIDE), (2, 6, WIDE), UNREAD),
     {"    format S32_LE": 2, "    channels 2": 1, "    channels 6": 1},
     {"    format S16_LE": 1, '    format "S32_LE"': 1, "    channels 6": 1, "    channels 4": 1}),
], ids=["period", "one-period", "depth", "no-depth", "ring-b-width", "active-width", "narrow", "nested"])
def test_a_conf_that_does_not_fit_gets_only_the_lines_of_the_wire(conf, text, wire, previous, declared, added, removed):
    conf.write_text(text, encoding="utf-8")
    outcome = _render(conf, **wire)
    after = conf.read_text(encoding="utf-8")
    assert (outcome.changed, outcome.period_frames, outcome.previous_period_frames) == (True, 128, previous)
    assert outcome.ring_active_channels == wire.get("ring_active_channels", 2)
    assert _declared(conf) == declared
    before_lines, after_lines = _lines(text), _lines(after)
    assert (after_lines - before_lines, before_lines - after_lines) == (
        Counter(added) - Counter(removed), Counter(removed) - Counter(added))
    # The renderers resolve ALSA names through this file as their own users.
    assert conf.stat().st_mode & 0o777 == 0o644
    # The second pass has nothing to do.
    settled = conf.stat().st_mtime_ns
    assert _render(conf, **wire).changed is False
    assert (conf.read_text(encoding="utf-8"), conf.stat().st_mtime_ns) == (after, settled)


NO_ACTIVE = SHIPPED[:SHIPPED.index(f"pcm.{ACTIVE} {{")]


def test_a_conf_from_before_the_active_ring_still_renders(conf):
    conf.write_text(NO_ACTIVE, encoding="utf-8")
    assert _render(conf).changed is False


@pytest.mark.parametrize(("text", "wire", "error", "names"), [
    # A period or a block is never made up.
    ("".join(_block(pcm, "n_slots 2") for pcm in (A, B, ACTIVE)), {}, ValueError, "period_frames"),
    ("period_frames 128\n", {}, ValueError, A),
    (NO_ACTIVE, {"ring_active_channels": 6}, ValueError, ACTIVE),
    # The slot is a constant of the crates: with another period the attach
    # fails and the arm crashes.
    *((SHIPPED, {"period_frames": period}, ValueError, "RING_SLOT_FRAMES") for period in (0, -128, RING_SLOT_FRAMES * 2)),
    (None, {}, OSError, None),
], ids=["no-period", "no-block", "no-active-block", "zero", "negative", "double", "no-file"])
def test_a_conf_or_a_wire_that_cannot_work_is_refused(conf, text, wire, error, names):
    if text is None:
        conf.unlink()
    else:
        conf.write_text(text, encoding="utf-8")
    with pytest.raises(error, match=names):
        _render(conf, **wire)
    if text is not None:
        assert conf.read_text(encoding="utf-8") == text
