# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Sound state and the profile/settings apply engine behind the /sound/ pages.

:mod:`jasper.web.sound_setup` owns the HTTP surface; this module owns the
``/state`` payload and the apply, settings and live-draft paths that
serialize behind one write lock.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from jasper.active_speaker.graph.ring_wire import capture_kwargs_for_coupling
from jasper.active_speaker.tune.apply.live_edit import does_live_edits, plan_live_edit_for
from jasper.camilla import client as camilla_client
from jasper.camilla.apply import (
    DspWriterLockTimeout, dsp_write_epoch, dsp_write_epoch_from_state, dsp_writer_lock, last_dsp_apply_state,
)
from jasper.platform.log_event import log_event
from jasper.sound.profile import (
    ADVANCED_GAIN_LIMIT_DB,
    CUT_MAX_Q,
    MAX_FREQ_HZ,
    MAX_PARAMETRIC_BANDS,
    MAX_Q,
    MIN_FREQ_HZ,
    MIN_Q,
    SIMPLE_EQ_LIMIT_DB,
    SoundProfile,
    build_sound_filters,
    curve_payload,
    estimate_headroom_db,
    load_profile_library,
    load_profile,
    profile_library_payload,
    simple_bands_payload,
)
from jasper.camilla.volume_floor import (  # aliased so local `output_trim_db` vars don't shadow it
    DEFAULT_VOLUME_FLOOR_DB,
    VOLUME_FLOOR_MAX_DB,
    VOLUME_FLOOR_MIN_DB,
)
from jasper.sound.settings import (  # aliased so local `output_trim_db` vars don't shadow it
    HEADROOM_TRIM_MAX_DB,
    SoundSettings,
    load_sound_settings,
    output_trim_db as _output_trim,
    save_sound_settings,
)

from ._common import SOUND_BUSY, SOUND_NO_ANSWER

logger = logging.getLogger(__name__)


LIVE_DRAFT_UNAVAILABLE_LOG_INTERVAL_SEC = 30.0

_live_draft_unavailable_log_at: dict[str, float] = {}


# Profile Apply and the EQ/setup settings pages both replace the live DSP graph from
# persisted Sound state: one lock over fresh read, durable write and live side
# effects keeps the final profile, settings and graph one ordered result.
_sound_state_write_lock = threading.Lock()
_LAST_DSP_APPLY_SNAPSHOT_UNSET = object()
# "Nobody probed the loaded graph on this response", distinct from "probed, and it
# can host EQ", so a payload built without a live CamillaDSP read never claims the
# /sound/eq/ editor is usable.
_EQ_CARRIER_NOT_PROBED = object()
_SOUND_SETTINGS_FIELDS = frozenset({
    "headroom_trim_db",
    "match_loudness",
    "volume_floor_db",
})


def _camilla():
    return camilla_client.primary_controller()


def _state_payload(
    profile: SoundProfile,
    *,
    library_path: str | Path | None = None,
    include_library: bool = False,
    settings_snapshot: SoundSettings | None = None,
    last_dsp_apply_snapshot: Mapping[str, Any] | None | object = (
        _LAST_DSP_APPLY_SNAPSHOT_UNSET
    ),
    eq_block: Any = _EQ_CARRIER_NOT_PROBED,
) -> dict[str, Any]:
    if last_dsp_apply_snapshot is _LAST_DSP_APPLY_SNAPSHOT_UNSET:
        last_dsp_apply = last_dsp_apply_state()
    elif last_dsp_apply_snapshot is None:
        last_dsp_apply = None
    else:
        last_dsp_apply = dict(last_dsp_apply_snapshot)
    settings = (
        settings_snapshot
        if settings_snapshot is not None
        else load_sound_settings()
    )

    payload = {
        "profile": profile.to_dict(),
        "curves": curve_payload(),
        "headroom_db": estimate_headroom_db(profile),
        # 0 when the profile is disabled OR flat: the page opens on Off or Saved by it.
        "filter_count": len(build_sound_filters(profile)),
        "sound_settings": settings.to_dict(),
        "output_trim_db": _output_trim(profile, settings),
        "limits": {
            "simple_gain_db": SIMPLE_EQ_LIMIT_DB,
            "advanced_gain_db": ADVANCED_GAIN_LIMIT_DB,
            "max_parametric_bands": MAX_PARAMETRIC_BANDS,
            "min_freq_hz": MIN_FREQ_HZ,
            "max_freq_hz": MAX_FREQ_HZ,
            "min_q": MIN_Q,
            "max_q": MAX_Q,
            "cut_max_q": CUT_MAX_Q,
            "simple_bands": simple_bands_payload(),
            "headroom_trim_max_db": HEADROOM_TRIM_MAX_DB,
            "volume_floor_min_db": VOLUME_FLOOR_MIN_DB,
            "volume_floor_max_db": VOLUME_FLOOR_MAX_DB,
            "volume_floor_default_db": DEFAULT_VOLUME_FLOOR_DB,
        },
        "last_dsp_apply": last_dsp_apply,
        "dsp_write_epoch": dsp_write_epoch_from_state(last_dsp_apply),
        "eq_carrier": (
            {"status": "unknown"}
            if eq_block is _EQ_CARRIER_NOT_PROBED
            else {"status": "ok"} if eq_block is None
            else eq_block.to_payload()
        ),
    }
    if include_library:
        payload["profile_library"] = profile_library_payload(
            load_profile_library(library_path)
        )
    return payload


