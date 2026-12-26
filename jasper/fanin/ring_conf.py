# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""ALSA ring config vocabulary, parsing, and wire rendering."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jasper.platform.atomic_io import atomic_write_text
from jasper.fanin.coupling import RING_ACTIVE_PLAYBACK_DEVICE, RING_SLOT_FRAMES

if TYPE_CHECKING:
    from jasper.fanin.coupling import RingWire


RING_A_CONF_PCM = "jts_ring_capture"
RING_B_CONF_PCM = "jts_ring_playback"
RING_ACTIVE_CONF_PCM = RING_ACTIVE_PLAYBACK_DEVICE
# Every PCM block the ring conf.d defines, in file order: the one list the
# renderer and the guards walk.
RING_CONF_PCMS = (RING_A_CONF_PCM, RING_B_CONF_PCM, RING_ACTIVE_CONF_PCM)

# What a conf.d PCM block declares when it omits ``format`` / ``channels``:
# ``JTS_RING_DEFAULT_FORMAT`` / ``JTS_RING_DEFAULT_CHANNELS`` in
# ``c/jts-ring-ioplug/pcm_jts_ring.c``.
#
# ``RING_CONF_DEFAULT_FORMAT`` MIRRORS THE C IOPLUG AND DOES NOT FOLLOW THE
# RESOLVER, whose wire is fixed S32_LE. Moving it to match would make Python
# believe a stale ``.so`` parses a ``format`` field it cannot — precisely what
# :func:`jasper.route.ring_assets.ring_ioplug_wire_supported` exists to catch.
RING_CONF_DEFAULT_FORMAT = "S16_LE"
RING_CONF_DEFAULT_CHANNELS = 2

# ``jasper_ring::RING_SLOTS``, spelled as a literal because the Pi cannot read
# ``rust/jasper-ring/layout.json``; ``tests/test_ring_assets.py`` pins the two
# equal. The render runs only on a box with a declared latency floor
# (:func:`jasper.route.ring_assets.ring_conf_wire_report`); elsewhere the backstop
# for a hand-edited depth is outputd's fail-loud attach.
RING_CONF_N_SLOTS = 2

# The blocks whose READER is jasper-outputd, which takes the ring depth from
# ``jasper_ring::RING_SLOTS`` rather than an env. Ring A is deliberately excluded:
# fan-in creates it from the operator-tunable ``JASPER_FANIN_RING_SLOTS`` env, so
# rendering this constant there would shear a coherent operator override
# (env + conf.d) on the next hardware reconcile.
RING_CONF_N_SLOTS_PCMS = (RING_B_CONF_PCM, RING_ACTIVE_CONF_PCM)


# The only live job of :func:`render_ring_conf_wire`'s PERIOD axis is to converge
# a conf.d that has drifted OFF ``RING_SLOT_FRAMES`` (a hand edit, a half install)
# back onto it; a geometry mismatch against an existing ring is a hard ``open()``
# error in the C ioplug.
#
# The parsers and the renderer share one regex per field, so a conf.d the parser
# accepts is one the renderer can update. Horizontal-whitespace classes (not
# ``\s``) keep both directions line-scoped under ``re.MULTILINE``.
_RING_CONF_PERIOD_RE = re.compile(
    r"^(?P<indent>[^\S\n]*)period_frames[^\S\n]+(?P<frames>\d+)[^\S\n]*$",
    re.MULTILINE,
)


def ring_conf_period_frames(conf_d: str) -> int | None:
    """The one ``period_frames`` the ring conf.d declares, or None.

    ``None`` also when the blocks declare *inconsistent* values (a torn conf.d):
    the caller treats that as a mismatch, not a silent pick.
    """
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


