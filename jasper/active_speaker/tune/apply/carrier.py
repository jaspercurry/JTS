# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Graph-carrier dispatch for preference-EQ apply over any loaded CamillaDSP graph.

The ``/sound`` preference-EQ apply path re-emits the running CamillaDSP config
with the preference (and preserved room-correction) filters folded in. Resolve
the loaded graph to a *carrier* that knows how to re-emit itself. A graph that
cannot host program-domain EQ without dropping driver protection raises
:class:`CarrierCannotHostEq`.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, TypedDict, cast

from jasper.active_speaker.graph.emit.flat import (
    FlatChannelPlan, emit_sound_config, extract_room_peqs_from_config, extract_room_peqs_from_config_text,
    flat_graph_channel_plan, is_base_config, is_jts_generated_config, sound_audition_config_path, sound_config_path,
)
from jasper.active_speaker.state_paths import baseline_candidate_config_path, baseline_config_path
from jasper.fanin.coupling import capture_half
from jasper.platform.atomic_io import CONFIG_FILE_MODE, atomic_write_text

if TYPE_CHECKING:
    from jasper.active_speaker.tune.review import AppliedTune

logger = logging.getLogger(__name__)

_SOUND_SOURCE_LINE = "# Source: jasper.sound.camilla_yaml.emit_sound_config"


class EmitSoundConfigKwargs(TypedDict, total=False):
    room_peqs_right: Any
    channel_delays_ms: Any
    playback_pipe_path: str | None
    capture_device: str
    capture_format: str
    playback_device: str
    playback_format: str
    chunksize: int
    target_level: int
    queuelimit: int


