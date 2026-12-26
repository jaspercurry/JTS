# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Emit CamillaDSP configs for sound curves and preference EQ.

Existing room-correction PEQs come before the preference filters: room
correction fixes the room, preference EQ shapes what the listener likes after
that.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from jasper.active_speaker.graph.names import STARTUP_MUTE_GAIN_DB, output_commission_mute_name
from jasper.platform.atomic_io import CONFIG_FILE_MODE, atomic_write_text
from jasper.camilla.config_contract import (
    DEFAULT_CAPTURE_DEVICE,
    DEFAULT_CAPTURE_FORMAT,
    DEFAULT_PIPE_SINK_FORMAT,
    DEFAULT_PLAYBACK_DEVICE,
    DEFAULT_SAMPLE_RATE,
    resolve_enable_rate_adjust,
)
from jasper.platform.biquad import PeqFilter
from jasper.camilla.latency import resolve_camilla_latency_for_devices
from jasper.camilla.emit import (
    FLAT_PROGRAM_WIDTH,
    MONO_SUM_GAIN_DB,
    emit_devices_block,
    emit_gain_filter,
    emit_master_gain_pipeline,
    fmt,
    mono_sum_sources,
)
from jasper.camilla.stereo_prefix import build_stereo_prefix
from jasper.fanin.coupling import DEFAULT_PLAYBACK_FORMAT

from jasper.sound.profile import SoundProfile, build_sound_filter_slots

if TYPE_CHECKING:  # keep the runtime edge out of this hot emitter module
    from jasper.output.topology import OutputTopology

logger = logging.getLogger(__name__)

BASE_CONFIG_PATH = Path("/etc/camilladsp/outputd-cutover.yml")
SOUND_CONFIG_NAME = "sound_current.yml"
SOUND_AUDITION_CONFIG_NAME = "sound_audition.yml"
_JTS_GENERATED_RE = re.compile(
    r"^(?:sound_current|sound_audition"
    r"|grouping_(?:leader|solo_restore|follower|active_leader_(?:bake|crossover)))\.yml$"
)


def _normalize_muted_outputs(
    muted_outputs: Iterable[int] | None,
) -> frozenset[int]:
    """Refuse the two mute sets that would ship a graph nobody meant:

    * an index outside the graph's width: a filter defined and never wired, so
      the output still emits while the caller believes it is silenced;
    * every channel: a wholly silent program graph. For a topology that claims
      none of these outputs,
      ``jasper.active_speaker.graph.output_contract.flat_graph_muted_outputs`` returns
      empty, and the flat graph is refused instead.
    """

    if muted_outputs is None:
        return frozenset()
    channels = frozenset(int(index) for index in muted_outputs)
    if not channels:
        return frozenset()
    out_of_range = sorted(index for index in channels if not 0 <= index < FLAT_PROGRAM_WIDTH)
    if out_of_range:
        raise ValueError(
            "muted_outputs indexes must be playback channels in "
            f"0..{FLAT_PROGRAM_WIDTH - 1}; got "
            f"{', '.join(str(index) for index in out_of_range)}"
        )
    if len(channels) >= FLAT_PROGRAM_WIDTH:
        raise ValueError(
            "muted_outputs would mute every playback channel, emitting a "
            "wholly silent program graph; refuse the flat graph instead"
        )
    return channels


def _normalize_mono_fold_output(
    mono_fold_output: int | None,
    muted_channels: frozenset[int],
) -> int | None:
    """Refuse a fold whose complement is not hard muted: it would sum the
    program onto the declared output AND leave raw program on one the household
    never declared. An out-of-width index leaves an in-width channel unmuted and
    trips the same check.
    """

    if mono_fold_output is None:
        return None
    index = int(mono_fold_output)
    unmuted_complement = sorted(
        frozenset(range(FLAT_PROGRAM_WIDTH)) - {index} - muted_channels
    )
    if unmuted_complement:
        raise ValueError(
            f"mono_fold_output={index} requires every other playback channel "
            "to be hard muted, or the fold emits raw program on an output the "
            "topology does not assign; unmuted: "
            f"{', '.join(str(other) for other in unmuted_complement)}"
        )
    return index


