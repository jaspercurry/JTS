# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ordered convergence of the fan-in to CamillaDSP ring coupling across the
three audio daemons.

One transport, no fallback (ADR-0100): a failed step reports ``ok=False`` and
the box parks visibly. A pass that finds the env and ring geometry coherent
re-confirms CamillaDSP and bounces nothing; a real convergence restarts the
shared fan-in daemon (a brief glitch on every source), so it is change-gated.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
import os
from dataclasses import dataclass
from pathlib import Path

from jasper.platform import restart_broker
from jasper.platform.atomic_io import flock_held
from jasper.route.coupling_auto import converge_usb_combo
from jasper.platform.log_event import log_event
from jasper.fanin import (coupling as fanin_coupling, )
from jasper.route import (
    ring_assets, )
from jasper.fanin import (ring_conf, )
from jasper.platform import source_intent_units

from jasper.platform.env_load import FANIN_ENV_PATH
from jasper.platform.service_units import (
    AUDIO_HARDWARE_RECONCILE_UNIT,
    FANIN_SERVICE,
    OUTPUTD_SERVICE,
)

logger = logging.getLogger(__name__)

FANIN_UNIT = FANIN_SERVICE
OUTPUTD_UNIT = OUTPUTD_SERVICE

# Not under /run/jasper: that is jasper-voice's RuntimeDirectory, deleted on every voice
# stop, and a second holder would lock a new inode.
ENTRY_LOCK_PATH = "/run/jasper-fanin-coupling.lock"
ENTRY_LOCK_TIMEOUT_SECONDS = 10.0

# Returns (ok, detail).
DaemonOp = Callable[[], tuple[bool, str]]


@dataclass(frozen=True)
class CouplingResult:
    """``changed``: a stale ring file was deleted. Nothing is rolled back, so ``ok=False``
    means a box that does not play."""

    ok: bool
    changed: bool
    restarted_fanin: bool = False
    restarted_outputd: bool = False
    reconciled_camilla: bool = False
    detail: str = ""


# A deliberate restart must not spend a daemon's crash budget (ADR-0103): systemd counts
# it in the same StartLimitBurst window, and an exhausted window reboots the box.
_START_BUDGET_VERBS = frozenset({"start", "restart", "try-restart"})
_CRASH_BUDGET_UNITS = frozenset({FANIN_UNIT, OUTPUTD_UNIT})


def _restart_unit(
    unit: str, *, verb: str = "restart", reason: str, timeout: float,
    no_block: bool = False,
) -> tuple[bool, str]:
    """Returns after systemd reports the change complete; for jasper-fanin that is
    ``READY=1``, with its ring writer attached."""
    drive = (
        restart_broker.reset_then_manage
        if verb in _START_BUDGET_VERBS and unit in _CRASH_BUDGET_UNITS
        else restart_broker.manage_units
    )
    resp = drive(
        unit,
        verb=verb,
        reason=reason,
        no_block=no_block,
        timeout=timeout,
    )
    if not resp.get("ok"):
        return False, str(resp.get("error") or f"rc={resp.get('rc')}")
    return True, ""


def _restart_fanin(reason: str) -> tuple[bool, str]:
    # systemd allows 90 s of start and 5 s of stop, so 8 s calls a slow restart a
    # failure. Measured restarts take 0.4 to 1.0 s.
    return _restart_unit(FANIN_UNIT, reason=reason, timeout=8.0)


def _restart_outputd(reason: str) -> tuple[bool, str]:
    return _restart_unit(OUTPUTD_UNIT, reason=reason, timeout=8.0)


def start_audio_hardware_reconcile(reason: str) -> tuple[bool, str]:
    return _restart_unit(
        AUDIO_HARDWARE_RECONCILE_UNIT, verb="start", reason=reason,
        timeout=source_intent_units._HARDWARE_RECONCILE_TIMEOUT_SEC,
    )


def _reconcile_camilla(
    *,
    reason: str,
    force: bool = True,
) -> tuple[bool, str]:
    """Write the CamillaDSP ring config again and load it.

    ``force=False`` skips the load when the running config is equal. A failure leaves
    the loaded config running: ``camilladsp --check`` comes first.

    ``skipped`` is a success only on a parked box whose statefile also names the
    parked graph. An answer over the statefile is never one: CamillaDSP is down.
    """
    from jasper.active_speaker.tune.apply import preference_eq as sound_runtime  # lazy: import cost, the doctor imports this module for two cheap reads (ADR-0226)

    try:
        from jasper.active_speaker.graph.proof.loaded_graph import (  # lazy: import cost, as sound_runtime above
            active_graph_is_parked,
            read_camilla_statefile_config_path,
        )

        payload = asyncio.run(sound_runtime.reconcile_current_dsp(force=force))
    except Exception as e:  # noqa: BLE001 - report, never raise out of the reconcile
        return False, f"camilla reconcile raised: {e}"
    status = payload.get("status")
    if payload.get("transport") == "statefile":
        return False, f"camilla down: reconcile converged over the statefile ({status})"
    if status in ("reconciled", "unchanged"):
        return True, str(status)
    refusal = str(payload.get("reason") or "")
    if status == "skipped" and refusal == SPEAKER_PARKED_REFUSAL:
        # A layout that was saved but did not load leaves the parked graph in the daemon
        # and another graph in the statefile. That box is stuck silent.
        intended = read_camilla_statefile_config_path()
        parked = active_graph_is_parked(intended)
        log_event(
            logger,
            "fanin.coupling_reconcile",
            result="camilla_parked" if parked else "camilla_parked_not_intended",
            reason=reason,
            current=payload.get("current_config_path"),
            intended=intended,
            level=logging.INFO if parked else logging.WARNING,
        )
        if parked:
            return True, CAMILLA_PARKED_DETAIL
        return False, f"{refusal}: the statefile names {intended or '(nothing)'}, not the parked graph"
    return False, str(payload.get("reason") or status or "unknown")