def _log_live_draft_unavailable(
    *,
    reason: str,
    output_trim_db: float,
    room_peq_count: int,
    sound_filter_count: int,
    error: Exception | None = None,
) -> None:
    now = time.monotonic()
    last = _live_draft_unavailable_log_at.get(reason, 0.0)
    if now - last < LIVE_DRAFT_UNAVAILABLE_LOG_INTERVAL_SEC:
        return
    _live_draft_unavailable_log_at[reason] = now
    log_event(
        logger,
        "sound.live_draft",
        level=logging.WARNING,
        result="unavailable",
        reason=reason,
        output_trim=f"{output_trim_db:.1f}",
        room_peqs=room_peq_count,
        sound_filters=sound_filter_count,
        err=repr(error),
    )


async def _apply_profile(
    profile: SoundProfile,
    *,
    profile_path: str | Path,
    library_path: str | Path | None = None,
    config_dir: str | Path,
    camilla_factory: Callable[[], Any] = _camilla,
) -> dict[str, Any]:
    # Read settings only after entering the lock, and keep the profile write and the
    # live emit together, so neither can finish with the other's stale half.
    with _sound_state_write_lock:
        settings = load_sound_settings()
        apply_state, out_path, stamped = await _load_profile_config(
            profile.with_timestamp(),
            profile_path=profile_path,
            config_dir=config_dir,
            camilla_factory=camilla_factory,
            source="sound",
            persist_profile=True,
            output_trim_db=_output_trim(profile, settings),
        )
    log_event(
        logger,
        "sound.apply",
        enabled=str(stamped.enabled),
        curve=stamped.curve_id,
        simple=(
            f"{stamped.simple_eq.sub_bass_db:.1f}/"
            f"{stamped.simple_eq.bass_db:.1f}/"
            f"{stamped.simple_eq.mid_db:.1f}/"
            f"{stamped.simple_eq.presence_db:.1f}/"
            f"{stamped.simple_eq.treble_db:.1f}"
        ),
        bands=len(stamped.parametric_bands),
        room_peqs=apply_state.room_peq_count or 0,
        config=out_path,
        op_id=apply_state.op_id,
    )
    # Outside the lock: unrelated file I/O. The captured settings keep the response
    # coherent with the DSP transaction.
    payload = _state_payload(
        stamped,
        library_path=library_path,
        include_library=library_path is not None,
        settings_snapshot=settings,
        last_dsp_apply_snapshot=apply_state.to_dict(),
    )
    payload["active_config_path"] = str(out_path)
    payload["preserved_room_peqs"] = apply_state.room_peq_count or 0
    payload["last_dsp_apply"] = apply_state.to_dict()
    payload["dsp_write_epoch"] = apply_state.op_id
    return payload


def _carrier_refusal(exc: BaseException):
    """Return the ``CarrierCannotHostEq`` behind ``exc``, else ``None``.

    It arrives raw from the live-draft path and the durable path's pre-lock check,
    and as the ``__cause__`` of a ``DspApplyError`` from the in-lock re-check. Both
    map to a typed 200 body instead of a 502.
    """
    from jasper.active_speaker.tune.apply.carrier import CarrierCannotHostEq  # lazy: import cost

    if isinstance(exc, CarrierCannotHostEq):
        return exc
    cause = exc.__cause__
    if isinstance(cause, CarrierCannotHostEq):
        return cause
    return None


def _failure_words(exc: BaseException) -> str:
    """What a page says for a sound change that failed."""
    if isinstance(exc, DspWriterLockTimeout):
        return SOUND_BUSY
    if isinstance(exc, camilla_client.CamillaUnavailable) and not isinstance(exc, camilla_client.CamillaConfigRejected):
        return SOUND_NO_ANSWER
    return str(exc)


