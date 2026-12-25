# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Compare the applied speaker with its rear output muted, and always get it back (ADR-0193, ADR-0329). The swap is
``set_active_config_raw``, which leaves CamillaDSP's persisted ``config_file_path`` alone, so a restart, a reboot
or a ``kill -9`` of the owner puts the applied graph back by doing nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from jasper.active_speaker.restore_wait import attempt_graph_restore, resilient_restore
from jasper.platform.atomic_io import atomic_write_json
from jasper.camilla.client import CamillaUnavailable
from jasper.camilla.graph_yaml import dump_graph_yaml, load_graph_yaml
from jasper.platform.log_event import log_event
from jasper.sound.live_edit import plan_live_edit_for
from jasper.active_speaker.rear_calibration import rear_output_gains
from jasper.active_speaker.audition_claim import AUDITION_WRITE, clear_audition_state
from jasper.active_speaker.state_paths import audition_state_path, baseline_config_path

logger = logging.getLogger(__name__)

AUDITION_LAYER_FULL = "full"
AUDITION_LAYER_REAR_COMPARE = "rear_compare"
# Bound the runtime-only loudness-match attenuation; see ADR-0329.
MAX_COMPARE_TRIM_DB = 6.0

# The walked-away bound, for foreground and web owners (ADR-0329).
AUDITION_DEADLINE_S = 1800.0
# How often the owner re-reads the state file to notice a stop or a takeover.
AUDITION_TICK_S = 5.0

AUDITION_STATE_KIND = "jts_active_speaker_audition"
AUDITION_SCHEMA_VERSION = 1

REFUSE_NO_APPLIED_PROFILE = "audition_no_applied_profile"
REFUSE_PROFILE_DISPLACED = "audition_applied_profile_displaced"
REFUSE_MEASUREMENT_ACTIVE = "audition_measurement_session_active"
REFUSE_NO_DURABLE_ANCHOR = "audition_no_durable_anchor"
REFUSE_LOAD = "audition_load_refused"
REFUSE_RESTORE = "audition_restore_failed"
REFUSE_NO_REAR_STAGE = "audition_no_rear_stage"
REFUSE_REAR_MUTED = "audition_rear_muted_in_tune"
REFUSE_MALFORMED_GRAPH = "audition_malformed_graph"
REFUSE_RUNNING_GRAPH_DIFFERS = "audition_running_graph_differs"

END_DEADLINE = "deadline"
END_SUPERSEDED = "superseded"
END_INTERRUPTED = "interrupted"

__all__ = [
    "AUDITION_DEADLINE_S",
    "AUDITION_LAYER_FULL",
    "AuditionRefused",
    "hold_audition",
    "read_audition_state",
    "start_audition",
    "stop_audition",
    "rear_compare_yaml",
    "set_compare_state",
]


class AuditionRefused(RuntimeError):
    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


def read_audition_state(path: str | Path | None = None) -> dict[str, Any] | None:
    """The live audition. An unreadable or malformed record answers ``None``, which sends a reader to ``stop`` rather
    than to a parser.
    """

    try:
        payload = json.loads(audition_state_path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("kind") != AUDITION_STATE_KIND
        or payload.get("schema_version") != AUDITION_SCHEMA_VERSION
        or payload.get("layer") != AUDITION_LAYER_REAR_COMPARE
        or not isinstance(payload.get("token"), str)
        or type(payload.get("owner_pid")) is not int
        or payload.get("state") not in ("on", "off")
        or type(payload.get("deadline_at")) not in (int, float)
        or not math.isfinite(payload["deadline_at"])
    ):
        return None
    return payload


def audition_summary() -> dict[str, Any] | None:
    state = read_audition_state()
    if state is None:
        return None
    return {"layer": state["layer"], "state": state.get("state"),
            "expires_in_s": max(0, int(state["deadline_at"] - time.time()))}