def _master_gain_mixer_yaml(mono_fold_output: int | None) -> str:
    """The ``master_gain`` mixer block, under a caller-supplied ``mixers:`` key.

    Identity by default. ``mono_fold_output`` folds BOTH program channels onto
    that one output, for a mono cabinet with one full-range output on a
    2-channel amp. :func:`~jasper.camilla.emit.mono_sum_sources` owns the
    clip-safe recipe. The complement dest keeps its identity route and its
    terminal hard mute.

    The unity route is spelled ``gain: 0``, not ``fmt(0.0)``: the golden
    fixtures pin that literal.
    """

    def source(channel: int, gain: str, inverted: bool) -> str:
        return (
            f"{{ channel: {channel}, gain: {gain}, "
            f"inverted: {'true' if inverted else 'false'} }}"
        )

    lines = [
        "  master_gain:",
        f"    channels: {{ in: {FLAT_PROGRAM_WIDTH}, out: {FLAT_PROGRAM_WIDTH} }}",
        "    mapping:",
    ]
    for dest in range(FLAT_PROGRAM_WIDTH):
        sources = source(dest, "0", False) if dest != mono_fold_output else ", ".join(
            source(channel, fmt(gain_db), inverted)
            for channel, gain_db, inverted in mono_sum_sources()
        )
        lines.append(f"      - dest: {dest}")
        lines.append(f"        sources: [{sources}]")
    return "\n".join(lines)