async def _apply_settings(
    changes: Mapping[str, Any] | SoundSettings,
    *,
    profile_path: str | Path,
    library_path: str | Path | None = None,
    config_dir: str | Path,
    camilla_factory: Callable[[], Any] = _camilla,
) -> dict[str, Any]:
    """Merge global sound settings, then make the merged state live.

    EQ and Setup share the one ``SoundSettings`` file and each page posts only the
    fields it owns, so this merges the recognized fields into a fresh read under the
    lock. A failed live re-apply returns the saved state with a ``warning`` rather
    than reverting a setting already kept. The floor never reaches the graph
    (``output_trim_db`` ignores it), so a save of it alone re-emits nothing and needs
    no DSP writer lock, and only a changed floor reconciles the fader (ADR-0368).
    """
    raw_changes = changes.to_dict() if isinstance(changes, SoundSettings) else changes
    recognized = {
        key: raw_changes[key]
        for key in _SOUND_SETTINGS_FIELDS
        if key in raw_changes
    }
    with _sound_state_write_lock:
        previous = load_sound_settings()
        merged_raw = previous.to_dict()
        merged_raw.update(recognized)
        settings = SoundSettings.from_mapping(merged_raw)
        save_sound_settings(settings)
        log_event(
            logger,
            "sound.settings",
            headroom_trim=f"{settings.headroom_trim_db:.1f}",
            match_loudness=str(settings.match_loudness),
            volume_floor_db=f"{settings.volume_floor_db:.1f}",
        )
        profile = load_profile(profile_path)
        warning: str | None = None
        blocked: dict[str, str] | None = None
        volume_warning: str | None = None
        apply_result: tuple[Any, Path, SoundProfile] | None = None
        reconciled = True
        try:
            if recognized.keys() != {"volume_floor_db"}:
                apply_result = await _load_profile_config(
                    profile,
                    profile_path=profile_path,
                    config_dir=config_dir,
                    camilla_factory=camilla_factory,
                    source="sound_settings",
                    persist_profile=False,
                    output_trim_db=_output_trim(profile, settings),
                )
        except (camilla_client.CamillaUnavailable, OSError, RuntimeError, ValueError, TypeError) as e:
            refusal = _carrier_refusal(e)
            if refusal is None:
                logger.exception("sound settings re-apply failed")
                warning = f"Saved, but the speaker does not use it yet. {_failure_words(e)}"
            else:
                # The typed body /apply and /live-draft return too.
                log_event(
                    logger,
                    "sound.eq_blocked",
                    path="/settings",
                    reason=refusal.reason_code,
                )
                blocked = refusal.to_payload()

        try:
            if settings.volume_floor_db != previous.volume_floor_db:
                reconciled = await _reconcile_volume_curve_after_settings(
                    camilla_factory=camilla_factory,
                )
        except (AttributeError, camilla_client.CamillaUnavailable, OSError, RuntimeError) as e:
            reconciled = False
            logger.warning("volume floor saved but volume reconcile failed: %s", e)
            volume_warning = "Saved. The new floor starts with the next volume change."

        # Read after every side effect, still under the lock.
        if apply_result is not None:
            apply_state, out_path, _ = apply_result
            last_dsp_apply_snapshot = apply_state.to_dict()
        else:
            last_dsp_apply_snapshot = last_dsp_apply_state()

    payload = _state_payload(
        profile,
        library_path=library_path,
        include_library=library_path is not None,
        settings_snapshot=settings,
        last_dsp_apply_snapshot=last_dsp_apply_snapshot,
    )
    if warning is not None:
        payload["warning"] = warning
    if blocked is not None:
        payload.update(blocked)
    if volume_warning is not None:
        payload["volume_warning"] = volume_warning
    if apply_result is not None:
        payload["active_config_path"] = str(out_path)
        payload["preserved_room_peqs"] = apply_state.room_peq_count or 0
        payload["last_dsp_apply"] = apply_state.to_dict()
        payload["dsp_write_epoch"] = apply_state.op_id
    payload["volume_reconciled"] = reconciled
    return payload


async def _reconcile_volume_curve_after_settings(
    *,
    camilla_factory: Callable[[], Any] = _camilla,
) -> bool:
    """Apply the newly saved floor to the current listening level when safe.

    ``maybe_reconcile_camilla`` only writes for camilla-master sources
    (every one but Spotify), so changing the floor cannot unguard a
    Spotify push-mode handoff. ``False`` when it stood down for a
    DSP writer or, before a louder write, a measurement; the floor then lands
    on jasper-mux's next reconcile tick (ADR-0368, ADR-0455).
    """
    from jasper.volume.volume_coordinator import load_one_shot_coordinator  # lazy: import cost

    coord = load_one_shot_coordinator(camilla_factory())
    await coord.maybe_reconcile_camilla()
    return not coord.reconcile_deferred