class CarrierCannotHostEq(RuntimeError):
    """The loaded CamillaDSP graph cannot safely host preference EQ.

    A fail-CLOSED signal, NOT a server error: the stereo ``emit_sound_config``
    template would collapse N driver outputs to 2 and drop every crossover,
    limiter and protective high-pass. ``reason_code`` is stable (the UI branches
    on it); ``message`` is household-readable.
    """

    def __init__(
        self,
        reason_code: str,
        message: str,
        *,
        carrier_kind: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.message = message
        self.carrier_kind = carrier_kind

    def to_payload(self) -> dict[str, str]:
        """Typed body for an HTTP 200 response."""
        return {
            "status": "blocked",
            "reason_code": self.reason_code,
            "message": self.message,
        }


@dataclass(frozen=True)
class ReemitResult:
    """``yaml`` is the emitted config text (the durable path also writes it to
    ``out_path``); ``room_peq_count`` is how many room PEQs it carries."""

    yaml: str
    room_peq_count: int
    applied_profile: dict[str, Any] = field(default_factory=dict)


class _StereoHostCarrier:
    """Re-emit for graphs the stereo emitter owns (flat baseline + JTS
    sound/correction)."""

    def __init__(
        self,
        kind: str,
        current_path: str | Path | None,
        *,
        guard_flat_topology: bool = True,
    ) -> None:
        self.kind = kind
        self._current_path = current_path
        # A stereo-host graph is a 2-channel passthrough, so on a protected
        # tweeter role full-range program would reach a compression driver;
        # prepare_eq() refuses.
        from jasper.active_speaker.graph.proof.flat import (  # lazy: test_sound_graph_carrier patches the topology refusal
            flat_program_graph_block,
        )

        self._eq_block = flat_program_graph_block() if guard_flat_topology else None
        self.can_host_eq = self._eq_block is None
        # The saved topology may claim fewer outputs than the graph's two. The
        # rest must be hard muted, or this re-emit lands full-range program on
        # an output the household never declared (on the deploy path it replaces
        # the graph that the statefile guard just approved). Without the fold,
        # saving EQ on a mono box would silently un-fold it.
        self._flat_channel_plan = (
            flat_graph_channel_plan() if guard_flat_topology else FlatChannelPlan()
        )

    def destination(self, result: ReemitResult, config_dir: str | Path, *, audition: bool = False) -> Path:
        return sound_audition_config_path(config_dir) if audition else sound_config_path(config_dir)

    def _compute_room_peqs(self) -> list:
        raise NotImplementedError

    def _resolve_member_kwargs(self, member_kwargs: dict | None) -> dict:
        # None reads the grouping state from disk; the bonded-leader bake passes
        # its already-resolved kwargs.
        if member_kwargs is None:
            from jasper.grouping.member_config import member_camilla_kwargs

            member_kwargs = member_camilla_kwargs()
        return member_kwargs

    def _validate_member_kwargs(self, member_kwargs: dict) -> None:
        """Carrier-specific guard after grouping policy is resolved."""

    def _channel_plan_for(
        self, emit_kwargs: Mapping[str, object]
    ) -> FlatChannelPlan:
        """The hard mutes and the mono fold to apply to THIS re-emit.

        The empty plan on a ``playback_pipe_path`` sink (bonded-leader Snapcast
        FIFO): the pipe carries the SHARED stereo program, so a mute or fold
        there would change it for every follower. A passive member's own channel
        pick is receiver-side, in ``jasper-outputd``'s ``ChannelPick``.
        """

        if emit_kwargs.get("playback_pipe_path"):
            return FlatChannelPlan()
        return self._flat_channel_plan

    def prepare_eq(self, *, member_kwargs: dict | None = None) -> dict:
        if self._eq_block is not None:
            from jasper.active_speaker.graph.proof.flat import (  # lazy: keep graph verification off the base emitter import path
                FLAT_PROGRAM_GRAPH_NOT_AUTHORIZED, FLAT_PROGRAM_GRAPH_PROTECTED_TWEETER,
                FLAT_PROGRAM_GRAPH_UNCONFIGURED,
            )

            block_code, block_detail = self._eq_block
            if block_code == FLAT_PROGRAM_GRAPH_UNCONFIGURED:
                raise CarrierCannotHostEq(
                    block_code,
                    "No speaker layout is configured, so sound EQ cannot be "
                    "applied. Save an explicit passive mono or stereo layout, "
                    "or finish the protected active-speaker setup first. Audio "
                    "remains parked.",
                )
            if block_code == FLAT_PROGRAM_GRAPH_PROTECTED_TWEETER:
                raise CarrierCannotHostEq(
                    block_code,
                    "This speaker is running a flat full-range setup with no "
                    f"crossover, so it can't safely host sound EQ: "
                    f"{block_detail}. Adjusting EQ would send full-range "
                    "audio to a protected tweeter. Save an explicit passive "
                    "layout only if the speaker has a built-in passive crossover, "
                    "or finish the protected active-speaker setup. Your driver "
                    "protection is unchanged.",
                )
            raise CarrierCannotHostEq(
                FLAT_PROGRAM_GRAPH_NOT_AUTHORIZED,
                "The saved speaker layout does not authorize a flat sound "
                f"graph: {block_detail}. Save an explicit passive mono or stereo "
                "layout, or finish the protected active-speaker setup first.",
            )
        member_kwargs = self._resolve_member_kwargs(member_kwargs)
        self._validate_member_kwargs(member_kwargs)
        return member_kwargs

    def reemit(
        self,
        profile,
        *,
        out_path: str | Path | None = None,
        profile_id: str | None = None,
        output_trim_db: float = 0.0,
        member_kwargs: dict | None = None,
        room_peqs: list | None = None,
        fanin_coupling_capture_kwargs: dict | None = None,
    ) -> ReemitResult:
        member_kwargs = self.prepare_eq(member_kwargs=member_kwargs)

        emit_kwargs = cast(EmitSoundConfigKwargs, dict(member_kwargs))
        # PRECEDENCE, and why a pipe sink still takes the capture half:
        # apply_capture_precedence.
        emit_kwargs = apply_capture_precedence(
            emit_kwargs,
            fanin_coupling_capture_kwargs,
            member_kwargs=member_kwargs,
        )
        room_peqs = self._compute_room_peqs() if room_peqs is None else list(room_peqs)
        plan = self._channel_plan_for(emit_kwargs)
        yaml = emit_sound_config(
            profile,
            room_peqs=room_peqs,
            out_path=out_path,
            profile_id=profile_id,
            output_trim_db=output_trim_db,
            muted_outputs=plan.muted_outputs,
            mono_fold_output=plan.mono_fold_output,
            **emit_kwargs,
        )
        return ReemitResult(yaml=yaml, room_peq_count=len(room_peqs))


class _BaseFlatCarrier(_StereoHostCarrier):
    """The JTS flat baseline (outputd-cutover). No room PEQs to preserve."""

    def __init__(self, current_path: str | Path | None) -> None:
        super().__init__("base_flat", current_path)

    def _compute_room_peqs(self) -> list:
        return []


class _SoundOrCorrectionCarrier(_StereoHostCarrier):
    """A JTS-generated sound/correction config. Preserve its room PEQs."""

    def __init__(self, current_path: str | Path | None) -> None:
        super().__init__("sound_or_correction", current_path)

    def _compute_room_peqs(self) -> list:
        return extract_room_peqs_from_config(self._current_path)


class _ProgramBakeCarrier(_SoundOrCorrectionCarrier):
    """Active-leader camilla#1 program bake, safe only as a pipe sink.

    This instance owns the 2-channel program domain and writes it to Snapcast's
    FIFO; the second instance owns driver protection. So it may host program
    EQ, but only while the re-emit keeps the File -> Snap FIFO sink.
    """

    def __init__(self, current_path: str | Path | None) -> None:
        # No DAC behind this graph, so the protected-tweeter guard does not
        # apply; _validate_member_kwargs proves the pipe sink instead.
        _StereoHostCarrier.__init__(
            self,
            "active_leader_program_bake",
            current_path,
            guard_flat_topology=False,
        )

    def _validate_member_kwargs(self, member_kwargs: dict) -> None:
        if member_kwargs.get("playback_pipe_path"):
            return
        raise CarrierCannotHostEq(
            "program_bake_pipe_unavailable",
            "CamillaDSP is running the active-leader program bake, but the "
            "current grouping state does not resolve to the Snapcast pipe sink. "
            "JTS cannot safely rewrite this grouped graph until the speaker is "
            "reconciled or ungrouped.",
        )

    def reemit(
        self,
        profile,
        *,
        out_path: str | Path | None = None,
        profile_id: str | None = None,
        output_trim_db: float = 0.0,
        member_kwargs: dict | None = None,
        room_peqs: list | None = None,
        fanin_coupling_capture_kwargs: dict | None = None,
    ) -> ReemitResult:
        result = super().reemit(
            profile,
            room_peqs=room_peqs,
            profile_id=profile_id,
            output_trim_db=output_trim_db,
            member_kwargs=member_kwargs,
            fanin_coupling_capture_kwargs=fanin_coupling_capture_kwargs,
        )
        yaml = _restamp_program_bake_source(result.yaml)
        if out_path is not None:
            out_path = Path(out_path)
            if not out_path.parent.exists():
                raise FileNotFoundError(
                    f"parent directory does not exist: {out_path.parent}"
                )
            atomic_write_text(out_path, yaml, mode=CONFIG_FILE_MODE)
        return ReemitResult(yaml=yaml, room_peq_count=result.room_peq_count)


class _ActiveGraphCarrier:
    """The applied speaker candidate with household preference EQ."""

    kind = "active"

    def __init__(self, current_path: str | Path | None, *, is_baseline: bool) -> None:
        self._current_path = current_path
        self._is_baseline = is_baseline
        # The /sound follower-block (HTTP 409) usually refuses a bonded member
        # first; this is the backstop.
        self.can_host_eq = is_baseline and not _bonded_active_member()

    def prepare_eq(self, *, member_kwargs: dict | None = None, tune: AppliedTune | None = None) -> AppliedTune:
        if not self._is_baseline:
            raise CarrierCannotHostEq(
                "eq_on_active_not_wired",
                "This speaker is running an active-crossover setup that isn't a "
                "saved baseline yet (it's still in bring-up). Adjusting sound EQ "
                "on top of it isn't available — your crossover and driver "
                "protection are unchanged.",
            )
        # Distributed active graphs cannot host household EQ on the driver instance.
        if member_kwargs is not None or _bonded_active_member():
            raise CarrierCannotHostEq(
                "eq_on_active_bonded_member",
                "This active speaker is part of (or joining) a speaker group right "
                "now. Adjusting its sound EQ while grouped isn't available yet — "
                "ungroup it first. Your crossover and driver protection are "
                "unchanged.",
            )
        return tune if tune is not None else _load_active_tune_for_eq()

    def reemit(
        self,
        profile,
        *,
        out_path: str | Path | None = None,
        profile_id: str | None = None,
        output_trim_db: float = 0.0,
        member_kwargs: dict | None = None,
        room_peqs: list | None = None,
        fanin_coupling_capture_kwargs: dict | None = None,
        tune: AppliedTune | None = None,
    ) -> ReemitResult:
        tune = self.prepare_eq(member_kwargs=member_kwargs, tune=tune)
        del fanin_coupling_capture_kwargs, room_peqs
        result = _compile_active_baseline_with_eq(profile, output_trim_db=output_trim_db, tune=tune)
        if out_path is not None:
            target = self.destination(result, Path(out_path).parent)
            atomic_write_text(target, result.yaml, mode=CONFIG_FILE_MODE)
        return result

    def destination(self, result: ReemitResult, config_dir: str | Path, *, audition: bool = False) -> Path:
        if audition:
            return sound_audition_config_path(config_dir)
        return baseline_candidate_config_path(
            result.yaml,
            Path(config_dir) / baseline_config_path().name,
        )


class _UnknownCarrier:
    """A config JTS did not generate. Fail closed — never re-emit over it."""

    kind = "unknown"
    can_host_eq = False

    def __init__(self, current_path: str | Path | None) -> None:
        self._current_path = current_path

    def reemit(self, profile, **kwargs) -> NoReturn:
        self.prepare_eq()

    def prepare_eq(self) -> NoReturn:
        raise CarrierCannotHostEq(
            "unknown_config",
            "CamillaDSP is running a configuration JTS didn't generate, so "
            "JTS can't safely add sound EQ on top of it. Reset to the JTS "
            "baseline or apply room correction first.",
        )


class _ParkedCarrier(_UnknownCarrier):
    """The all-muted PARKED graph. It hosts no EQ and feeds no ring, so a
    reconcile has nothing to re-emit."""

    kind = "parked"

    def prepare_eq(self) -> NoReturn:
        from jasper.active_speaker.tune.apply.select import (  # lazy: import cost, the graph tree loads only for a parked graph
            parked_muted_exits,
        )

        raise CarrierCannotHostEq(
            "speaker_parked",
            "The speaker is parked, so every output is muted. Next: "
            f"{parked_muted_exits()}.",
        )


def _bonded_active_member() -> bool:
    """True when this speaker is an ACTIVE member of a running bond, read fresh.
    The lazy import keeps grouping state off the wizard's base path."""
    from jasper.grouping.config import is_active_member, load_config

    return is_active_member(load_config())


def _load_active_tune_for_eq() -> AppliedTune:
    from jasper.active_speaker.tune.bank import CandidateBankRefusal  # lazy: candidate lookup boundary
    from jasper.active_speaker.tune.review import load_applied_tune  # lazy: active graph owner

    try:
        return load_applied_tune()
    except (CandidateBankRefusal, OSError, ValueError) as exc:
        raise CarrierCannotHostEq("active_baseline_compile_unavailable", f"Could not load the saved speaker tune: {exc}") from exc


def _compile_active_baseline_with_eq(profile, *, output_trim_db: float = 0.0, tune: AppliedTune | None = None) -> ReemitResult:
    from jasper.active_speaker.tune.review import compile_applied_tune  # lazy: active graph owner
    from jasper.sound.profile import build_sound_filter_slots  # lazy: profile DSP imports NumPy

    tune = tune if tune is not None else _load_active_tune_for_eq()
    try:
        text, prepared = compile_applied_tune(tune,
            preference_filters=build_sound_filter_slots(profile), output_trim_db=output_trim_db)
    except (OSError, ValueError) as exc:
        raise CarrierCannotHostEq("active_baseline_compile_unavailable", f"Could not compile the saved speaker tune: {exc}") from exc
    prepared["config"]["sound_layer"] = {"profile": profile.to_dict(), "output_trim_db": output_trim_db}
    return ReemitResult(text, len(extract_room_peqs_from_config_text(text)), prepared)


def _classify_loaded_config(current_path: str | Path) -> dict | None:
    """Classify the loaded config text with the active-speaker safety classifier,
    the one ``runtime_contract.classify_camilla_graph`` keys on, so the carrier
    and the verifier cannot drift.

    A roleful graph is recognised by its per-driver split mixer, not by a
    ``# Source:`` comment that a CamillaDSP round-trip could strip, nor by its
    file name. ``None`` for an unreadable config, which then takes the
    fail-closed unknown carrier. The lazy import keeps the classifier's deps
    out of the socket-activated wizard process.
    """
    from jasper.active_speaker.graph.proof.loaded_graph import classify_camilla_config_text

    try:
        text = Path(current_path).read_text()
    except OSError:
        return None
    return classify_camilla_config_text(text)


def _restamp_program_bake_source(yaml: str) -> str:
    from jasper.active_speaker.graph.emit.program_bake import ACTIVE_PROGRAM_BAKE_SOURCE

    program_source_line = f"# Source: {ACTIVE_PROGRAM_BAKE_SOURCE}"
    if program_source_line in yaml:
        return yaml
    if _SOUND_SOURCE_LINE not in yaml:
        raise CarrierCannotHostEq(
            "program_bake_source_marker_missing",
            "JTS rebuilt the active-leader program bake, but could not preserve "
            "its source marker. The graph was not loaded; your driver protection "
            "is unchanged.",
        )
    return yaml.replace(_SOUND_SOURCE_LINE, program_source_line, 1)


def carrier_for_loaded_config(current_path, *, config_dir):
    """Resolve the loaded CamillaDSP config to the carrier that can re-emit it.
    A missing, unreadable or foreign config is unknown, and fails closed.

    Order is safety-critical. The base config is an exact path match and never
    roleful. Then **content beats name**: an active-speaker graph goes to the
    active carrier *even if it is named like a sound/correction config*, so it
    is never re-emitted through the stereo template without its crossover,
    limiter and protective HP. There the ``# Source:`` header decides whether it
    is the EQ-hostable *baseline* (``ACTIVE_BASELINE_SOURCE``) or another split
    graph, such as a measurement program, that refuses. The
    ``is_jts_generated_config`` name match comes last.
    """
    if not current_path:
        return _UnknownCarrier(current_path)
    if is_base_config(current_path):
        return _BaseFlatCarrier(current_path)
    summary = _classify_loaded_config(current_path)
    if summary and summary.get("classification") == "active_startup_candidate":
        from jasper.active_speaker.graph.output_contract import ACTIVE_BASELINE_SOURCE

        is_baseline = summary.get("source") == ACTIVE_BASELINE_SOURCE
        return _ActiveGraphCarrier(current_path, is_baseline=is_baseline)
    if summary:
        from jasper.active_speaker.graph.proof.loaded_graph import (  # lazy: import cost, as _classify_loaded_config
            CAMILLA_CLASS_ACTIVE_PARKED, CAMILLA_CLASS_PROGRAM_BAKE,
        )

        if summary.get("classification") == CAMILLA_CLASS_ACTIVE_PARKED:
            return _ParkedCarrier(current_path)
        if summary.get("classification") == CAMILLA_CLASS_PROGRAM_BAKE:
            return _ProgramBakeCarrier(current_path)
    if is_jts_generated_config(current_path, config_dir=config_dir):
        return _SoundOrCorrectionCarrier(current_path)
    return _UnknownCarrier(current_path)


def loaded_config_carries_sound_profile(current_path, *, config_dir) -> bool:
    """True when the loaded graph is one the sound reconcile writes the saved profile into."""
    carrier = carrier_for_loaded_config(current_path, config_dir=config_dir)
    if isinstance(carrier, _ActiveGraphCarrier):
        return carrier.can_host_eq
    return isinstance(carrier, _SoundOrCorrectionCarrier)


def eq_block_for_loaded_config(*, current_path, config_dir) -> CarrierCannotHostEq | None:
    """The refusal that saving EQ on the loaded graph would meet, or ``None``.
    Preview and save still validate the resulting graph."""
    carrier = carrier_for_loaded_config(current_path, config_dir=config_dir)
    try:
        carrier.prepare_eq()
    except CarrierCannotHostEq as refusal:
        return refusal
    return None


def apply_capture_precedence(
    emit_kwargs: Mapping[str, object],
    fanin_coupling_capture_kwargs: Mapping[str, object] | None,
    *,
    member_kwargs: Mapping[str, object] | None,
) -> EmitSoundConfigKwargs:
    """Apply capture-precedence policy to an ``emit_sound_config`` kwargs dict.

    The coupling is END-TO-END, but only its PLAYBACK half is ever owned by a
    more-specific topology: a member's ``playback_pipe_path`` owns the sink, so
    that emit takes :func:`~jasper.fanin.coupling.capture_half` only. It must
    still take THAT — dropping the capture half too re-emits a bonded leader's
    LIVE camilla#1 onto the tap an armed ring took fan-in off, silencing the
    whole bond. Everything else takes both halves. Empty coupling kwargs return
    the input unchanged (detached, for callers to mutate).
    """

    if not fanin_coupling_capture_kwargs:
        return cast(EmitSoundConfigKwargs, dict(emit_kwargs))
    merged = dict(emit_kwargs)
    if (member_kwargs or {}).get("playback_pipe_path"):
        merged.update(capture_half(fanin_coupling_capture_kwargs))
    else:
        merged.update(fanin_coupling_capture_kwargs)
    return cast(EmitSoundConfigKwargs, merged)
