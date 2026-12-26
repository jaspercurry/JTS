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
from jasper.platform.env_file import read_value
from jasper.route.coupling_auto import converge_usb_combo
from jasper.fanin.coupling import RING_SLOTS_ENV_VAR
from jasper.platform.log_event import log_event
from jasper.fanin import (coupling as fanin_coupling, )
from jasper.route import (
    ring_assets, )
from jasper.fanin import (ring_conf, )
from jasper.platform import source_intent_units

from jasper.platform.env_load import FANIN_ENV_PATH
from jasper.route.ring_readiness import read_snapshot
from jasper.platform.service_units import (
    AUDIO_HARDWARE_RECONCILE_UNIT,
    FANIN_SERVICE,
    OUTPUTD_SERVICE,
)

logger = logging.getLogger(__name__)

FANIN_UNIT = FANIN_SERVICE
OUTPUTD_UNIT = OUTPUTD_SERVICE

# Cross-invocation serialization of the reconcile ENTRY verbs.
# NOT under /run/jasper — that is jasper-voice's RuntimeDirectory, reaped on
# every voice stop; a reaped+recreated lock file would hand a second holder a
# fresh inode and defeat the exclusion exactly during deploys. Top-level /run is
# writable only by root, and every entry path runs as root.
ENTRY_LOCK_PATH = "/run/jasper-fanin-coupling.lock"
ENTRY_LOCK_TIMEOUT_SECONDS = 10.0

# A daemon op (fan-in restart or camilla reconcile) returns (ok, detail).
DaemonOp = Callable[[], tuple[bool, str]]


@dataclass(frozen=True)
class CouplingResult:
    """Outcome of one ring-coupling convergence pass.

    ``changed`` is True when a stale ring file was deleted. ``detail`` carries the
    failure's reason: nothing is rolled back, so ``ok=False`` means a box that is
    not playing.
    """

    ok: bool
    changed: bool
    restarted_fanin: bool = False
    restarted_outputd: bool = False
    reconciled_camilla: bool = False
    detail: str = ""


# A DELIBERATE restart must not spend a daemon's CRASH-recovery start budget
# (ADR-0103): systemd counts a config-apply restart in the same StartLimitBurst
# window, and jasper-fanin / jasper-outputd escalate an exhausted window straight
# to StartLimitAction=reboot. ``systemctl reset-failed`` clears the failed latch
# AND the start rate counter. Genuine crash loops still escalate: a daemon's own
# Restart= path never reaches this code. The oneshots this module starts have no
# crash budget to protect.
_START_BUDGET_VERBS = frozenset({"start", "restart", "try-restart"})
_CRASH_BUDGET_UNITS = frozenset({FANIN_UNIT, OUTPUTD_UNIT})


def _restart_unit(
    unit: str, *, verb: str = "restart", reason: str, timeout: float,
    no_block: bool = False,
) -> tuple[bool, str]:
    """Drive a systemd unit through the broker with a closed verb. (ok, detail).

    ``no_block`` defaults False so the call returns only after systemd reports the
    transition complete — for a ``Type=notify`` unit like jasper-fanin that means
    ``READY=1``, its ring writer re-attached.
    """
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
    """Restart jasper-fanin through the broker. (ok, detail).

    fan-in's legal restart is its manager-default 90 s start plus a 5 s stop, so
    this 8 s bound misreports a genuinely slow restart. Measured restarts are
    0.4-1.0 s.
    """
    return _restart_unit(FANIN_UNIT, reason=reason, timeout=8.0)


def _restart_outputd(reason: str) -> tuple[bool, str]:
    """Restart jasper-outputd through the broker, on the bound
    :func:`_restart_fanin` explains. (ok, detail)."""
    return _restart_unit(OUTPUTD_UNIT, reason=reason, timeout=8.0)