async def _live_draft_profile(
    profile: SoundProfile,
    *,
    expected_dsp_write_epoch: str,
    config_dir: str | Path,
    profile_path: str | Path | None = None,
    camilla_factory: Callable[[], Any] = _camilla,
) -> dict[str, Any]:
    """Load a bounded preference-EQ draft into the active Camilla config.

    The low-latency editing path: no profile persistence, no config-file pointer
    change, no shared apply-state mutation. `_apply_profile` is the durable one.
    """
    from jasper.active_speaker.tune.apply.carrier import carrier_for_loaded_config  # lazy: import cost

    cam = camilla_factory()
    config_path = Path(config_dir)
    settings = load_sound_settings()
    # The trim is derived from the SAVED profile, never from the draft.
    # Match-loudness makes the trim a function of the profile's own EQ, so a
    # draft-derived trim would be written in place: an instant, un-ducked,
    # full-spectrum level step mid-drag. The durable save realises the change once
    # (ADR-0219); until then match-loudness does not track the draft. The trim is
    # comfort accounting, not a clip guard: `devices.volume_limit` stays the hard
    # ceiling.
    output_trim_db = _output_trim(load_profile(profile_path), settings)
    sound_filter_count = len(build_sound_filters(profile))

    def _live_payload(*, status: str, current_epoch: str) -> dict[str, Any]:
        return {"live_status": status, "dsp_write_epoch": current_epoch}

    if not does_live_edits(cam):
        current_epoch = dsp_write_epoch()
        _log_live_draft_unavailable(
            reason="active_config_raw_unavailable",
            output_trim_db=output_trim_db,
            room_peq_count=0,
            sound_filter_count=sound_filter_count,
            error=None,
        )
        return _live_payload(status="unavailable", current_epoch=current_epoch)

    async with dsp_writer_lock(source="sound_live_draft"):
        current_epoch = dsp_write_epoch()
        if expected_dsp_write_epoch != current_epoch:
            log_event(
                logger,
                "sound.live_draft",
                result="stale",
                expected_epoch=str(expected_dsp_write_epoch),
                current_epoch=str(current_epoch),
            )
            return _live_payload(status="stale", current_epoch=current_epoch)

        current_path = await cam.get_config_file_path(best_effort=False)
        if not current_path:
            raise RuntimeError(SOUND_NO_ANSWER)

        carrier = carrier_for_loaded_config(current_path, config_dir=config_path)
        result = carrier.reemit(
            profile,
            profile_id=f"live-{time.time_ns()}",
            output_trim_db=output_trim_db,
            fanin_coupling_capture_kwargs=capture_kwargs_for_coupling(),
        )
        yaml = result.yaml
        plan = await plan_live_edit_for(cam, yaml)
        method = plan.method

        try:
            # Duck-or-not is decided in jasper.active_speaker.tune.apply.live_edit.
            if method != "unchanged":
                await cam.set_active_config_raw(
                    yaml, best_effort=False, duck=plan.duck,
                )
        except Exception as e:  # noqa: BLE001
            _log_live_draft_unavailable(
                reason=f"{method}_failed",
                output_trim_db=output_trim_db,
                room_peq_count=result.room_peq_count,
                sound_filter_count=sound_filter_count,
                error=e,
            )
            return _live_payload(status="unavailable", current_epoch=current_epoch)

        log_event(
            logger,
            "sound.live_draft",
            result="live",
            method=method,
            # Empty unless the edit fell back to a ducked pipeline replace; then it
            # names the section that moved, which explains an audible fade.
            swap_reason=plan.reason,
            output_trim=f"{output_trim_db:.1f}",
            room_peqs=result.room_peq_count,
            sound_filters=sound_filter_count,
            active_anchor=str(current_path),
            epoch=str(current_epoch),
        )
        return _live_payload(status="live", current_epoch=current_epoch)


async def _load_profile_config(
    profile: SoundProfile,
    *,
    profile_path: str | Path,
    config_dir: str | Path,
    camilla_factory: Callable[[], Any],
    source: str,
    persist_profile: bool,
    output_trim_db: float = 0.0,
) -> tuple[Any, Path, SoundProfile]:
    from jasper.active_speaker.tune.apply.preference_eq import load_profile_config  # lazy: import cost

    return await load_profile_config(
        profile,
        profile_path=profile_path,
        config_dir=config_dir,
        camilla_factory=camilla_factory,
        source=source,
        persist_profile=persist_profile,
        output_trim_db=output_trim_db,
    )