def emit_sound_config(
    profile: SoundProfile,
    *,
    room_peqs: list[PeqFilter] | None = None,
    room_peqs_right: list[PeqFilter] | None = None,
    channel_delays_ms: tuple[float, float] | None = None,
    capture_device: str = DEFAULT_CAPTURE_DEVICE,
    playback_device: str = DEFAULT_PLAYBACK_DEVICE,
    capture_format: str = DEFAULT_CAPTURE_FORMAT,
    playback_format: str | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    chunksize: int | None = None,
    queuelimit: int | None = None,
    target_level: int | None = None,
    out_path: str | Path | None = None,
    profile_id: str | None = None,
    output_trim_db: float = 0.0,
    enable_rate_adjust: bool | None = None,
    playback_pipe_path: str | None = None,
    muted_outputs: Iterable[int] | None = None,
    mono_fold_output: int | None = None,
) -> str:
    """Build a CamillaDSP YAML config for the preference profile.

    Every optional axis is absent by default, and then leaves the emitted bytes
    unchanged.

    ``room_peqs_right`` is the multi-room leader bake: channel 0 gets
    ``room_peqs`` (the leader's seat), channel 1 gets ``room_peqs_right`` (the
    follower's), and preference EQ stays shared. ``None`` duplicates
    ``room_peqs``; ``[]`` bakes a FLAT right segment, so an uncalibrated
    follower never gets the wrong room's curve.

    ``channel_delays_ms`` (``(left_ms, right_ms)``, not negative) is static
    acoustic alignment at the listening seat, inside the per-room chain.
    Snapcast owns distributed clock and transport sync.

    ``playback_pipe_path`` is the BONDED-LEADER sink: a CamillaDSP ``File`` sink
    writes the corrected stereo program to snapserver's FIFO. Its format is
    ALWAYS ``DEFAULT_PIPE_SINK_FORMAT``, because snapserver's pipe source is a
    fixed-format wire contract, so an explicit ``playback_format`` with it is
    refused.

    ``enable_rate_adjust`` defaults to
    :func:`~jasper.camilla.config_contract.resolve_enable_rate_adjust`'s answer
    for this sink, and ``True`` is refused where that answers ``False``.

    ``muted_outputs`` hard-mutes the named playback channels with a ``Gain`` at
    ``-120 dB`` and ``mute: true`` as the LAST filter in the chain, so nothing
    after it can re-amplify. A topology with fewer physical outputs than the
    graph's width must not get full-range program on an output the household
    never declared. ``mono_fold_output`` folds BOTH program channels onto one
    playback channel and is refused unless the others are muted.
    :func:`flat_graph_channel_plan` derives both."""

    # `None` is the clockless File sink, for both resolvers below.
    sink_device = None if playback_pipe_path is not None else playback_device
    # See resolve_camilla_latency_for_devices for why the emitted devices decide
    # the fallback.
    chunksize, target_level, queuelimit = resolve_camilla_latency_for_devices(
        capture_device=capture_device,
        playback_device=sink_device,
        chunksize=chunksize,
        target_level=target_level,
        queuelimit=queuelimit,
    )
    if channel_delays_ms is not None:
        if len(channel_delays_ms) != 2:
            raise ValueError("channel_delays_ms must be a (left_ms, right_ms) pair")
        left_delay, right_delay = channel_delays_ms
        for label, value in (("left", left_delay), ("right", right_delay)):
            if not math.isfinite(float(value)):
                raise ValueError(f"{label} channel delay must be finite")
            if float(value) < 0.0:
                raise ValueError(f"{label} channel delay must be positive-only")
        channel_delays_ms = (float(left_delay), float(right_delay))
        if channel_delays_ms != (0.0, 0.0) and room_peqs_right is None:
            raise ValueError(
                "channel_delays_ms requires room_peqs_right so the two "
                "speaker channels have distinct room chains"
            )

    if playback_pipe_path is not None:
        # A presence check on the caller's argument, never a comparison with
        # the DEFAULT_PLAYBACK_FORMAT constant.
        if playback_format is not None:
            raise ValueError(
                "playback_pipe_path (bonded-leader pipe sink) is pinned to "
                f"DEFAULT_PIPE_SINK_FORMAT={DEFAULT_PIPE_SINK_FORMAT!r} — "
                "playback_format is not applicable to a pipe sink at all; "
                f"passing one explicitly (got {playback_format!r}) alongside "
                "playback_pipe_path is a caller bug, not a wire-format "
                "request; they are different axes"
            )
    if playback_format is None:
        playback_format = DEFAULT_PLAYBACK_FORMAT
    if enable_rate_adjust is None:
        enable_rate_adjust = resolve_enable_rate_adjust(sink_device)
    elif enable_rate_adjust and not resolve_enable_rate_adjust(sink_device):
        raise ValueError(
            "enable_rate_adjust=True on a sink CamillaDSP cannot rate-adjust "
            f"({'a File sink' if sink_device is None else sink_device}); pass "
            "enable_rate_adjust=False or omit it"
        )
    muted_channels = _normalize_muted_outputs(muted_outputs)
    mono_fold_output = _normalize_mono_fold_output(mono_fold_output, muted_channels)
    sound_filters = build_sound_filter_slots(profile)
    filter_yaml, chain_names, chain_names_right, trim_db = build_stereo_prefix(
        sound_filters,
        room_peqs or [],
        room_peqs_right=room_peqs_right,
        output_trim_db=output_trim_db,
        channel_delays_ms=channel_delays_ms,
    )
    if muted_channels:
        # Each mute goes LAST in its channel's chain. CamillaDSP applies a
        # step's filters in order and these per-channel steps are the pipeline's
        # last, so nothing downstream can re-amplify it. `chain_names_right is
        # None` means "duplicate left"; muting one channel needs both spelled.
        left_names = list(chain_names)
        right_names = list(
            chain_names if chain_names_right is None else chain_names_right
        )
        for index, names in enumerate((left_names, right_names)):
            if index in muted_channels:
                names.append(output_commission_mute_name(index))
        filter_yaml = "\n".join(
            [filter_yaml]
            + [
                line
                for index in sorted(muted_channels)
                for line in emit_gain_filter(
                    output_commission_mute_name(index),
                    STARTUP_MUTE_GAIN_DB,
                    mute=True,
                )
            ]
        )
        pipeline_yaml = emit_master_gain_pipeline(left_names, right_names)
    else:
        pipeline_yaml = emit_master_gain_pipeline(chain_names, chain_names_right)
    header_id = f" (id={profile_id})" if profile_id else ""
    devices_yaml = emit_devices_block(
        samplerate=sample_rate, chunksize=chunksize, queuelimit=queuelimit,
        target_level=target_level, enable_rate_adjust=enable_rate_adjust,
        capture_channels=FLAT_PROGRAM_WIDTH, capture_device=capture_device,
        capture_format=capture_format, playback_channels=FLAT_PROGRAM_WIDTH,
        playback_target=playback_device if playback_pipe_path is None else playback_pipe_path,
        playback_format=playback_format if playback_pipe_path is None else DEFAULT_PIPE_SINK_FORMAT,
        file_sink=playback_pipe_path is not None,
    )
    # A folded graph must not carry the identity claim.
    mixer_note = (
        "# preference-EQ filters. The `master_gain` mixer remains identity so\n"
        "# volume stays on CamillaDSP's main_volume fader."
        if mono_fold_output is None
        else (
            "# preference-EQ filters. The `master_gain` mixer folds both program\n"
            f"# channels onto output {mono_fold_output} at "
            f"{fmt(MONO_SUM_GAIN_DB)} dB each (clip-safe mono sum);\n"
            "# volume rides CamillaDSP's main_volume fader, not this mixer."
        )
    )
    yaml = f"""---
# Auto-generated JTS DSP config{header_id}.
# Source: jasper.sound.camilla_yaml.emit_sound_config
# DO NOT HAND-EDIT — update http://jts.local/sound/eq/ instead.
#
# Room-correction PEQs, when present, run before sound-curve /
{mixer_note}
# output_trim_db={trim_db:.3f}

{devices_yaml}

filters:
{filter_yaml}

mixers:
{_master_gain_mixer_yaml(mono_fold_output)}

pipeline:
{pipeline_yaml}
"""

    if out_path is not None:
        out_path = Path(out_path)
        if not out_path.parent.exists():
            raise FileNotFoundError(
                f"parent directory does not exist: {out_path.parent}"
            )
        atomic_write_text(out_path, yaml, mode=CONFIG_FILE_MODE)
        right_note = (
            f" room_peqs_right={len(room_peqs_right)}"
            if room_peqs_right is not None
            else ""
        )
        logger.info(
            "wrote sound config: %s (room_peqs=%d%s sound_filters=%d output_trim=%.3f)",
            out_path,
            len(room_peqs or []),
            right_note,
            len(sound_filters),
            trim_db,
        )
    return yaml


