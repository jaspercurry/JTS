# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""ALSA ring config vocabulary, parsing, and wire rendering."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jasper.platform.atomic_io import atomic_write_text
from jasper.fanin.coupling import RING_ACTIVE_PLAYBACK_DEVICE, RING_N_SLOTS, RING_SLOT_FRAMES

if TYPE_CHECKING:
    from jasper.fanin.coupling import RingWire


RING_A_CONF_PCM = "jts_ring_capture"
RING_B_CONF_PCM = "jts_ring_playback"
RING_ACTIVE_CONF_PCM = RING_ACTIVE_PLAYBACK_DEVICE
# Every PCM block of the ring conf.d, in file order.
RING_CONF_PCMS = (RING_A_CONF_PCM, RING_B_CONF_PCM, RING_ACTIVE_CONF_PCM)

# What a block declares when it omits ``format`` / ``channels``:
# ``JTS_RING_DEFAULT_FORMAT`` / ``JTS_RING_DEFAULT_CHANNELS`` in
# ``c/jts-ring-ioplug/pcm_jts_ring.c``, not the S32_LE wire of the box.
RING_CONF_DEFAULT_FORMAT = "S16_LE"
RING_CONF_DEFAULT_CHANNELS = 2

# Not ``\s``: it also matches a newline.
_RING_CONF_PERIOD_RE = re.compile(
    r"^(?P<indent>[^\S\n]*)period_frames[^\S\n]+(?P<frames>\d+)[^\S\n]*$",
    re.MULTILINE,
)


def ring_conf_period_frames(conf_d: str) -> int | None:
    """The one ``period_frames`` of the ring conf.d. None when the blocks disagree."""
    path = conf_d
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return None
    values = {int(m.group("frames")) for m in _RING_CONF_PERIOD_RE.finditer(text)}
    if len(values) != 1:
        return None
    return next(iter(values))


_RING_CONF_BLOCK_OPEN_RE_TEMPLATE = r"(?m)^[^\S\n]*pcm\.{name}[^\S\n]*\{{"


_CONF_TOKEN = re.compile(
    r'''\#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{}]|[^\s{}\#"']+|["']'''
)


def _ring_conf_block_body_span(text: str, pcm_name: str) -> tuple[int, int] | None:
    """``(start, end)`` offsets of a PCM block's body. None when it is absent or its
    braces do not balance. A body can hold nested blocks (ALSA's ``hint { … }``)."""
    opener = re.compile(_RING_CONF_BLOCK_OPEN_RE_TEMPLATE.format(name=re.escape(pcm_name)))
    m = opener.search(text)
    if m is None:
        return None
    start = m.end()
    depth = 1
    for match in _CONF_TOKEN.finditer(text, start):
        token = match.group()
        if token in ("\"", "'"):
            return None
        if token == "{":
            depth += 1
        elif token == "}":
            depth -= 1
            if depth == 0:
                return start, match.start()

    return None


def conf_block_body(text: str, pcm_name: str) -> str | None:
    span = _ring_conf_block_body_span(text, pcm_name)
    return None if span is None else text[span[0] : span[1]]


def _read_conf_text(conf_d: str) -> str | None:
    path = conf_d
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


_RING_CONF_N_SLOTS_RE = re.compile(
    r"^(?P<indent>[^\S\n]*)n_slots[^\S\n]+(?P<value>\d+)[^\S\n]*$", re.MULTILINE
)
_RING_CONF_CHANNELS_RE = re.compile(
    r"^(?P<indent>[^\S\n]*)channels[^\S\n]+(?P<value>\d+)[^\S\n]*$", re.MULTILINE
)
_RING_CONF_FORMAT_RE = re.compile(
    r"^(?P<indent>[^\S\n]*)format[^\S\n]+(?P<quote>[\"']?)(?P<value>[A-Za-z0-9_]+)"
    r"(?P=quote)[^\S\n]*$",
    re.MULTILINE,
)


def _single_block_value(
    pattern: re.Pattern[str],
    pcm_name: str,
    conf_d: str,
    *,
    absent: str | None = None,
) -> str | None:
    """The single value ``pattern`` matches inside one PCM block. None when the file or
    the block cannot be read, or when the block gives two different values.

    ``absent`` is the meaning of a missing key: the default of the C ioplug, or None
    for a key that has none.
    """
    text = _read_conf_text(conf_d)
    if text is None:
        return None
    body = conf_block_body(text, pcm_name)
    if body is None:
        return None
    values = {m.group("value") for m in pattern.finditer(body)}
    if not values:
        return absent
    if len(values) != 1:
        return None
    return next(iter(values))


def ring_conf_n_slots(pcm_name: str, conf_d: str) -> int | None:
    raw = _single_block_value(_RING_CONF_N_SLOTS_RE, pcm_name, conf_d)
    return None if raw is None else int(raw)


def ring_conf_channels(pcm_name: str, conf_d: str) -> int | None:
    raw = _single_block_value(
        _RING_CONF_CHANNELS_RE,
        pcm_name,
        conf_d,
        absent=str(RING_CONF_DEFAULT_CHANNELS),
    )
    return None if raw is None else int(raw)


def ring_conf_format(pcm_name: str, conf_d: str) -> str | None:
    return _single_block_value(
        _RING_CONF_FORMAT_RE, pcm_name, conf_d, absent=RING_CONF_DEFAULT_FORMAT
    )


@dataclass(frozen=True)
class RingConfWireRender:
    """``previous_period_frames`` is None when the blocks disagreed."""

    changed: bool
    period_frames: int
    previous_period_frames: int | None
    sample_format: str
    ring_a_channels: int
    ring_b_channels: int
    conf_d: str
    ring_active_channels: int = RING_CONF_DEFAULT_CHANNELS