def start_audio_hardware_reconcile(reason: str) -> tuple[bool, str]:
    """Start the audio-hardware reconciler oneshot through the broker. (ok, detail).

    Blocking, so the caller returns with the env actions actually re-emitted, not
    just requested.
    """
    return _restart_unit(
        AUDIO_HARDWARE_RECONCILE_UNIT, verb="start", reason=reason,
        timeout=source_intent_units._HARDWARE_RECONCILE_TIMEOUT_SEC,
    )


def _reconcile_camilla(
    *,
    reason: str,
    force: bool = True,
) -> tuple[bool, str]:
    """Re-emit + load the CamillaDSP ring config. (ok, detail).

    ``force=False`` takes the runtime's YAML-equality fast path while still
    repairing a genuinely drifted loaded config. reconcile_current_dsp validates
    with ``camilladsp --check`` before loading, so a failure here leaves the
    previously-loaded config running.

    ONE ``skipped`` ANSWER IS ACCEPTED: a parked box holds the parked graph
    (:data:`SPEAKER_PARKED_REFUSAL`), and its statefile shows that graph is the
    runtime contract's own pick, not a stale leftover. Every other ``skipped``
    fails: the ring config was NOT loaded.

    NO acceptance survives a payload that came over the STATEFILE
    (``transport=statefile``): this rung's contract is "re-emit AND LOAD", and
    with CamillaDSP down nothing was loaded.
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
    # Ahead of every acceptance: a commissioned box and a flat box both answer
    # ``reconciled``, so guarding only the parked branch would let those two
    # report success about a dead daemon.
    if payload.get("transport") == "statefile":
        return False, f"camilla down: reconcile converged over the statefile ({status})"
    if status in ("reconciled", "unchanged"):
        return True, str(status)
    refusal = str(payload.get("reason") or "")
    if status == "skipped" and refusal == SPEAKER_PARKED_REFUSAL:
        # The statefile is the runtime contract's pick (the audio-hardware
        # reconciler writes it). A box whose pick moved on while the daemon
        # still holds the parked graph (a layout saved, its load failed) is
        # stuck silent, and must keep failing.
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
    env_path: str | Path = FANIN_ENV_PATH,
    restart_fanin: "DaemonOp | None" = None,
    restart_outputd: "DaemonOp | None" = None,
    reconcile_camilla: "DaemonOp | None" = None,
) -> CouplingResult:
    """Heal the ring's on-disk geometry and converge the daemons in order.

    This pass writes no outputd.env: ``jasper-audio-hardware-reconcile`` owns it.
    Only when a stale ring file was deleted does the ordered spine run:

    1. jasper-outputd — the post-DSP ring's READER — first,
    2. jasper-fanin — the Ring A WRITER — second,
    3. CamillaDSP last, because it attaches to both.

    A pass whose geometry is already coherent re-confirms CamillaDSP only, so a
    ``/sources/`` toggle does not bounce the shared fan-in daemon.

    Applied changes remain on failure (ADR-0100); the result reports the reason.
    """
    do_restart = restart_fanin or (lambda: _restart_fanin(reason=reason))
    do_restart_outputd = restart_outputd or (lambda: _restart_outputd(reason=reason))

    def do_reconcile(*, force: bool) -> tuple[bool, str]:
        if reconcile_camilla is not None:
            return reconcile_camilla()
        return _reconcile_camilla(reason=reason, force=force)

    fanin_snapshot = read_snapshot(env_path)
    changed = _delete_stale_ring_files(reason, fanin_snapshot.text)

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

    # THE ORDERED SPINE. A failure short-circuits rather than bouncing the rest of
    # the graph into a half-converged one.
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
    """The camilla step has two success shapes and the operator's stdout line
    prints ``detail`` only when non-empty: an ORDINARY re-emit stays silent
    there, the parked acceptance says so."""
    if not ok or camilla_detail == CAMILLA_PARKED_DETAIL:
        return camilla_detail
    return ""


@dataclass(frozen=True)
class AutoResult:
    """Outcome of one unattended (``--auto``) pass.

    ``usb_combo_changed`` is whether the fan-in combo keys moved. ``ok`` reflects
    the delegated convergence plus the extra fan-in restart a combo-only change
    needs.
    """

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
    """The unattended pass: USB combo from household intent, then the ring.

    Resolves the USB combo and writes its fan-in keys into fanin.env, then
    delegates to :func:`reconcile_coupling`. A combo-only change that took the
    no-bounce path issues one extra fan-in restart; CamillaDSP stays up, because
    its ring reader paces a missing writer itself (``c/jts-ring-ioplug/``).

    If canonical USB intent is malformed or unreadable, the pass narrows itself
    to the safety action: resolve effective USB intent False, run the same
    explicit-off combo write + ordered fan-in restart, and return ``ok=False``.
    Derived or unit state must never authorize capture when canonical intent
    cannot be proved valid.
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

    # The reconciler re-reads fanin.env fresh, so the combo keys just written
    # persist untouched.
    coupling_result = reconcile_coupling(
        reason=reason,
        env_path=env_path,
        restart_fanin=restart_fanin,
        restart_outputd=restart_outputd,
        reconcile_camilla=reconcile_camilla,
    )

    # A combo-only change on an already-coherent box takes the no-bounce path, and
    # the new combo is not live until fan-in restarts.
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