# Every field parser here is scoped to one named block: the blocks can declare
# DIFFERENT geometry (:data:`RING_CONF_PCMS`), and a whole-file scan would
# collapse legitimately different values into "torn".
#
# ``_ring_conf_block_body_span`` MATCHES BRACES: a `[^}]*` body terminates at the
# FIRST `}`, so any nested block — ALSA's own ``hint { … }`` convention — would
# hide every field after it. Quoted values are skipped so a brace inside
# ``path "…"`` cannot unbalance the scan.
_RING_CONF_BLOCK_OPEN_RE_TEMPLATE = r"(?m)^[^\S\n]*pcm\.{name}[^\S\n]*\{{"


_CONF_TOKEN = re.compile(
    r'''\#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{}]|[^\s{}\#"']+|["']'''
)


def _ring_conf_block_body_span(text: str, pcm_name: str) -> tuple[int, int] | None:
    """``(start, end)`` offsets of a named PCM block's BODY, or ``None``.

    ``None`` also when the braces never balance (a truncated / torn file — report
    nothing rather than guess a body).
    """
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
# ``format`` is optionally quoted: both spellings are valid ALSA conf.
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
    """The single value ``pattern`` matches inside one PCM block, or ``None``.

    ``None`` means indeterminate — file unreadable, block missing, or the block
    declaring the field more than once with different values. This never silently
    picks one of a torn pair.

    ``absent`` is what an UNDECLARED key means. ``None`` keeps the key mandatory,
    which is right where nothing supplies a value if the conf.d does not. Pass a
    string for a key the C ioplug fills in with a documented default: omitting it
    genuinely declares that wire.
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
    """The ``n_slots`` one of :data:`RING_CONF_PCMS` declares, or ``None`` when
    the block declares no single one."""
    raw = _single_block_value(_RING_CONF_N_SLOTS_RE, pcm_name, conf_d)
    return None if raw is None else int(raw)


def ring_conf_channels(pcm_name: str, conf_d: str) -> int | None:
    """The ``channels`` a named PCM block declares, or the ioplug default.

    An ABSENT key is not indeterminate: the C ioplug defaults it, so a block that
    omits it declares exactly that wire. ``None`` only when the block cannot be
    read or declares the key more than once with different values.
    """
    raw = _single_block_value(
        _RING_CONF_CHANNELS_RE,
        pcm_name,
        conf_d,
        absent=str(RING_CONF_DEFAULT_CHANNELS),
    )
    return None if raw is None else int(raw)


def ring_conf_format(pcm_name: str, conf_d: str) -> str | None:
    """The ``format`` a named PCM block declares, or the ioplug default.

    Same absent-means-default contract as :func:`ring_conf_channels`. The SHIPPED
    conf.d spells ``format S32_LE`` in every block, because the plugin's
    compiled-in default is narrow and silence would declare the opposite of what
    every other end resolves.
    """
    return _single_block_value(
        _RING_CONF_FORMAT_RE, pcm_name, conf_d, absent=RING_CONF_DEFAULT_FORMAT
    )


@dataclass(frozen=True)
class RingConfWireRender:
    """The outcome of rendering the ring conf.d wire for one box.

    ``changed`` is False when the conf already declares the target wire, so
    nothing was written. ``previous_period_frames`` is ``None`` for a TORN conf.d,
    whose blocks disagreed.
    """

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
    """Return ``body`` with ``key`` declaring ``value``.

    An absent key whose ``value`` is the ioplug's own ``default`` is left absent:
    it already declares that wire, so adding the line would churn the file for no
    change in meaning. ``default=None`` means the key is always written.

    An inserted key is anchored after the block's ``n_slots`` (else
    ``period_frames``) line, whose indentation it copies.

    A present key is never DELETED when it returns to the default: rewriting it
    to the explicit default converges just as exactly.
    """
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
    """Rewrite the ring conf.d so every PCM block declares ``wire``.

    Takes the resolved object rather than loose scalars, so a call site cannot
    pass a format from one resolution and a channel count from another. The CALLER
    decides whether a render is warranted: only from a DECLARED
    :class:`~jasper.output.dac.LatencyFloor`.

    What lands where:

    - ``period_frames`` and ``format`` — every block, one shared value.
    - ``n_slots`` — only :data:`RING_CONF_N_SLOTS_PCMS`. Not taken from ``wire``:
      the depth is a compile-time property of the crate outputd links, not a
      per-box resolution.
    - ``channels`` — PER BLOCK: the axis on which the three rings legitimately
      differ.

    **The only renderable period is** :data:`~jasper.fanin.coupling.RING_SLOT_FRAMES`.
    Ring A's slot size is fan-in's COMPILE-TIME constant, so any other period in
    ``pcm.jts_ring_capture`` would make CamillaDSP's ioplug attach expect a
    geometry fan-in never builds — a ``RING_ATTACH_FATAL`` that CRASHES at arm
    rather than refusing it. Asking for a different period is a caller bug and
    raises.

    **Write-on-change only.** When the conf already declares exactly this wire
    the file is left GENUINELY untouched — no rewrite, no mtime churn. Only
    geometry VALUES move: the ``path`` values, block ordering and every comment
    survive verbatim.

    Raises ``ValueError`` for a period that is not ``RING_SLOT_FRAMES``, a conf.d
    that declares no ``period_frames`` line at all, or one whose PCM blocks
    cannot be found (a torn / foreign file — never invent one), and ``OSError``
    when the file cannot be read or replaced.
    """
    period_frames = wire.period_frames
    sample_format = wire.sample_format
    ring_a_channels = wire.ring_a_channels
    ring_b_channels = wire.ring_b_channels
    # A box with no active ring declares the ioplug's own default in that block,
    # which is what the SHIPPED file already says, so the block stays
    # byte-identical rather than rendered to an invented width.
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
    # A torn conf.d has no single previous value to report, but it is still
    # rendered: converging every line onto the target is exactly the repair.
    distinct = set(previous)

    rendered = _RING_CONF_PERIOD_RE.sub(
        lambda m: f"{m.group('indent')}period_frames {period_frames}",
        text,
    )
    # The ACTIVE block is required only when there is something to write into it.
    # On an in-flight deploy the new Python is installed a step before the new
    # conf.d; a file without the block then has no active ring either, so raising
    # would turn an upgrade ordering into a failed reconcile. When the wire DOES
    # resolve a real active width the absence is a genuine fault and still raises:
    # the ioplug attaches with what the block says, so skipping the write silently
    # would ship a shear.
    per_block = {
        RING_A_CONF_PCM: (ring_a_channels, True),
        RING_B_CONF_PCM: (ring_b_channels, True),
        RING_ACTIVE_CONF_PCM: (
            ring_active_channels,
            ring_active_channels != RING_CONF_DEFAULT_CHANNELS,
        ),
    }
    # Makes a fourth ring FAIL LOUD: a name in RING_CONF_PCMS without a decided
    # width raises here rather than shipping a block the renderer never touches.
    undeclared = [name for name in RING_CONF_PCMS if name not in per_block]
    if undeclared:
        raise ValueError(
            f"ring conf.d renderer has no width for {', '.join(undeclared)}: every "
            "PCM in RING_CONF_PCMS must declare what this renderer writes into it "
            "— refusing to render a conf.d with a block nobody owns"
        )
    for pcm_name in RING_CONF_PCMS:
        channels, required = per_block[pcm_name]
        # Re-find the span each pass: rendering Ring A's body moves Ring B's.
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
        # Slots first — it is the anchor the other two insert after — then
        # channels, then format, so the file reads period_frames / n_slots /
        # format / channels.
        if pcm_name in RING_CONF_N_SLOTS_PCMS:
            body = _render_block_field(
                body,
                pattern=_RING_CONF_N_SLOTS_RE,
                key="n_slots",
                value=str(RING_CONF_N_SLOTS),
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
        # An unchanged render means every period_frames line already read
        # `period_frames`: the substitution rewrites EVERY matched line.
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
    # The installed file is 0644 so non-root renderer users can resolve the
    # names; preserve_target_stat keeps that and the owner across the replace.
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