def _render_block_field(
    body: str,
    *,
    pattern: re.Pattern[str],
    key: str,
    value: str,
    default: str | None,
) -> str:
    """``body`` with ``key`` set to ``value``. A missing key stays missing when ``value``
    is the ioplug's own ``default``; ``default=None`` always writes the key."""
    if pattern.search(body):
        return pattern.sub(lambda m: f"{m.group('indent')}{key} {value}", body)
    if value == default:
        return body
    anchor = _RING_CONF_N_SLOTS_RE.search(body) or _RING_CONF_PERIOD_RE.search(body)
    if anchor is None:
        raise ValueError(
            f"ring conf.d block declares neither n_slots nor period_frames, so "
            f"there is no anchor to insert '{key} {value}' after; refusing to "
            "invent a block shape — redeploy to reinstall the conf.d"
        )
    indent = anchor.group("indent")
    return (
        body[: anchor.end()] + f"\n{indent}{key} {value}" + body[anchor.end() :]
    )


def render_ring_conf_wire(
    wire: RingWire,
    *,
    conf_d: str,
) -> RingConfWireRender:
    """Rewrite the ring conf.d so that every PCM block declares ``wire``.

    Writes only on a change, and only geometry values: paths, block order and
    comments stay. Call it only for a declared
    :class:`~jasper.output.dac.LatencyFloor`.

    Raises ``ValueError`` for a period that is not ``RING_SLOT_FRAMES`` (the ioplug
    attach would fail and CamillaDSP would crash) and for a conf.d without a
    ``period_frames`` line or a readable block. Raises ``OSError`` when the file
    cannot be read or replaced.
    """
    period_frames = wire.period_frames
    sample_format = wire.sample_format
    ring_a_channels = wire.ring_a_channels
    ring_b_channels = wire.ring_b_channels
    ring_active_channels = wire.ring_active_channels or RING_CONF_DEFAULT_CHANNELS

    if period_frames != RING_SLOT_FRAMES:
        raise ValueError(
            f"period_frames must equal RING_SLOT_FRAMES ({RING_SLOT_FRAMES}), "
            f"got {period_frames}: Ring A's slot size is fan-in's compile-time "
            "constant, so any other conf.d period fails the ioplug attach. "
            "Refuse the render instead"
        )
    path = conf_d
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    previous = [int(m.group("frames")) for m in _RING_CONF_PERIOD_RE.finditer(text)]
    if not previous:
        raise ValueError(
            f"ring conf.d ({path}) declares no period_frames line; refusing to "
            "invent one — redeploy to reinstall it"
        )
    distinct = set(previous)

    rendered = _RING_CONF_PERIOD_RE.sub(
        lambda m: f"{m.group('indent')}period_frames {period_frames}",
        text,
    )
    # A box without an active ring can hold an older conf.d without the ACTIVE block:
    # a deploy installs the Python before the conf.d.
    per_block = {
        RING_A_CONF_PCM: (ring_a_channels, True),
        RING_B_CONF_PCM: (ring_b_channels, True),
        RING_ACTIVE_CONF_PCM: (
            ring_active_channels,
            ring_active_channels != RING_CONF_DEFAULT_CHANNELS,
        ),
    }
    undeclared = [name for name in RING_CONF_PCMS if name not in per_block]
    if undeclared:
        raise ValueError(
            f"ring conf.d renderer has no width for {', '.join(undeclared)}: every "
            "PCM in RING_CONF_PCMS must declare what this renderer writes into it "
            "— refusing to render a conf.d with a block nobody owns"
        )
    for pcm_name in RING_CONF_PCMS:
        channels, required = per_block[pcm_name]
        span = _ring_conf_block_body_span(rendered, pcm_name)
        if span is None:
            if not required:
                continue
            raise ValueError(
                f"ring conf.d ({path}) has no readable pcm.{pcm_name} block "
                "(absent or unbalanced braces); refusing to invent one — "
                "redeploy to reinstall it"
            )
        body = rendered[span[0] : span[1]]
        # n_slots first: the other two keys are inserted after its line.
        body = _render_block_field(
            body,
            pattern=_RING_CONF_N_SLOTS_RE,
            key="n_slots",
            value=str(RING_N_SLOTS[pcm_name]),
            default=None,
        )
        body = _render_block_field(
            body,
            pattern=_RING_CONF_CHANNELS_RE,
            key="channels",
            value=str(channels),
            default=str(RING_CONF_DEFAULT_CHANNELS),
        )
        body = _render_block_field(
            body,
            pattern=_RING_CONF_FORMAT_RE,
            key="format",
            value=sample_format,
            default=RING_CONF_DEFAULT_FORMAT,
        )
        rendered = rendered[: span[0]] + body + rendered[span[1] :]

    if rendered == text:
        return RingConfWireRender(
            changed=False,
            period_frames=period_frames,
            previous_period_frames=period_frames,
            sample_format=sample_format,
            ring_a_channels=ring_a_channels,
            ring_b_channels=ring_b_channels,
            ring_active_channels=ring_active_channels,
            conf_d=path,
        )
    # The file must stay 0644: renderer users that are not root resolve the names.
    atomic_write_text(path, rendered, preserve_target_stat=True)
    return RingConfWireRender(
        changed=True,
        period_frames=period_frames,
        previous_period_frames=previous[0] if len(distinct) == 1 else None,
        sample_format=sample_format,
        ring_a_channels=ring_a_channels,
        ring_b_channels=ring_b_channels,
        ring_active_channels=ring_active_channels,
        conf_d=path,
    )