def reconcile_coupling(
    *,
    reason: str,
    restart_fanin: "DaemonOp | None" = None,
    restart_outputd: "DaemonOp | None" = None,
    reconcile_camilla: "DaemonOp | None" = None,
) -> CouplingResult:
    """Delete ring files with a stale geometry and bring the daemons back in order.

    CamillaDSP comes last because it attaches to the rings of both daemons. Without a
    stale file only CamillaDSP is confirmed. A failure rolls nothing back (ADR-0100).
    """
    do_restart = restart_fanin or (lambda: _restart_fanin(reason=reason))
    do_restart_outputd = restart_outputd or (lambda: _restart_outputd(reason=reason))

    def do_reconcile(*, force: bool) -> tuple[bool, str]:
        if reconcile_camilla is not None:
            return reconcile_camilla()
        return _reconcile_camilla(reason=reason, force=force)

    changed = _delete_stale_ring_files(reason)

    if not changed:
        ok, detail = do_reconcile(force=False)
        log_event(
            logger,
            "fanin.coupling_reconcile",
            result="confirmed" if ok else "confirm_failed",
            reason=reason,
            detail=detail or None,
            level=logging.INFO if ok else logging.ERROR,
        )
        return CouplingResult(
            ok=ok,
            changed=False,
            reconciled_camilla=ok,
            detail=_operator_detail(ok, detail),
        )

    out_ok, out_detail = do_restart_outputd()
    fan_ok, fan_detail = (
        do_restart() if out_ok else (False, "skipped: outputd did not come up")
    )
    cam_ok, cam_detail = (
        do_reconcile(force=True)
        if fan_ok
        else (False, "skipped: fan-in did not come up")
    )
    ok = out_ok and fan_ok and cam_ok
    detail = "; ".join(
        d
        for d in (
            "" if out_ok else f"outputd restart failed ({out_detail})",
            "" if fan_ok else f"fan-in restart failed ({fan_detail})",
            "" if cam_ok else f"camilla reconcile failed ({cam_detail})",
        )
        if d
    )
    log_event(
        logger,
        "fanin.coupling_reconcile",
        result="ring_converged" if ok else "ring_converge_failed",
        reason=reason,
        detail=(detail or cam_detail) or None,
        level=logging.INFO if ok else logging.ERROR,
    )
    return CouplingResult(
        ok=ok,
        changed=changed,
        restarted_fanin=fan_ok,
        restarted_outputd=out_ok,
        reconciled_camilla=cam_ok,
        detail=detail or _operator_detail(cam_ok, cam_detail),
    )


def _operator_detail(ok: bool, camilla_detail: str) -> str:
    if not ok or camilla_detail == CAMILLA_PARKED_DETAIL:
        return camilla_detail
    return ""


@dataclass(frozen=True)
class AutoResult:
    ok: bool
    gadget_present: bool
    usb_combo_changed: bool
    reason: str
    combo_armed: bool = False
    usb_intent_enabled: bool = False
    usb_latency_mode: str = "low"
    coupling_result: "CouplingResult | None" = None
    restarted_fanin_for_combo: bool = False
    detail: str = ""