@dataclass(frozen=True)
class FlatChannelPlan:
    """How a flat graph addresses the topology's outputs. The two answers are
    only correct together (:func:`flat_graph_channel_plan`). The empty plan is
    the golden stereo graph.
    """

    muted_outputs: frozenset[int] = frozenset()
    mono_fold_output: int | None = None


def flat_graph_channel_plan(topology: OutputTopology | None = None) -> FlatChannelPlan:
    """The mute set and the mono fold for a flat graph.

    ``jasper.active_speaker.graph.output_contract`` owns which channels are unclaimed
    (``flat_graph_muted_outputs``). This adds which channel the program folds
    ONTO, and reads the topology once so the two describe one box.

    The fold is offered only for an explicit 1-channel full-range layout, and
    only when the topology mutes the other channel. That withholds the fold
    wherever muting is withheld: unconfigured, roleful/protected, or a mono box
    on an output past the graph.

    Fails SOFT (the empty plan) on a corrupt topology: ``classify_camilla_graph``
    and ``safe_graph_for_current_topology`` both fail closed on it.
    """

    from jasper.active_speaker.graph.output_contract import (  # lazy: keep topology off the base emitter path
        CONTRACT_NORMAL_MONO_FULL_RANGE,
        classify_output_contract,
        flat_full_range_outputs,
        flat_graph_muted_outputs,
    )
    from jasper.output.topology import OutputTopologyError  # lazy: keep topology off the base emitter path
    from jasper.output.topology_store import load_output_topology_strict  # lazy: keep topology off the base emitter path

    try:
        if topology is None:
            topology = load_output_topology_strict()
        contract = classify_output_contract(topology)
    except OutputTopologyError:
        return FlatChannelPlan()
    muted = flat_graph_muted_outputs(contract)
    fold = None
    if muted and contract.classification == CONTRACT_NORMAL_MONO_FULL_RANGE:
        (fold,) = flat_full_range_outputs(contract)
    return FlatChannelPlan(muted_outputs=muted, mono_fold_output=fold)