# The carrier's refusal reason for the all-muted PARKED graph.
# ``jasper.active_speaker.tune.apply.carrier`` raises it as a bare literal, and
# ``tests/test_sound_graph_carrier.py`` pins the two spellings.
SPEAKER_PARKED_REFUSAL = "speaker_parked"

# The camilla step's detail on a parked box: there was nothing to load. Distinct
# from "reconciled"/"unchanged" and from the refusal reason, so the journal AND
# the operator's stdout line say which one happened.
CAMILLA_PARKED_DETAIL = "parked"


def _delete_stale_ring_files(reason: str, fanin_text: str = "") -> bool:
    """Delete on-disk ring files whose geometry != the expected one. Did any go?

    A file left over from a PRIOR geometry fails the writer's
    ``RingWriter::create_or_attach``. The files live on tmpfs (``/dev/shm``) —
    pure transport state, NOT user data — but only a writer coming back re-creates
    one, so the caller converges the daemons when this returns True.

    Only a file whose header is VALID and whose geometry differs is deleted; the
    writer reclaims a magic-less file itself. Best-effort: a delete failure is
    logged, never raised — the writer's own attach error is the backstop.
    """
    # The conf.d is the attach authority for what the ioplug expects; fan-in's
    # resolved env is only the fallback when it is unreadable.
    try:
        fanin_slots = fanin_coupling.resolve_ring_slots(read_value(fanin_text, RING_SLOTS_ENV_VAR))
    except ValueError:
        fanin_slots = None
    expected_a = ring_conf.ring_conf_n_slots(ring_conf.RING_A_CONF_PCM, ring_assets.RING_CONF_D)
    if expected_a is None:
        expected_a = fanin_slots

    deleted = False
    for path, pcm_name, expected_slots in (
        (ring_assets.RING_A_PROGRAM_FILE, ring_conf.RING_A_CONF_PCM, expected_a),
        (ring_assets.RING_B_CONTENT_FILE, ring_conf.RING_B_CONF_PCM, None),
        # Judged against ITS OWN conf.d block, whose CHANNELS legitimately differ
        # per box: a re-commission from a 2-way to a 3-way moves only this file's
        # width.
        (ring_assets.RING_ACTIVE_CONTENT_FILE, ring_conf.RING_ACTIVE_CONF_PCM, None),
    ):
        verdict = ring_assets.ring_header_matches_conf(
            path, pcm_name, expected_n_slots=expected_slots
        )
        if not verdict.present or verdict.ok:
            continue  # nothing to judge, or coherent on every axis.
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
    """Is a reconcile pass holding the entry lock right now? ``None`` = cannot say.

    The console script holds this flock for the WHOLE pass, so a reader that
    cannot take it shared knows a pass is between rungs. An absent lock file
    answers ``None`` too: /run is tmpfs.
    """
    return flock_held(ENTRY_LOCK_PATH, missing=None, nofollow=True)