def reconcile_auto(
    *,
    reason: str = "auto",
    env_path: str | Path = FANIN_ENV_PATH,
    gadget_present: bool | None = None,
    usb_intent_enabled: bool | None = None,
    restart_fanin: "DaemonOp | None" = None,
    restart_outputd: "DaemonOp | None" = None,
    reconcile_camilla: "DaemonOp | None" = None,
) -> AutoResult:
    """The unattended pass: the USB keys in fanin.env, then the ring.

    A saved USB choice that cannot be read turns USB capture off, and the pass answers
    ``ok=False``.
    """
    usb = converge_usb_combo(
        reason=reason,
        logger=logger,
        env_path=env_path,
        gadget_present=gadget_present,
        usb_intent_enabled=usb_intent_enabled,
    )
    gadget = usb.gadget_present
    usb_intent = usb.usb_intent_enabled
    combo_armed = usb.combo_armed
    latency_mode = usb.usb_latency_mode
    combo_changed = usb.changed
    usb_intent_failure = usb.intent_failure
    usb_latency_failure = usb.latency_failure
    if usb.write_error is not None:
        return AutoResult(
            ok=False,
            gadget_present=gadget,
            usb_intent_enabled=usb_intent,
            combo_armed=combo_armed,
            usb_latency_mode=latency_mode,
            usb_combo_changed=False,
            reason="USB combo write failed",
            detail="; ".join(part for part in (usb_intent_failure, usb.write_error) if part),
        )

    coupling_result = reconcile_coupling(
        reason=reason,
        restart_fanin=restart_fanin,
        restart_outputd=restart_outputd,
        reconcile_camilla=reconcile_camilla,
    )

    # CamillaDSP stays up: its ring reader paces a missing writer (c/jts-ring-ioplug).
    restarted_for_combo = False
    if combo_changed and not coupling_result.restarted_fanin:
        do_restart = restart_fanin or (lambda: _restart_fanin(reason=reason))
        restarted_for_combo, restart_detail = do_restart()
        log_event(
            logger,
            "fanin.coupling_reconcile",
            result="auto_usb_combo_fanin_restarted"
            if restarted_for_combo
            else "auto_usb_combo_fanin_restart_failed",
            reason=reason,
            detail=restart_detail or None,
            level=logging.INFO if restarted_for_combo else logging.WARNING,
        )
        if not restarted_for_combo:
            return AutoResult(
                ok=False,
                gadget_present=gadget,
                usb_intent_enabled=usb_intent,
                combo_armed=combo_armed,
                usb_latency_mode=latency_mode,
                usb_combo_changed=combo_changed,
                reason="USB combo fan-in restart failed",
                coupling_result=coupling_result,
                detail="; ".join(
                    part
                    for part in (
                        usb_intent_failure,
                        usb_latency_failure,
                        f"fan-in restart failed ({restart_detail})",
                    )
                    if part
                ),
            )

    ok = coupling_result.ok and not usb_intent_failure and not usb_latency_failure
    detail = "; ".join(
        part
        for part in (
            usb_intent_failure,
            usb_latency_failure,
            coupling_result.detail,
        )
        if part
    )
    if usb_intent_failure:
        log_event(
            logger,
            "fanin.coupling_reconcile",
            result="auto_usb_intent_fail_closed",
            reason=reason,
            usb_intent_enabled=False,
            combo_armed=combo_armed,
            usb_combo_changed=combo_changed,
            restarted_fanin=(coupling_result.restarted_fanin or restarted_for_combo),
            detail=detail,
            level=logging.ERROR,
        )
    return AutoResult(
        ok=ok,
        gadget_present=gadget,
        usb_intent_enabled=usb_intent,
        combo_armed=combo_armed,
        usb_latency_mode=latency_mode,
        usb_combo_changed=combo_changed,
        reason=(
            "USB source intent invalid — combo failed closed"
            if usb_intent_failure
            else "USB combo resolved from canonical source intent"
        ),
        coupling_result=coupling_result,
        restarted_fanin_for_combo=restarted_for_combo,
        detail=detail,
    )


# ``jasper.active_speaker.tune.apply.carrier`` raises it for the parked graph.
SPEAKER_PARKED_REFUSAL = "speaker_parked"

CAMILLA_PARKED_DETAIL = "parked"


def _delete_stale_ring_files(reason: str) -> bool:
    """Delete ring files whose valid header has another geometry. Did any go?

    A writer cannot attach to such a file, and only a writer that starts makes a new
    one. A file without a valid header is not touched: the writer reclaims it.
    """
    expected_a = ring_conf.ring_conf_n_slots(ring_conf.RING_A_CONF_PCM, ring_assets.RING_CONF_D)
    if expected_a is None:
        expected_a = fanin_coupling.DEFAULT_FANIN_RING_SLOTS

    deleted = False
    for path, pcm_name, expected_slots in (
        (ring_assets.RING_A_PROGRAM_FILE, ring_conf.RING_A_CONF_PCM, expected_a),
        (ring_assets.RING_B_CONTENT_FILE, ring_conf.RING_B_CONF_PCM, None),
        (ring_assets.RING_ACTIVE_CONTENT_FILE, ring_conf.RING_ACTIVE_CONF_PCM, None),
    ):
        verdict = ring_assets.ring_header_matches_conf(
            path, pcm_name, expected_n_slots=expected_slots
        )
        if not verdict.present or verdict.ok:
            continue
        try:
            os.unlink(path)
        except OSError as e:
            log_event(
                logger,
                "fanin.coupling_reconcile",
                result="stale_ring_unlink_failed",
                reason=reason,
                path=path,
                axis=verdict.axis,
                detail=verdict.detail,
                error=e,
                level=logging.WARNING,
            )
            continue
        deleted = True
        log_event(
            logger,
            "fanin.coupling_reconcile",
            result="stale_ring_deleted",
            reason=reason,
            path=path,
            axis=verdict.axis,
            detail=verdict.detail,
        )
    return deleted


def reconcile_in_progress() -> bool | None:
    """None: cannot say, also when no lock file exists. The console script holds the lock
    for the whole pass."""
    return flock_held(ENTRY_LOCK_PATH, missing=None, nofollow=True)