def emit_flat_outputd_cutover_config(
    *,
    out_path: str | Path | None = None,
    topology: OutputTopology | None = None,
) -> str:
    """Emit the flat outputd startup graph through the production generator, so
    the active DAC profile's latency floor reaches first boot.

    Every channel that the saved topology does not assign to a ``full_range``
    output is hard muted, so a mono topology boots a graph that CANNOT put
    program on an output it never declared;
    ``jasper.active_speaker.graph.proof.classify`` re-proves the mutes off this YAML
    and blocks an unmuted surplus channel. A mono topology also FOLDS: muting
    alone would leave the cabinet playing only the program's left channel.

    ``topology`` is a test seam; production reads the saved topology.
    """

    from jasper.fanin.coupling import RING_CAMILLA_GEOMETRY
    from jasper.active_speaker.graph.ring_wire import resolve_ring_wire

    # Capture and playback are both rings (ADR-0100), so pass the certified ring
    # geometry rather than a box floor: the ioplug pins the ring's period bytes
    # min==max, so a 1024-frame chunk cannot negotiate either ring.
    #
    # The wire comes from the resolver `capture_kwargs_for_coupling` reads, so
    # the startup graph and a live `/sound/` re-emit declare one width. No
    # topology: a roleful box is seeded from the driver-domain emitters instead.
    wire = resolve_ring_wire()
    plan = flat_graph_channel_plan(topology)

    return emit_sound_config(
        SoundProfile(enabled=False),
        capture_format=wire.sample_format,
        playback_format=wire.sample_format,
        **RING_CAMILLA_GEOMETRY,
        muted_outputs=plan.muted_outputs,
        mono_fold_output=plan.mono_fold_output,
        out_path=out_path,
    )


# CamillaDSP itself loads the flat boot graph, not only a group-jasper daemon, so
# it is world-readable, wider than `CONFIG_FILE_MODE`.
FLAT_CUTOVER_MODE = 0o644


@dataclass(frozen=True)
class RenderedFlatConfig:
    path: Path
    text: str
    changed: bool


@dataclass(frozen=True)
class FlatCutoverRender:
    config_dir: Path
    rendered: tuple[RenderedFlatConfig, ...]

    @property
    def changed(self) -> bool:
        return any(item.changed for item in self.rendered)


def render_flat_cutover_configs(
    *,
    config_dir: str | Path | None = None,
    topology: OutputTopology | None = None,
) -> FlatCutoverRender:
    """Write the flat startup config, WRITE-ON-CHANGE. The single writer.

    Two callers must produce a byte-identical file, or the box's graph depends
    on which one ran last: ``deploy/install.sh`` (``jasper-sound
    render-flat-cutover``) and ``jasper-audio-hardware-reconcile``. The
    reconciler runs on every boot and every sound-card event, so an
    unconditional write would churn mtimes and hide a real graph change. The
    mode is asserted on every pass, so a file left narrow is repaired.

    An unreadable existing config file counts as "different". A write failure
    raises: the caller decides whether that is fatal.

    **A corrupt saved TOPOLOGY raises ``OutputTopologyError`` and writes
    nothing**; a missing one renders the golden unmuted graph, which is correct
    for a fresh box. ``flat_graph_channel_plan`` fails SOFT (mutes nothing), and
    the reconciler has no guard behind it: CamillaDSP loads this file on its
    next start with no ordering to the render, so a soft failure would replace
    a healthy width-matched graph with an unmuted one and log success.
    """

    if topology is None:
        # A corrupt artifact must raise HERE, not become "mute nothing". A
        # missing file returns an empty draft and does not raise.
        from jasper.output.topology_store import load_output_topology_strict  # lazy: topology needed only for cutover

        topology = load_output_topology_strict()
    directory = Path(config_dir) if config_dir is not None else BASE_CONFIG_PATH.parent
    entries: list[tuple[str, str]] = [
        (BASE_CONFIG_PATH.name, emit_flat_outputd_cutover_config(topology=topology)),
    ]
    rendered: list[RenderedFlatConfig] = []
    for name, text in entries:
        path = directory / name
        try:
            unchanged = path.read_text(encoding="utf-8") == text
        except OSError:
            unchanged = False
        if not unchanged:
            atomic_write_text(path, text, mode=FLAT_CUTOVER_MODE)
        else:
            path.chmod(FLAT_CUTOVER_MODE)
        rendered.append(
            RenderedFlatConfig(path=path, text=text, changed=not unchanged)
        )
    return FlatCutoverRender(config_dir=directory, rendered=tuple(rendered))