def rear_compare_yaml(applied_yaml: str, *, rear_muted: bool, trim_db: float) -> str:
    """The applied graph with every rear output muted, edited in the durable graph's own bytes: On is exactly what is
    applied and the front drivers do not move.
    """
    # float(), because a numpy scalar passes every comparison and then the YAML dumper cannot represent it.
    trim_db = float(trim_db)
    if not 0.0 <= trim_db <= MAX_COMPARE_TRIM_DB:
        raise ValueError("compare trim is outside its attenuation range")
    graph = load_graph_yaml(applied_yaml)
    try:
        filters = graph["filters"]
        # One stage per side, all from one document (ADR-0481): Off mutes every side.
        rears = list(rear_output_gains(filters, graph["devices"]["playback"]["channels"]).values())
        if not rears or any(rear["type"] != "Gain" for rear in rears):
            raise AuditionRefused(REFUSE_NO_REAR_STAGE, "The applied graph needs a fitted rear stage.")
        if any(rear["parameters"]["mute"] for rear in rears):
            raise AuditionRefused(REFUSE_REAR_MUTED, "The applied tune already mutes the rear output.")
        for rear in rears:
            rear["parameters"]["mute"] = rear_muted
        filters["active_baseline_headroom"]["parameters"]["gain"] -= trim_db
    except (KeyError, TypeError) as exc:
        raise AuditionRefused(REFUSE_MALFORMED_GRAPH, "The applied graph is malformed.") from exc
    return dump_graph_yaml(graph)


def _refuse_if_graph_is_claimed() -> None:
    """Refuse while somebody else owns the running graph. Never the volume statefile alone: a room sweep takes
    jasper-control's measurement hold and writes no volume record, so a statefile-only reading would swap the graph
    out from under a running capture.
    """

    from jasper.active_speaker.session_volume_plan import live_measurement_session  # lazy: import cost — jasper-control and jasper-web load this module

    refusal = live_measurement_session(action="auditioning")
    if refusal is not None:
        raise AuditionRefused(REFUSE_MEASUREMENT_ACTIVE, refusal)


async def _swap_running_graph(cam: Any, yaml_text: str, *, refusal: str) -> None:
    """Write through the controller's admission door (ADR-0211)."""
    from jasper.active_speaker.crossover_v2.composition import confirm_graph_is_live  # lazy: keeps NumPy out of jasper-control and jasper-web

    plan = await plan_live_edit_for(cam, yaml_text)
    token = AUDITION_WRITE.set(True)
    try:
        if plan.method != "unchanged" and not await cam.set_active_config_raw(
            yaml_text, best_effort=False, duck=plan.duck,
        ):
            raise AuditionRefused(REFUSE_LOAD, refusal)
        await confirm_graph_is_live(cam, yaml_text)
    finally:
        AUDITION_WRITE.reset(token)


async def _put_back(cam: Any, anchor: str) -> None:
    await _swap_running_graph(
        cam,
        Path(anchor).read_text(encoding="utf-8"),
        refusal=(
            "the compare graph was played but the applied graph could not be "
            f"reloaded from {anchor}; reapply the speaker profile before "
            "playing audio"
        ),
    )


async def _restore_verdict(cam: Any, anchor: str) -> tuple[bool, str | None]:
    """``(took_effect, message)`` for one put-back, through the repo's one restore verdict, which counts only ``is
    True`` as success; :func:`_put_back` returns ``None`` and raises instead.
    """

    async def _restore() -> bool:
        await _put_back(cam, anchor)
        return True

    return await attempt_graph_restore(_restore)


async def _undo_failed_arm(cam: Any, anchor: str, state_path: str | Path | None = None) -> None:
    """Put the durable graph back after an arm that could not be completed.

    Swallows its own failure so the caller's original exception escapes, but never SILENTLY: a swap that took, was
    never recorded and could not be undone is the one state nothing else repairs, so the CRITICAL line names the
    anchor to reload by hand.
    """

    took_effect, message = await _restore_verdict(cam, anchor)
    if took_effect:
        clear_audition_state(state_path)
    else:
        log_event(
            logger,
            "active_speaker.audition",
            level=logging.CRITICAL,
            action="undo_failed_arm",
            result="failed",
            entry_config_path=anchor,
            error=message or "",
        )


async def _durable_anchor(cam: Any) -> str:
    """The config path CamillaDSP boots from: read, never written."""

    anchor = await cam.get_config_file_path(best_effort=False)
    if not anchor:
        raise AuditionRefused(
            REFUSE_NO_DURABLE_ANCHOR,
            "CamillaDSP reports no persisted config path, so there is no graph "
            "to put back; refusing to swap",
        )
    return str(anchor)