def sound_config_path(config_dir: str | Path) -> Path:
    return Path(config_dir) / SOUND_CONFIG_NAME


def sound_audition_config_path(config_dir: str | Path) -> Path:
    return Path(config_dir) / SOUND_AUDITION_CONFIG_NAME


def is_base_config(path: str | Path | None) -> bool:
    return Path(path) == BASE_CONFIG_PATH if path else False


def is_jts_generated_config(
    path: str | Path | None,
    *,
    config_dir: str | Path,
) -> bool:
    if not path:
        return False
    cfg_path = Path(path)
    return cfg_path.parent == Path(config_dir) and bool(
        _JTS_GENERATED_RE.match(cfg_path.name)
    )


def extract_room_peqs_from_config_text(text: str) -> list[PeqFilter]:
    """Extract generated room-correction PEQs from a CamillaDSP YAML.

    A parser for the shapes this module emits, with no YAML dependency. It reads
    the SOLO/left chain only (``peq_*`` / ``room_peq_*``): right-channel
    leader-bake filters (``peq_r*`` / ``room_peq_r*``) are deliberately NOT
    matched, so the multi-room leader must compose from STORED per-speaker
    profiles, never by re-extracting a woven config.
    """

    try:
        filters_text = text.split("\nfilters:\n", 1)[1].split("\nmixers:\n", 1)[0]
    except IndexError:
        return []

    blocks: list[tuple[str, str]] = []
    current_name: str | None = None
    current_lines: list[str] = []
    for line in filters_text.splitlines():
        match = re.match(r"^  ([A-Za-z0-9_]+):\s*$", line)
        if match:
            if current_name is not None:
                blocks.append((current_name, "\n".join(current_lines)))
            current_name = match.group(1)
            current_lines = []
            continue
        if current_name is not None:
            current_lines.append(line)
    if current_name is not None:
        blocks.append((current_name, "\n".join(current_lines)))

    # A re-emit from this extraction alone would silently DROP the follower's
    # correction.
    if any(
        re.fullmatch(r"(?:room_)?peq_r\d+", name) for name, _ in blocks
    ):
        logger.warning(
            "event=sound.extract_room_peqs result=right_channel_ignored "
            "detail=leader-bake right-channel (*_r*) filters present and "
            "NOT extracted; re-emitting from this extraction alone would "
            "drop the follower's correction — compose from stored profiles"
        )

    peqs: list[PeqFilter] = []
    for name, block in blocks:
        if not (re.fullmatch(r"peq_\d+", name) or re.fullmatch(r"room_peq_\d+", name)):
            continue
        if "type: Biquad" not in block or not re.search(
            r"^\s+type:\s+Peaking\s*$", block, re.M
        ):
            continue
        values: dict[str, float] = {}
        for key in ("freq", "q", "gain"):
            match = re.search(rf"^\s+{key}:\s+([-+]?\d+(?:\.\d+)?)\s*$", block, re.M)
            if not match:
                break
            values[key] = float(match.group(1))
        else:
            peqs.append(
                PeqFilter(freq=values["freq"], q=values["q"], gain=values["gain"])
            )
    return peqs


def extract_room_peqs_from_config(path: str | Path | None) -> list[PeqFilter]:
    if not path:
        return []
    cfg_path = Path(path)
    try:
        return extract_room_peqs_from_config_text(cfg_path.read_text())
    except FileNotFoundError:
        logger.info("active CamillaDSP config path not readable: %s", cfg_path)
    except OSError as e:
        logger.warning("could not inspect CamillaDSP config %s: %s", cfg_path, e)
    return []