async def start_audition(
    *,
    cam: Any,
    compare_state: str = "on",
    trim_db: float = 0.0,
    state_path: str | Path | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Put the rear compare on the speaker (``off`` mutes the rear) and record who owns the swap."""

    if compare_state not in {"on", "off"}:
        raise ValueError("invalid compare state")

    from jasper.active_speaker.baseline_profile import (  # lazy: import cost — jasper-control and jasper-web load this module
        applied_profile_displacement,
        load_applied_baseline_profile_state,
    )
    from jasper.camilla.apply import dsp_writer_lock  # lazy: test_active_speaker_audition patches dsp_apply.dsp_writer_lock

    _refuse_if_graph_is_claimed()
    applied = load_applied_baseline_profile_state()
    if not applied:
        raise AuditionRefused(
            REFUSE_NO_APPLIED_PROFILE,
            "no applied active-speaker baseline is saved, so there is no live "
            "graph to reduce",
        )
    displaced = applied_profile_displacement(applied)
    if displaced:
        raise AuditionRefused(
            REFUSE_PROFILE_DISPLACED,
            f"the saved applied profile is not what the speaker is playing "
            f"({displaced}); reapply the speaker profile before auditioning",
        )

    # The ordinary apply's own writer boundary, so an audition and a /sound save serialize against each other.
    async with dsp_writer_lock(
        baseline_config_path().parent, source="active_speaker_audition_start"
    ):
        _refuse_if_graph_is_claimed()
        anchor = await _durable_anchor(cam)
        anchor_text = Path(anchor).read_text(encoding="utf-8")
        if read_audition_state(state_path) is None:
            if (await plan_live_edit_for(cam, anchor_text)).method != "unchanged":
                raise AuditionRefused(REFUSE_RUNNING_GRAPH_DIFFERS,
                    "An unsaved EQ draft or another live edit is playing. Save or leave it, then compare.")
        yaml_text = rear_compare_yaml(anchor_text, rear_muted=compare_state == "off", trim_db=trim_db)
        # A swap that TOOK but was never recorded has no owner and no deadline, and `/state` has nothing to disclose.
        # Undoing it costs only a redundant reload where nothing was loaded.
        armed = False
        try:
            await _swap_running_graph(
                cam,
                yaml_text,
                refusal="CamillaDSP rejected the compare graph",
            )
            started_at = float(clock())
            state = {
                "kind": AUDITION_STATE_KIND,
                "schema_version": AUDITION_SCHEMA_VERSION,
                "token": uuid.uuid4().hex,
                "layer": AUDITION_LAYER_REAR_COMPARE,
                "state": compare_state,
                "owner_pid": os.getpid(),
                "expires_at": started_at + AUDITION_DEADLINE_S,
                "started_at": started_at,
                "deadline_at": started_at + AUDITION_DEADLINE_S,
                "entry_config_path": anchor,
            }
            atomic_write_json(audition_state_path(state_path), state)
            armed = True
        finally:
            if not armed:
                await _undo_failed_arm(cam, anchor, state_path)

    log_event(
        logger,
        "active_speaker.audition",
        action="start",
        result="swapped",
        layer=AUDITION_LAYER_REAR_COMPARE,
        deadline_at=f"{state['deadline_at']:.0f}",
        entry_config_path=anchor,
    )
    return {"status": "auditioning", **state}


async def stop_audition(
    *,
    cam: Any,
    state_path: str | Path | None = None,
    expect_token: str | None = None,
) -> dict[str, Any]:
    """Put the durable graph back now. Idempotent.

    The anchor is read again from CamillaDSP, not from the audition record: a ``/sound`` save may have moved the
    durable graph meanwhile, and the owner is owed the CURRENT one.

    ``expect_token`` keeps a departing owner from ending a replacement ``start`` that landed after it verified its
    record. ``None`` stops whatever is running, which is the operator's own ``stop``.

    The FILE's presence decides whether there is anything to stop, not whether it parses: a record this build cannot
    read still means the speaker is not on its applied graph.
    """

    from jasper.camilla.apply import dsp_writer_lock  # lazy: test_active_speaker_audition patches dsp_apply.dsp_writer_lock

    if not audition_state_path(state_path).exists():
        return {"status": "not_auditioning", "layer": AUDITION_LAYER_FULL}
    async with dsp_writer_lock(
        baseline_config_path().parent, source="active_speaker_audition_stop"
    ):
        if expect_token is not None:
            live = read_audition_state(state_path)
            if live is None or live.get("token") != expect_token:
                return {"status": "superseded"}
        anchor = await _durable_anchor(cam)
        took_effect, message = await _restore_verdict(cam, anchor)
        if not took_effect:
            # The record stays on disk on purpose: `/state` keeps disclosing it, and the next `stop` has something to
            # retry against.
            log_event(
                logger,
                "active_speaker.audition",
                level=logging.CRITICAL,
                action="stop",
                result="failed",
                entry_config_path=anchor,
                error=message or "",
            )
            # Both halves: the anchor to reload by hand, and what went wrong.
            detail = (
                "the compare graph is still playing and the applied graph "
                f"could not be reloaded from {anchor}"
            )
            raise AuditionRefused(
                REFUSE_RESTORE, f"{detail} ({message})" if message else detail,
            )
        clear_audition_state(state_path)

    log_event(
        logger,
        "active_speaker.audition",
        action="stop",
        result="restored",
        layer=AUDITION_LAYER_FULL,
        entry_config_path=anchor,
    )
    return {
        "status": "restored",
        "layer": AUDITION_LAYER_FULL,
        "entry_config_path": anchor,
    }


async def hold_audition(
    state: dict[str, Any],
    *,
    cam: Any,
    state_path: str | Path | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> str:
    """Own the swap until the deadline, and restore on every way out but :data:`END_SUPERSEDED`: the state file no
    longer names this owner's token, so a stop already put the graph back or a newer audition owns it.
    """

    token = state.get("token")
    deadline = float(state.get("deadline_at", 0.0))
    # Replaced on every ORDINARY exit, so an interrupt, a cancellation or a raising tick lands on the honest reason.
    reason = END_INTERRUPTED
    try:
        while True:
            live = read_audition_state(state_path)
            if live is None or live.get("token") != token:
                reason = END_SUPERSEDED
                return reason
            if float(clock()) >= deadline:
                reason = END_DEADLINE
                return reason
            await sleep(AUDITION_TICK_S)
    finally:
        live = read_audition_state(state_path)
        if live is not None and live.get("token") == token:
            log_event(
                logger,
                "active_speaker.audition",
                action="hold_ended",
                reason=reason,
                layer=state.get("layer"),
            )
            # Finishes BEFORE a caller's cancellation propagates: a Ctrl-C between the two strands the speaker on a
            # graph nobody chose.
            await resilient_restore(
                stop_audition(
                    cam=cam,
                    state_path=state_path,
                    expect_token=token,
                )
            )


async def set_compare_state(state: str, *, cam: Any, trim_db: float) -> dict[str, Any]:
    if state not in {"on", "off", "normal"}:
        raise ValueError("invalid compare state")
    try:
        if state == "normal":
            return await stop_audition(cam=cam)
        return await start_audition(cam=cam, compare_state=state, trim_db=trim_db)
    except CamillaUnavailable as exc:
        raise AuditionRefused(REFUSE_LOAD, "CamillaDSP could not load the comparison.") from exc


async def recover_web_audition(cam: Any) -> None:
    state = read_audition_state()
    if state and state.get("owner_pid") != os.getpid():
        await stop_audition(cam=cam, expect_token=state["token"])


def start_web_audition_holder(state: dict[str, Any], camilla_factory: Callable[[], Any],
                              idle_hold: Callable[[], Any]) -> threading.Thread:
    entered = False

    async def run() -> None:
        cam = camilla_factory()
        try:
            await hold_audition(state, cam=cam)
        finally:
            await cam.close()

    def worker() -> None:
        try:
            asyncio.run(run())
        except (OSError, RuntimeError, ValueError):
            log_event(logger, "active_speaker.audition", action="web_restore",
                      result="failed", level=logging.ERROR, exc_info=True)
        finally:
            hold.__exit__(None, None, None)

    try:
        hold = idle_hold()
        hold.__enter__()  # Take the idle hold before the request can finish.
        entered = True
        thread = threading.Thread(target=worker, daemon=True, name="speaker-audition")
        thread.start()
    except Exception:  # noqa: BLE001 - restore every holder setup failure (ADR-0329)
        try:
            if entered:
                hold.__exit__(None, None, None)
        finally:
            asyncio.run(stop_audition(cam=camilla_factory(), expect_token=state["token"]))
        raise
    return thread
