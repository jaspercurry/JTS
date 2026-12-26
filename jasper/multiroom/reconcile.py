# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Multiroom grouping reconciler: the root ``Type=oneshot`` behind
``jasper-grouping-reconcile.service``.

Single writer of the snapcast unit state. An enabled but invalid config runs
neither unit, so a broken bond never comes up. Grouping never starts or stops
source resources; it hands the role to the source coordinator.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from jasper.accessories.reconcile import voice_follows_accessory_mic
from jasper.platform import atomic_io
from jasper.platform.env_file import parse_env_mapping, read_env_file_text
from jasper.fanin import tts_routing as _tts_routing
from jasper.camilla.client import CamillaUnavailable
from jasper.platform import restart_broker
from jasper.camilla.apply import DspApplyError
from jasper.platform.env_load import (
    AIRPLAY_BONDED_EXTRA_DELAY_ENV,
    AIRPLAY_GROUPING_ENV_FILE,
    OUTPUTD_GROUPING_ENV_FILE,
    VOICE_GROUPING_ENV_FILE,
)
from jasper.fanin.coupling import DAC_CONTENT_LANE_ENV, RING_ACTIVE_PLAYBACK_DEVICE
from jasper.platform.log_event import log_event
from jasper.route.ring_assets import RING_ACTIVE_CONTENT_FILE, ring_writer_lock_path
from jasper.platform.service_units import (
    AEC_RECONCILE_SERVICE, CAMILLA_SERVICE, JASPER_VOICE_SERVICE, OUTPUTD_SERVICE,
    SHAIRPORT_SYNC_SERVICE, run_systemctl,
)
from jasper.platform.source_intent_units import (
    RECONCILE_SYSTEMD_TIMEOUT_SECONDS as SOURCE_RECONCILE_SYSTEMD_TIMEOUT_SECONDS,
    RECONCILE_UNIT as SOURCE_INTENT_RECONCILE_UNIT,
)
from jasper.platform.boot_id import normalise_boot_id, read_current_boot_id
from jasper.platform.systemd_probe import state_is_live, unit_query, unit_state
from jasper.grouping import config
from jasper.grouping.config import SNAP_STREAM_ID, GroupingConfig
from jasper.route.dac_content_ring import OUTPUTD_DAC_CONTENT_CHANNEL_ENV
from jasper.grouping.effective_role import (
    FOLLOWER_STATUS_FILE,
    grouping_request_fingerprint,
    read_effective_role_status,
)
from .grouping_env import (
    airplay_grouping_env,
    output_topology_state,
    outputd_grouping_env,
    voice_grouping_env,
)
from .reconcile_plan import (
    ARGS_FILE,
    SNAPSERVER_UNIT,
    ReconcilePlan,
    UnitIntent,
    assemble_args,
    plan,
)
from .tts_route import VOICE_PARK_ENV
from jasper.platform.logging_setup import configure_logging

logger = logging.getLogger(__name__)

VOICE_TTS_SOCKET_ENV = _tts_routing.VOICE_TTS_SOCKET_ENV


# A follower parks the AirPlay receiver; a leader keeps it running with its
# backend latency offset re-derived (see airplay_grouping_env).
SHAIRPORT_UNIT = SHAIRPORT_SYNC_SERVICE
# Short manager requests (probes, reset-failed) return promptly. Blocking
# starts/restarts wait for a normal service job but stay finite when this module
# is run directly, outside the grouping oneshot's own systemd timeout.
_SYSTEMCTL_CONTROL_TIMEOUT_SEC = 5.0
_SYSTEMCTL_BLOCKING_TIMEOUT_SEC = 60.0
# A blocking ``systemctl start`` against a running activation only joins it and
# waits; bounded just beyond the target unit's own TimeoutStartSec.
_SOURCE_RECONCILE_START_TIMEOUT_SEC = SOURCE_RECONCILE_SYSTEMD_TIMEOUT_SECONDS + 5.0

# The leader's CamillaDSP feeds the snapserver pipe post-correction and
# post-master_gain, so the stream inherits the volume and its safety ceiling.
# Producer liveness is read from the ACTIVE CamillaDSP config, never from env
# intent.
#
# A dumb member's content lane is jasper.route.dac_content_ring: never snd-aloop
# (snapclient's snd_pcm_delay would lie) and never the raw DAC, which outputd owns.

OUTPUTD_UNIT = OUTPUTD_SERVICE
CAMILLA_UNIT = CAMILLA_SERVICE

# On a full install jasper-aec-reconcile is the SINGLE owner of jasper-voice +
# jasper-aec-bridge unit state, so a role change KICKS it: it reads the derived park
# flag below and restarts or parks voice per role + provider + mic. A streambox does
# not run it; there jasper-accessory-reconcile runs voice (ADR-0217).
AEC_RECONCILE_UNIT = AEC_RECONCILE_SERVICE
AUDIO_HARDWARE_RECONCILE = "/usr/local/sbin/jasper-audio-hardware-reconcile"

# camilla#2, the endpoint-crossover CamillaDSP instance (:1235), armed ONLY on an
# ACTIVE LEADER: `enable --now` on bond, after its statefile is re-seeded with the
# re-proven driver-domain graph, and `disable --now` on unbond. A failed arm fails
# closed to silence.
CROSSOVER_UNIT = "jasper-camilla-crossover.service"

# The exclusive active-content PCM: camilla#1 owns it in solo-active mode, camilla#2
# after the active-leader handoff. The release signal is the ring's writer lock: the
# C ioplug's writer holds an exclusive `flock` on `<ring>.writer.lock` for the life
# of its mapping, and the kernel drops an `flock` on process exit INCLUDING SIGKILL,
# so there is no frozen-state window.
#
# A box whose ring platform never armed has no such lock file, so the probe answers
# `unknown` and the arm fails closed to solo-active.
ACTIVE_CONTENT_WRITER_LOCK_PATH = ring_writer_lock_path(RING_ACTIVE_CONTENT_FILE)
ACTIVE_CONTENT_RELEASE_TIMEOUT_SEC = 0.8
ACTIVE_CONTENT_RELEASE_POLL_SEC = 0.05


@dataclass(frozen=True)
class _PcmHandleProbeResult:
    state: str  # "released" | "busy" | "unknown"
    reason: str
    detail: str = ""
    lock_path: str = ACTIVE_CONTENT_WRITER_LOCK_PATH
    attempts: int = 0
    timeout_sec: float = 0.0

    @property
    def released(self) -> bool:
        return self.state == "released"

    @property
    def busy(self) -> bool:
        return self.state == "busy"

    @property
    def unknown(self) -> bool:
        return self.state == "unknown"


@dataclass(frozen=True)
class RoleDecision:
    """The pre-apply role/permission decision for one reconcile pass.

    Never mutated: a refused bond calls :meth:`with_fallback` for a new decision
    with every role flag reset and ``cfg.enabled`` False. ``requested_cfg`` never
    changes; the fallback reads its park reason from it.
    """

    cfg: GroupingConfig
    requested_cfg: GroupingConfig
    plan: ReconcilePlan
    active: bool
    active_leader: bool
    passive_leader: bool
    active_speaker_leader: bool
    active_follower: bool
    active_endpoint: bool
    box_is_active: bool
    flat_output_allowed: bool
    refused_follower_fallback: bool
    transitioning_from_parked_role: bool

    @property
    def local_sources_allowed(self) -> bool:
        """The one permission predicate for local sources."""
        return (
            not config.local_sources_parked(self.cfg)
            and not self.refused_follower_fallback
            and not self.transitioning_from_parked_role
        )

    def with_fallback(self) -> "RoleDecision":
        """Reset every derived bond role after a fail-safe refusal."""
        cfg = replace(self.cfg, enabled=False)
        return replace(
            self,
            cfg=cfg,
            plan=plan(cfg),
            active=False,
            active_leader=False,
            active_follower=False,
            active_speaker_leader=False,
            passive_leader=False,
            active_endpoint=False,
            refused_follower_fallback=config.local_sources_parked(
                self.requested_cfg,
            ),
        )


def decide_role(
    requested_cfg: GroupingConfig,
    *,
    active_box_state: bool | None,
    flat_output_allowed: bool,
    prior_status: dict[str, Any],
) -> RoleDecision:
    """Derive the initial role decision from one wizard-owned request. PURE.

    ``transitioning_from_parked_role`` is frozen here from the LAST-published
    status: re-derived after this reconcile writes its own status, a retried
    transition would forget it is one.
    """
    cfg = requested_cfg
    transitioning_from_parked_role = (
        not config.local_sources_parked(requested_cfg)
        and prior_status.get("local_sources_allowed") is False
    )
    active = cfg.enabled and cfg.error is None
    active_leader = active and cfg.role == "leader"
    box_is_active = active_box_state is True
    active_follower = active and cfg.role == "follower" and box_is_active
    active_speaker_leader = active_leader and box_is_active
    passive_leader = active_leader and not box_is_active
    active_endpoint = active_follower or active_speaker_leader
    return RoleDecision(
        cfg=cfg,
        requested_cfg=requested_cfg,
        plan=plan(cfg),
        active=active,
        active_leader=active_leader,
        passive_leader=passive_leader,
        active_speaker_leader=active_speaker_leader,
        active_follower=active_follower,
        active_endpoint=active_endpoint,
        box_is_active=box_is_active,
        flat_output_allowed=flat_output_allowed,
        refused_follower_fallback=False,
        transitioning_from_parked_role=transitioning_from_parked_role,
    )


# Everything above is pure; everything below does real I/O and systemctl calls.


def _systemctl_unit_state(query: str, unit: str) -> bool | None:
    """Tri-state truth for one ``systemctl is-*`` query.

    A missing systemctl binary returns ``None`` silently; other spawn failures
    return ``None`` with one warning. A completed command is classified by its state
    TEXT, not its return code, so a manager/D-Bus error cannot pass for disabled or
    inactive.
    """
    result = unit_state(query, unit, timeout=_SYSTEMCTL_CONTROL_TIMEOUT_SEC)
    verdict = unit_query(result)
    if verdict is not None:
        return verdict
    if isinstance(result.error, FileNotFoundError):
        return None
    if result.error is not None:
        log_event(
            logger,
            "multiroom.reconcile.unit_state_probe_failed",
            unit=unit,
            query=query,
            error=result.error,
            level=logging.WARNING,
        )
        return None
    log_event(
        logger,
        "multiroom.reconcile.unit_state_probe_failed",
        unit=unit,
        query=query,
        rc=result.rc,
        state=result.word or "(none)",
        stderr=result.stderr,
        level=logging.WARNING,
    )
    return None


def _unit_is_active(unit: str) -> bool:
    """``systemctl is-active`` truth. Only explicit ``active`` is true.

    Transitional or unknown reads as not-active, the safe direction for the
    active-leader bake gate: a bake against a reader-less snapserver pipe cannot
    release the active-content ring, and arming camilla#2 would then fight camilla#1
    for it."""
    return _systemctl_unit_state("is-active", unit) is True


def _probe_active_content_pcm_once(
    *,
    lock_path: str | None = None,
) -> _PcmHandleProbeResult:
    """Try to take the ACTIVE ring's writer lock once, non-blocking.

      - the lock is FREE      -> ``released``: no writer owns the ACTIVE ring.
      - ``EWOULDBLOCK``       -> ``busy``: a live writer still owns it.
      - anything else         -> ``unknown``: the caller fails closed.

    1. **Never ``O_CREAT``.** A wrong-mode creation by an out-of-unit first creator
       locks the renderer out permanently (the sticky directory bit stops it
       deleting the file). An absent lock file means no writer has ever attached
       this ring.
    2. **Release immediately**, so the probe can never be the thing camilla#2
       contends with.
    3. **The TOCTOU is accepted.** camilla#1 could reattach between a successful
       probe and camilla#2's attach; that attach takes this same lock and gets
       ``-EBUSY`` if it lost the race.

    ``O_RDONLY`` because ``flock`` needs no write access, and the smaller request is
    likelier to succeed against a lock file created under a different uid.

    ``lock_path=None`` resolves :data:`ACTIVE_CONTENT_WRITER_LOCK_PATH` at CALL time:
    bound as a default, a caller that repoints the constant would silently probe the
    original path.
    """
    lock_path = ACTIVE_CONTENT_WRITER_LOCK_PATH if lock_path is None else lock_path
    try:
        fd = os.open(lock_path, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError as e:
        return _PcmHandleProbeResult(
            "unknown",
            "writer_lock_absent",
            detail=str(e),
            lock_path=lock_path,
        )
    except PermissionError as e:
        return _PcmHandleProbeResult(
            "unknown",
            "writer_lock_unopenable",
            detail=str(e),
            lock_path=lock_path,
        )
    except OSError as e:
        return _PcmHandleProbeResult(
            "unknown",
            "writer_lock_open_error",
            detail=str(e),
            lock_path=lock_path,
        )

    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            # The ONE busy answer: "could not ask" must not be reported as "someone
            # is holding it".
            return _PcmHandleProbeResult(
                "busy",
                "writer_lock_held",
                detail=str(e),
                lock_path=lock_path,
            )
        except OSError as e:
            return _PcmHandleProbeResult(
                "unknown",
                "writer_lock_probe_error",
                detail=str(e),
                lock_path=lock_path,
            )
        fcntl.flock(fd, fcntl.LOCK_UN)
        return _PcmHandleProbeResult(
            "released",
            "writer_lock_free",
            lock_path=lock_path,
        )
    finally:
        os.close(fd)


def _wait_for_active_content_pcm_release(
    *,
    timeout_sec: float = ACTIVE_CONTENT_RELEASE_TIMEOUT_SEC,
    interval_sec: float = ACTIVE_CONTENT_RELEASE_POLL_SEC,
    lock_path: str | None = None,
    sleep=time.sleep,
    monotonic=time.monotonic,
) -> _PcmHandleProbeResult:
    """Poll until camilla#1 has positively released the active-content PCM.

    Returns `busy` when a live writer still holds the lock at the timeout, and
    `unknown` when the lock cannot be asked at all. The caller arms camilla#2 ONLY on
    `released`; both others fail closed to solo-active.
    """
    lock_path = ACTIVE_CONTENT_WRITER_LOCK_PATH if lock_path is None else lock_path
    deadline = monotonic() + max(timeout_sec, 0.0)
    attempts = 0
    last = _PcmHandleProbeResult(
        "busy",
        "not_probed",
        lock_path=lock_path,
        timeout_sec=timeout_sec,
    )
    while True:
        attempts += 1
        last = _probe_active_content_pcm_once(lock_path=lock_path)
        if not last.busy:
            return replace(last, attempts=attempts, timeout_sec=timeout_sec)
        now = monotonic()
        if now >= deadline:
            detail = last.detail
            detail = f"{last.reason}: {detail}" if detail else last.reason
            return _PcmHandleProbeResult(
                "busy",
                "timeout",
                detail=detail,
                lock_path=lock_path,
                attempts=attempts,
                timeout_sec=timeout_sec,
            )
        sleep(min(interval_sec, max(deadline - now, 0.0)))


def _unit_absent_stderr(stderr: str) -> bool:
    """True when a systemctl failure means THE UNIT DOES NOT EXIST: a streambox
    never installs some full-speaker units (e.g. voice/AEC), so stopping one must be
    a clean no-op."""
    lowered = (stderr or "").lower()
    return "not loaded" in lowered or "not found" in lowered


def _unit_active(unit: str) -> bool | None:
    """Whether `unit`'s live ``ActiveState`` counts as active: running, starting,
    reloading or stopping. ``None`` on a probe failure or an unrecognized state.
    """
    result = unit_state("is-active", unit, timeout=_SYSTEMCTL_CONTROL_TIMEOUT_SEC)
    word = result.word or ""
    if state_is_live(word, activating_is_live=True) or word == "deactivating":
        return True
    return unit_query(result)


def _plan_changes_units(intents: tuple[UnitIntent, ...]) -> bool:
    """Whether applying `intents` would flip any unit's live ``ActiveState``.

    Probed BEFORE the plan runs. A probe failure counts as a change: an unproven
    state must not license skipping the post-role source barrier.
    """
    for it in intents:
        state = _unit_active(it.unit)
        if state is None or state != (it.desired == "start"):
            return True
    return False


def _apply(plan_: ReconcilePlan) -> int:
    """Apply a plan via systemctl. Returns a process exit code.

    A failure on one intent does not abort the rest of the plan: a half-applied bond
    is worse than a best-effort one. Units that do not exist on this install tier
    are clean no-ops.
    """
    rc = 0
    for it in plan_.intents:
        verb = it.desired
        try:
            run_systemctl(
                [verb, it.unit], timeout=_SYSTEMCTL_BLOCKING_TIMEOUT_SEC,
            ).check_returncode()
            log_event(
                logger,
                "multiroom.reconcile.unit",
                unit=it.unit,
                desired=it.desired,
                reason=it.reason,
            )
        except FileNotFoundError:
            log_event(
                logger,
                "multiroom.reconcile.unit_failed",
                unit=it.unit,
                desired=it.desired,
                error="systemctl_not_found",
                level=logging.ERROR,
            )
            rc = 1
        except subprocess.CalledProcessError as e:
            if _unit_absent_stderr(e.stderr):
                log_event(
                    logger,
                    "multiroom.reconcile.unit",
                    unit=it.unit,
                    desired=it.desired,
                    result="skipped_unit_absent",
                    reason=it.reason,
                )
                continue
            log_event(
                logger,
                "multiroom.reconcile.unit_failed",
                unit=it.unit,
                desired=it.desired,
                rc=e.returncode,
                stderr=(e.stderr or "").strip(),
                level=logging.ERROR,
            )
            rc = 1
        except (OSError, subprocess.SubprocessError) as e:
            log_event(
                logger,
                "multiroom.reconcile.unit_failed",
                unit=it.unit,
                desired=it.desired,
                error=e,
                stderr=(getattr(e, "stderr", "") or "").strip(),
                level=logging.ERROR,
            )
            rc = 1
    return rc


def _write_derived_env(
    keys: dict[str, str],
    *,
    path: str = OUTPUTD_GROUPING_ENV_FILE,
    consumer: str,
) -> tuple[bool, bool]:
    """Write a reconciler-owned derived environment file iff it changed.

    Returns ``(changed, ok)``. The caller restarts the consumer only on ``changed and
    ok``, because ``EnvironmentFile=`` is read at unit start.
    For the outputd consumer ``changed`` compares the non-blank assignments only:
    outputd reads each grouping key's blank as unset. For every other consumer any
    rewrite is a change: voice reads a set-empty socket as a real, invalid path. No
    keys means no file. Fail-soft; carries no secrets (mode 0644)."""
    body = "".join(f"{k}={v}\n" for k, v in keys.items())
    old, _ = read_env_file_text(path)
    if old == body or (old is None and not body):
        return (False, True)

    def assigned(text: str) -> dict[str, str]:
        return {k: v for k, v in parse_env_mapping(text).items() if v.strip()}

    try:
        if body:
            atomic_io.atomic_write_text(path, body, mode=0o644)
        else:
            Path(path).unlink(missing_ok=True)
    except OSError as e:
        log_event(
            logger,
            f"multiroom.reconcile.{consumer}_env_failed",
            path=path,
            error=e,
            level=logging.WARNING,
        )
        return (True, False)
    if consumer != "outputd":
        return (True, True)
    return (assigned(old or "") != assigned(body), True)


def _reset_failed_unit(unit: str) -> None:
    """Reset failed state before a DELIBERATE reconciler start or restart.

    A rapid burst of /grouping/set updates re-applies the lane env many times in
    seconds, and each restart spends a slot of the target's StartLimitBurst; a spent
    burst parks the unit, or reboots the box for outputd (StartLimitAction=reboot).
    Genuine crash loops still escalate: a daemon's own Restart= path does NOT call
    this.

    BEST-EFFORT: a failure here must never block the start it precedes."""
    try:
        run_systemctl(
            ["reset-failed", unit], timeout=_SYSTEMCTL_CONTROL_TIMEOUT_SEC,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log_event(
            logger,
            "multiroom.reconcile.reset_failed_error",
            unit=unit,
            error=e,
            level=logging.WARNING,
        )


def _restart_unit(
    unit: str,
    *,
    no_block: bool = False,
    active_only: bool = False,
) -> bool:
    """Restart a unit so it re-reads its grouping env. Fail-soft: the caller
    reflects a failure in the exit code.

    :func:`restart_broker.reset_then_manage` runs reset-failed FIRST (see
    :func:`_reset_failed_unit`) and enforces the broker's unit/verb allowlist. An
    unreachable broker falls back to a direct ``systemctl``, because this reconciler
    runs as root.

    `no_block` is for cross-owner kicks whose target owns its own downstream startup
    graph (grouping -> AEC -> voice). Same-owner restarts stay blocking so the
    reconciler fails loudly when an apply step it owns does not land.
    """
    verb = "try-restart" if active_only else "restart"
    resp = restart_broker.reset_then_manage(
        unit,
        verb=verb,
        reason="grouping_env_changed",
        no_block=no_block,
        timeout=(
            _SYSTEMCTL_CONTROL_TIMEOUT_SEC
            if no_block
            else _SYSTEMCTL_BLOCKING_TIMEOUT_SEC
        ),
    )
    if not resp.get("ok"):
        log_event(
            logger,
            "multiroom.reconcile.unit_restart_failed",
            unit=unit,
            error=str(resp.get("error") or f"rc={resp.get('rc')}"),
            stderr=(resp.get("stderr") or "").strip(),
            level=logging.ERROR,
        )
        return False
    log_event(
        logger,
        "multiroom.reconcile.unit_restarted",
        unit=unit,
        reason="grouping_env_changed",
        no_block=no_block,
        active_only=active_only,
    )
    return True


def _refresh_voice() -> bool:
    """Make voice re-read its grouping env through the owner of the unit. A streambox has
    no jasper-aec-reconcile, and its accessory reconciler alone starts or stops voice
    (ADR-0217), so there only a running voice restarts."""
    if voice_follows_accessory_mic():
        return _restart_unit(JASPER_VOICE_SERVICE, no_block=True, active_only=True)
    return _restart_unit(AEC_RECONCILE_UNIT, no_block=True)


def _source_reconciler_activation_busy() -> bool | None:
    """Return whether the source owner has an activation that can absorb a start.
    ``None`` when unknown; the caller handles that in the safe direction."""

    state = _unit_active(SOURCE_INTENT_RECONCILE_UNIT)
    if state is None:
        log_event(
            logger,
            "multiroom.reconcile.owner_state_probe_failed",
            unit=SOURCE_INTENT_RECONCILE_UNIT,
            level=logging.WARNING,
        )
    return state


def _converge_sources_after_role(*, grouping_active: bool, units_changed: bool) -> bool:
    """Run a fresh source pass after grouping's role plan and await it.

    A bare start can join an activation that read the PREVIOUS role. So: probe after
    the role apply; if an activation is busy (or its state cannot be trusted), join
    it as a bounded barrier, then start a new pass. If it is inactive, any activation
    racing the final start already sees the new role. ``start`` throughout, never
    ``restart``, which would interrupt an ordered source transition.

    ``jasper-source-intent-reconcile.service`` pulls in
    ``jasper-audio-hardware-reconcile.service`` (a ~30 s pass on a Pi Zero 2 W), so
    the barrier is skipped when grouping is off AND the role plan touched no unit.
    """
    if not grouping_active and not units_changed:
        log_event(
            logger,
            "multiroom.sources_barrier_skipped",
            reason="no_role_change",
        )
        return True

    unit = SOURCE_INTENT_RECONCILE_UNIT
    _reset_failed_unit(unit)
    busy = _source_reconciler_activation_busy()
    if busy is not False:
        try:
            run_systemctl(
                ["start", unit], timeout=_SOURCE_RECONCILE_START_TIMEOUT_SEC,
            ).check_returncode()
        except (OSError, subprocess.SubprocessError) as exc:
            stderr = getattr(exc, "stderr", "") or ""
            log_event(
                logger,
                "multiroom.reconcile.owner_barrier_failed",
                unit=unit,
                error=exc,
                stderr=stderr.strip(),
                level=logging.ERROR,
            )
            return False
        log_event(
            logger,
            "multiroom.reconcile.owner_prior_activation_drained",
            unit=unit,
            state_was_unknown=busy is None,
        )

    try:
        run_systemctl(
            ["start", unit], timeout=_SOURCE_RECONCILE_START_TIMEOUT_SEC,
        ).check_returncode()
    except (OSError, subprocess.SubprocessError) as exc:
        stderr = getattr(exc, "stderr", "") or ""
        log_event(
            logger,
            "multiroom.reconcile.source_converge_failed",
            unit=unit,
            error=exc,
            stderr=stderr.strip(),
            level=logging.ERROR,
        )
        return False
    log_event(
        logger,
        "multiroom.reconcile.source_converged",
        unit=unit,
        reason="grouping_role_applied",
        waited_for_prior_activation=busy is not False,
    )
    return True


def _ensure_unit_active(unit: str, *, reason: str) -> bool:
    """Start a required unit after clearing a stale start-limit state.

    If camilla#1 hit its start limit while camilla#2 held the active-content lane, a
    plain ``systemctl start`` stays parked until ``reset-failed`` runs.
    """
    if _unit_is_active(unit):
        return True
    _reset_failed_unit(unit)
    try:
        run_systemctl(
            ["start", unit], timeout=_SYSTEMCTL_BLOCKING_TIMEOUT_SEC,
        ).check_returncode()
    except FileNotFoundError:
        log_event(
            logger,
            "multiroom.reconcile.unit_start_failed",
            unit=unit,
            reason=reason,
            error="systemctl_not_found",
            level=logging.ERROR,
        )
        return False
    except subprocess.CalledProcessError as e:
        log_event(
            logger,
            "multiroom.reconcile.unit_start_failed",
            unit=unit,
            reason=reason,
            rc=e.returncode,
            stderr=(e.stderr or "").strip(),
            level=logging.ERROR,
        )
        return False
    except (OSError, subprocess.SubprocessError) as e:
        log_event(
            logger,
            "multiroom.reconcile.unit_start_failed",
            unit=unit,
            reason=reason,
            error=e,
            level=logging.ERROR,
        )
        return False
    log_event(
        logger,
        "multiroom.reconcile.unit_started",
        unit=unit,
        reason=reason,
    )
    return True


def _run_audio_hardware_reconcile(*, reason: str) -> bool:
    """Run the audio-hardware reconciler after an active-leader graph change.

    It is the single writer of /var/lib/jasper/outputd.env. Outputd must switch from
    the passive stereo lane to the active-content lane BEFORE camilla#2 is armed.
    """
    try:
        subprocess.run(
            [AUDIO_HARDWARE_RECONCILE, "--reason", reason],
            check=True,
            capture_output=True,
            text=True,
            timeout=_SYSTEMCTL_BLOCKING_TIMEOUT_SEC,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as e:
        stderr = getattr(e, "stderr", "") or ""
        log_event(
            logger,
            "multiroom.reconcile.audio_hardware_failed",
            reason=reason,
            error=e,
            stderr=stderr.strip(),
            level=logging.ERROR,
        )
        return False
    log_event(
        logger,
        "multiroom.reconcile.audio_hardware",
        reason=reason,
        result="reconciled",
    )
    return True


def _systemctl_crossover_unit(*verb: str, action: str) -> bool:
    """Run ``systemctl <verb...>`` against camilla#2. Fail-soft: a failed arm fails
    closed to silence."""
    try:
        run_systemctl(
            [*verb, CROSSOVER_UNIT], timeout=_SYSTEMCTL_BLOCKING_TIMEOUT_SEC,
        ).check_returncode()
    except (OSError, subprocess.SubprocessError) as e:
        stderr = getattr(e, "stderr", "") or ""
        log_event(
            logger,
            "multiroom.reconcile.crossover_unit_failed",
            unit=CROSSOVER_UNIT,
            action=action,
            error=e,
            stderr=stderr.strip(),
            level=logging.ERROR,
        )
        return False
    log_event(
        logger,
        "multiroom.reconcile.crossover_unit",
        unit=CROSSOVER_UNIT,
        action=action,
    )
    return True


def _arm_crossover_unit() -> bool:
    """``systemctl enable --now`` camilla#2 for an active leader. Idempotent.

    The crossover statefile MUST be re-seeded with the re-proven driver-domain graph
    BEFORE this, so a cold start never loads a flat statefile: full-range to a
    tweeter."""
    return _systemctl_crossover_unit("enable", "--now", action="armed")


def _disable_crossover_unit() -> bool:
    """``systemctl disable --now`` camilla#2 on unbond. Idempotent."""
    return _systemctl_crossover_unit("disable", "--now", action="disabled")


def _write_follower_status(
    *,
    active_follower: bool,
    blocked_reason: str,
    active_leader: bool = False,
    requested_cfg: GroupingConfig | None = None,
    local_sources_allowed: bool | None = None,
    path: str = FOLLOWER_STATUS_FILE,
    boot_id_reader: Callable[[], str] | None = None,
) -> bool:
    """Publish the effective-role authorization fact and UI status.

    A file, not env, because jasper-control is not restarted on a bond. I/O failures
    return ``False``: safety-sensitive callers must abort before granting local
    sources, while status-only callers may continue on the previous fact.

    ``active_follower`` / ``active_leader``: this box runs its Layer-A crossover on
    the bonded stream in that role. ``blocked_reason`` (non-empty): an active-endpoint
    transition was REFUSED, and the box fell back to solo active or kept its graph
    because ownership could not be changed safely.

    Every payload carries the current Linux boot ID. A grant without one is
    rewritten as a deny and returns ``False``: a persistent grant must never survive
    into a later boot as fresh truth.
    """
    read_boot_id = boot_id_reader or read_current_boot_id
    try:
        boot_id = normalise_boot_id(read_boot_id())
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        boot_id = ""
        log_event(
            logger,
            "multiroom.reconcile.boot_id_failed",
            error=exc,
            level=logging.ERROR,
        )
    grant_fresh = not (local_sources_allowed is True and not boot_id)
    if not grant_fresh:
        # Fail the caller's grant too, so grouping retries.
        local_sources_allowed = False
        log_event(
            logger,
            "multiroom.reconcile.source_grant_blocked",
            reason="boot_id_unavailable",
            level=logging.ERROR,
        )
    payload: dict[str, object] = {
        "active_follower": active_follower,
        "active_leader": active_leader,
        "blocked_reason": blocked_reason,
        "boot_id": boot_id,
    }
    if requested_cfg is not None:
        payload["requested_fingerprint"] = grouping_request_fingerprint(
            requested_cfg,
        )
    if local_sources_allowed is not None:
        payload["local_sources_allowed"] = local_sources_allowed
    body = json.dumps(payload, sort_keys=True) + "\n"
    try:
        atomic_io.atomic_write_text(path, body, mode=0o644)
    except OSError as e:
        log_event(
            logger,
            "multiroom.reconcile.follower_status_failed",
            path=path,
            error=e,
            level=logging.WARNING,
        )
        return False
    return grant_fresh


def _restart_outputd() -> bool:
    return _restart_unit(OUTPUTD_UNIT)


def _write_args_file(keys: dict[str, str], *, path: str = ARGS_FILE) -> bool:
    """Atomically write the derived snapcast args, one ``KEY=value`` line per key.

    False on any failure, never raises. Carries no secrets, so mode 0644.
    """
    body = "".join(f"{k}={v}\n" for k, v in keys.items())
    try:
        atomic_io.atomic_write_text(path, body, mode=0o644)
    except OSError as e:
        log_event(
            logger,
            "multiroom.reconcile.args_failed",
            path=path,
            error=e,
            level=logging.WARNING,
        )
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    """systemd ExecStart entrypoint for jasper-grouping-reconcile.service.

    Unknown args are ignored so a future caller adding a flag cannot crash the
    reconcile path.

    ORDER (load-bearing):

      1. Derived files before any unit work: ``EnvironmentFile=`` is read at unit
         start.
      2. CamillaDSP solo RESTORE on a box with no bonded graph to apply, BEFORE units
         stop, so the pipe's writer leaves before its reader.
      3. outputd restart, only when the lane env CHANGED.
      4. The unit plan (stops before starts).
      5. CamillaDSP bonded APPLY LAST, after snapserver started: a FIFO write-open
         blocks until a reader exists.

    A failed Camilla apply or restore flips the exit code and the reconcile still
    manages units.
    """
    parser = argparse.ArgumentParser(prog="jasper.multiroom.reconcile")
    parser.add_argument("--reason", default="manual")
    args, _unknown = parser.parse_known_args(argv)

    configure_logging()
    # The CamillaDSP graph swap below ducks, and needs a canonical target to release
    # to.
    from jasper.volume.volume_process import install_env_canonical_target_provider  # lazy: import cost — only main()'s CLI oneshot needs this; callers that import this module for its pure plan()/probe functions never reach main()

    install_env_canonical_target_provider()

    requested_cfg = config.load_config()
    prior_role_status = read_effective_role_status(FOLLOWER_STATUS_FILE)
    # An ACTIVE (multi-driver) follower runs Layer A on its own CamillaDSP; a DUMB
    # (single-DAC) follower uses outputd's dac_content ChannelPick.
    active_box_state, flat_output_allowed = output_topology_state()
    role = decide_role(
        requested_cfg,
        active_box_state=active_box_state,
        flat_output_allowed=flat_output_allowed,
        prior_status=prior_role_status,
    )
    log_event(
        logger,
        "multiroom.reconcile.start",
        reason=args.reason,
        enabled=role.cfg.enabled,
        role=role.cfg.role or "(none)",
        error=role.cfg.error or "(none)",
        active_box=("unknown" if active_box_state is None else role.box_is_active),
        active_follower=role.active_follower,
        active_leader=role.active_speaker_leader,
        summary=repr(role.plan.summary),
    )
    rc = 0
    endpoint_block_reason = ""
    active_leader_arm_blocked = False

    if active_box_state is None:
        endpoint_block_reason = "active_speaker_topology_unknown"
        log_event(
            logger,
            "multiroom.reconcile.active_restore_blocked",
            reason=endpoint_block_reason,
            action="preserve_runtime_graph",
            level=logging.ERROR,
        )
        _write_follower_status(
            active_follower=False,
            active_leader=False,
            blocked_reason=endpoint_block_reason,
            requested_cfg=requested_cfg,
            local_sources_allowed=role.local_sources_allowed,
            path=FOLLOWER_STATUS_FILE,
        )
        cleared, env_ok = _write_derived_env(
            outputd_grouping_env(role.cfg, flat_output_allowed=False),
            path=OUTPUTD_GROUPING_ENV_FILE,
            consumer="outputd",
        )
        if cleared and env_ok:
            _restart_outputd()
        # An unreadable topology denies the flat DAC output, which unarms outputd's
        # TTS socket, and voice must not be left aimed at a socket nobody serves.
        voice_cleared, voice_ok = _write_derived_env(
            voice_grouping_env(role.cfg, flat_output_allowed=False),
            path=VOICE_GROUPING_ENV_FILE,
            consumer="voice",
        )
        if voice_cleared and voice_ok:
            _refresh_voice()
        return 1

    # Installs the snapcast binaries when they are missing. BEFORE the
    # active-endpoint gate, whose precheck needs them. A failed install flips rc but
    # never raises: the snap units fail to start and the next reconcile retries.
    if role.active:
        from .provision import ensure_snapcast_installed  # lazy: import cost — only the active role branch of main() needs this

        prov = ensure_snapcast_installed()
        if prov["state"] == "failed":
            log_event(
                logger,
                "multiroom.reconcile.snapcast_provision_failed",
                detail=prov["detail"] or "(none)",
                level=logging.ERROR,
            )
            rc = 1
        elif prov["state"] == "installed":
            log_event(
                logger,
                "multiroom.reconcile.snapcast_provisioned",
                result="installed",
            )

    # Fail-safe to SOLO: build + re-prove the driver-domain graph BEFORE tearing down
    # the solo path (for an active leader, camilla#1's program bake too). If it
    # cannot be made safe, do NOT bond: the box keeps playing its own content instead
    # of half-parking silent. The CamillaDSP applies happen later, after snapcast is
    # up.
    if role.active_endpoint:
        try:
            if role.active_speaker_leader:
                from .active_leader_config import precheck_active_leader_sync  # lazy: import cost — only this role branch of main() needs it

                precheck_active_leader_sync(role.cfg)
            else:
                from .follower_config import precheck_active_follower_sync  # lazy: import cost — only this role branch of main() needs it

                precheck_active_follower_sync(role.cfg)
        except RuntimeError as e:
            endpoint_block_reason = getattr(
                e,
                "reason",
                "active_endpoint_precheck_error",
            )
            # Both literals stay greppable.
            blocked_event = (
                "multiroom.reconcile.active_leader_blocked"
                if role.active_speaker_leader
                else "multiroom.reconcile.active_follower_blocked"
            )
            log_event(
                logger,
                blocked_event,
                reason=endpoint_block_reason,
                error=e,
                level=logging.ERROR,
            )
            # Every role flag is reset, including active_leader, which gates the
            # step-6 stream-binding pin: a refused bond must never partially behave
            # like a leader.
            role = role.with_fallback()
            rc = 1

    # A solo-active box needs positive ownership proof BEFORE any role-derived file
    # or unit mutation: a partial `disable --now` can leave camilla#2 active. If
    # either probe is unknown, even the ordinary solo unit plan could remove
    # SNAPFIFO's reader and restart camilla#1 onto a ring camilla#2 still owns.
    prior_crossover_owned = False

    def block_active_restore(reason: str) -> int:
        log_event(
            logger,
            "multiroom.reconcile.active_restore_blocked",
            reason=reason,
            unit=CROSSOVER_UNIT,
            action="preserve_runtime_graph",
            level=logging.ERROR,
        )
        _write_follower_status(
            active_follower=False,
            active_leader=False,
            blocked_reason=reason,
            requested_cfg=requested_cfg,
            local_sources_allowed=role.local_sources_allowed,
            path=FOLLOWER_STATUS_FILE,
        )
        return 1

    if role.box_is_active and not role.active_leader and not role.active_follower:
        prior_crossover_enabled = _systemctl_unit_state(
            "is-enabled",
            CROSSOVER_UNIT,
        )
        prior_crossover_active = _systemctl_unit_state(
            "is-active",
            CROSSOVER_UNIT,
        )
        if prior_crossover_enabled is None or prior_crossover_active is None:
            return block_active_restore("crossover_ownership_state_unknown")
        prior_crossover_owned = prior_crossover_enabled or prior_crossover_active
        if prior_crossover_owned:
            if not _disable_crossover_unit():
                return block_active_restore("crossover_teardown_failed")
            crossover_active_after = _systemctl_unit_state(
                "is-active",
                CROSSOVER_UNIT,
            )
            if crossover_active_after is not False:
                return block_active_restore(
                    "crossover_inactive_state_unproven",
                )

    # Endpoint status for the grouping snapshot, or the block reason if the bond was
    # refused and this reconcile fell back to solo active.
    status_block_reason = endpoint_block_reason
    if role.transitioning_from_parked_role and not status_block_reason:
        status_block_reason = "role_transition_in_progress"
    role_status_ok = _write_follower_status(
        active_follower=role.active_follower,
        active_leader=role.active_speaker_leader,
        blocked_reason=status_block_reason,
        requested_cfg=requested_cfg,
        local_sources_allowed=role.local_sources_allowed,
        path=FOLLOWER_STATUS_FILE,
    )
    if not role_status_ok:
        log_event(
            logger,
            "multiroom.reconcile.effective_role_publish_failed",
            action="preserve_runtime_graph",
            level=logging.ERROR,
        )
        return 1

    # 1. Derived files — before any unit work.
    derived = assemble_args(role.cfg, active_endpoint=role.active_endpoint)
    wrote = _write_args_file(derived)
    set_keys = [k for k, v in derived.items() if v]
    log_event(
        logger,
        "multiroom.reconcile.args",
        path=ARGS_FILE,
        ok=wrote,
        set=",".join(set_keys) or "(none)",
    )

    # Module globals read at CALL time; a def-time default would pin the production
    # path.
    outputd_env = outputd_grouping_env(
        role.cfg,
        active_endpoint=role.active_endpoint,
        flat_output_allowed=role.flat_output_allowed,
    )
    env_changed, env_ok = _write_derived_env(
        outputd_env,
        path=OUTPUTD_GROUPING_ENV_FILE,
        consumer="outputd",
    )
    log_event(
        logger,
        "multiroom.reconcile.outputd_env",
        path=OUTPUTD_GROUPING_ENV_FILE,
        changed=env_changed,
        ok=env_ok,
        lane=outputd_env.get(DAC_CONTENT_LANE_ENV) or "(cleared)",
        channel=outputd_env.get(OUTPUTD_DAC_CONTENT_CHANNEL_ENV) or "(cleared)",
    )
    if not env_ok:
        rc = 1
    # No ring file to create here: both bonded rings are ioplug rings whose C writer
    # creates the file at open, and the install leaves them alone on purpose
    # (deploy/lib/install/ring-platform.sh).

    # 2. CamillaDSP solo RESTORE. An ACTIVE box restores its ACTIVE baseline, Layer A
    #    intact, NEVER a passive graph, which would be full-range to a tweeter.
    solo_restore_ok = True
    if role.active_leader or role.active_follower:
        pass
    elif role.box_is_active and prior_crossover_owned:
        # Unbond of an ACTIVE LEADER. The gate above has already disabled camilla#2
        # and proved it inactive, so camilla#1 can take the active ring back.
        try:
            from .active_leader_config import restore_active_leader_solo_sync  # lazy: import cost — only this role branch of main() needs it

            restored = restore_active_leader_solo_sync()
            if restored:
                log_event(
                    logger,
                    "multiroom.reconcile.camilla",
                    result="active_leader_solo_restored",
                    path=restored,
                )
        except Exception as e:  # noqa: BLE001 — fail-soft, surfaced via rc+doctor
            log_event(
                logger,
                "multiroom.reconcile.camilla_failed",
                action="active_leader_restore",
                error=e,
                level=logging.ERROR,
            )
            solo_restore_ok = False
            rc = 1
    elif role.box_is_active:
        try:
            from .follower_config import restore_active_follower_solo_sync  # lazy: import cost — only this role branch of main() needs it

            restored = restore_active_follower_solo_sync()
            if restored:
                log_event(
                    logger,
                    "multiroom.reconcile.camilla",
                    result="active_solo_restored",
                    path=restored,
                )
        except Exception as e:  # noqa: BLE001 — fail-soft, surfaced via rc+doctor
            log_event(
                logger,
                "multiroom.reconcile.camilla_failed",
                action="active_restore",
                error=e,
                level=logging.ERROR,
            )
            solo_restore_ok = False
            rc = 1
    else:
        try:
            from .leader_config import restore_solo_config_sync  # lazy: import cost — only this role branch of main() needs it

            restored = restore_solo_config_sync()
            if restored:
                log_event(
                    logger,
                    "multiroom.reconcile.camilla",
                    result="solo_restored",
                    path=restored,
                )
        except Exception as e:  # noqa: BLE001 — fail-soft, surfaced via rc+doctor
            log_event(
                logger,
                "multiroom.reconcile.camilla_failed",
                action="restore",
                error=e,
                level=logging.ERROR,
            )
            solo_restore_ok = False
            rc = 1

    # 3. outputd picks up the lane env only at unit start. For an active leader,
    # defer that restart until camilla#1's bake is live and camilla#2's statefile is
    # seeded: the audio-hardware reconciler needs that graph pair as evidence to
    # switch outputd to the active-content lane. A restart here would still use the
    # solo baseline and re-open the passive lane.
    defer_outputd_restart = role.active_speaker_leader
    outputd_restart_ok = True
    if env_changed and env_ok and not defer_outputd_restart:
        outputd_restart_ok = _restart_outputd()
        if not outputd_restart_ok:
            rc = 1

    # 3b. Voice's grouping-derived env (TTS socket flip + park flag). A voice restart
    # costs ~10-15 s and must happen only on a real bond/unbond.
    voice_env = voice_grouping_env(
        role.cfg,
        active_endpoint=role.active_endpoint,
        flat_output_allowed=role.flat_output_allowed,
    )
    voice_changed, voice_ok = _write_derived_env(
        voice_env,
        path=VOICE_GROUPING_ENV_FILE,
        consumer="voice",
    )
    log_event(
        logger,
        "multiroom.reconcile.voice_env",
        path=VOICE_GROUPING_ENV_FILE,
        changed=voice_changed,
        ok=voice_ok,
        socket=voice_env.get(VOICE_TTS_SOCKET_ENV, "(solo: fanin default)"),
        park=voice_env.get(VOICE_PARK_ENV, "0"),
    )
    if not voice_ok:
        rc = 1
    voice_refresh_ok = True
    if voice_changed and voice_ok and not (voice_refresh_ok := _refresh_voice()):
        rc = 1

    # 3c. shairport's bonded-leader AirPlay offset delta. jasper-apply-airplay-mode
    # reads this file in shairport's ExecStartPre, so the restart in step 4b applies
    # it.
    airplay_env = airplay_grouping_env(role.cfg)
    airplay_changed, airplay_ok = _write_derived_env(
        airplay_env,
        path=AIRPLAY_GROUPING_ENV_FILE,
        consumer="airplay",
    )
    log_event(
        logger,
        "multiroom.reconcile.airplay_env",
        path=AIRPLAY_GROUPING_ENV_FILE,
        changed=airplay_changed,
        ok=airplay_ok,
        extra_delay_sec=airplay_env.get(AIRPLAY_BONDED_EXTRA_DELAY_ENV, "(solo)"),
    )
    if not airplay_ok:
        rc = 1

    # 4. The unit plan (stops before starts). Probed before it runs, see
    # _plan_changes_units.
    units_changed = _plan_changes_units(role.plan.intents)
    apply_rc = _apply(role.plan)
    rc = max(rc, apply_rc)

    # 4b. Apply a changed AirPlay offset. Skip a bonded FOLLOWER: the plan parked its
    # shairport, and a restart would un-park it.
    is_bonded_follower = config.local_sources_parked(role.cfg)
    airplay_refresh_ok = True
    if airplay_changed and airplay_ok and not is_bonded_follower:
        # AirPlay may be household-Off, and a plain restart ignores unit enablement
        # and would resurrect it.
        airplay_refresh_ok = _restart_unit(SHAIRPORT_UNIT, active_only=True)
        if not airplay_refresh_ok:
            rc = 1

    # 5. Bonded apply LAST (snapserver is up → the pipe has its reader; snapclient
    #    is up → the grouping ring has its writer).
    if role.passive_leader:
        try:
            from .leader_config import apply_bonded_leader_config_sync  # lazy: import cost — only the passive-leader branch of main() needs it

            applied = apply_bonded_leader_config_sync(role.cfg)
            log_event(
                logger,
                "multiroom.reconcile.camilla",
                result="bonded",
                path=applied,
            )
        except Exception as e:  # noqa: BLE001 — fail-soft, surfaced via rc+doctor
            log_event(
                logger,
                "multiroom.reconcile.camilla_failed",
                action="bonded_apply",
                error=e,
                level=logging.ERROR,
            )
            rc = 1
    elif role.active_speaker_leader:
        # The two-instance setup is viable ONLY if the wire is up: camilla#1's bake
        # writes a FIFO that needs snapserver as its reader, and ONLY a successful
        # bake moves camilla#1 off the active ring so camilla#2 can take it.
        # Otherwise the two instances fight for it and camilla#1 exhausts its start
        # limit, so STAY SOLO-ACTIVE.
        if not _unit_is_active(SNAPSERVER_UNIT):
            log_event(
                logger,
                "multiroom.reconcile.active_leader_blocked",
                reason="snapserver_not_active",
                detail=(
                    "active-leader wire is down; staying solo-active "
                    "(camilla#1 keeps the DAC, camilla#2 un-armed)"
                ),
                level=logging.ERROR,
            )
            if not _disable_crossover_unit():
                rc = 1
            rc = 1
        else:
            # camilla#1 bakes to the pipe; THEN the camilla#2 statefile is RE-SEEDED
            # with the re-proven driver-domain graph, before the audio-hardware
            # reconcile sizes outputd's active lane. camilla#2 is disabled before the
            # bake, so a trim-only rewrite is picked up by process start rather than
            # lost to an idempotent systemd no-op.
            bake_ok = False
            if not _disable_crossover_unit():
                rc = 1
            elif not _ensure_unit_active(CAMILLA_UNIT, reason="active-leader-bake"):
                rc = 1
            else:
                active_leader_action = "active_leader_bake_apply"
                try:
                    from .active_leader_config import (
                        apply_active_leader_bake_sync,
                        seed_crossover_statefile,
                    )  # lazy: import cost — only the active-leader-bake branch of main() needs it

                    applied = apply_active_leader_bake_sync()
                    log_event(
                        logger,
                        "multiroom.reconcile.camilla",
                        result="active_leader_bake",
                        path=applied,
                    )
                    bake_ok = True
                    active_leader_action = "active_leader_crossover_seed"
                    seed_crossover_statefile()
                    if not _run_audio_hardware_reconcile(
                        reason="grouping-active-leader-bake",
                    ):
                        bake_ok = False
                        rc = 1
                except Exception as e:  # noqa: BLE001 — fail-soft, surfaced via rc+doctor
                    log_event(
                        logger,
                        "multiroom.reconcile.camilla_failed",
                        action=active_leader_action,
                        error=e,
                        level=logging.ERROR,
                    )
                    rc = 1
            # Arm camilla#2 ONLY when the bake moved camilla#1 off the active-content
            # PCM, outputd re-converged to the active lane, and the exclusive handle
            # positively released. A successful CamillaDSP config reload is not
            # enough: the transport can lag the actual close, and arming into that
            # window races EBUSY against camilla#1's start limit.
            if bake_ok:
                if _unit_is_active(CROSSOVER_UNIT):
                    log_event(
                        logger,
                        "multiroom.reconcile.active_leader_handle_probe",
                        pcm=RING_ACTIVE_PLAYBACK_DEVICE,
                        lock_path=ACTIVE_CONTENT_WRITER_LOCK_PATH,
                        result="already_armed",
                        reason="crossover_unit_active",
                    )
                else:
                    probe = _wait_for_active_content_pcm_release()
                    log_event(
                        logger,
                        "multiroom.reconcile.active_leader_handle_probe",
                        pcm=RING_ACTIVE_PLAYBACK_DEVICE,
                        lock_path=probe.lock_path,
                        result=probe.state,
                        reason=probe.reason,
                        detail=probe.detail or "(none)",
                        attempts=probe.attempts,
                        timeout_sec=probe.timeout_sec,
                        level=logging.WARNING if probe.unknown else logging.INFO,
                    )
                    if not probe.released:
                        # `busy` and `unknown` both fail closed to solo-active. See
                        # ACTIVE_CONTENT_WRITER_LOCK_PATH for which boxes reach
                        # `unknown`.
                        endpoint_block_reason = (
                            "active_content_pcm_busy"
                            if probe.busy
                            else "active_content_pcm_unverified"
                        )
                        active_leader_arm_blocked = True
                        log_event(
                            logger,
                            "multiroom.reconcile.active_leader_blocked",
                            reason=endpoint_block_reason,
                            detail=(
                                "active-content playback PCM not positively "
                                f"released after camilla#1 bake (state="
                                f"{probe.state}, reason={probe.reason}); "
                                "restoring solo-active and leaving camilla#2 "
                                "un-armed"
                            ),
                            pcm=RING_ACTIVE_PLAYBACK_DEVICE,
                            lock_path=probe.lock_path,
                            probe_reason=probe.reason,
                            probe_detail=probe.detail or "(none)",
                            attempts=probe.attempts,
                            timeout_sec=probe.timeout_sec,
                            level=logging.ERROR,
                        )
                        try:
                            from .active_leader_config import (
                                restore_active_leader_solo_sync,
                            )  # lazy: import cost — only this bake-failure rollback path needs it

                            restored = restore_active_leader_solo_sync()
                            if restored:
                                log_event(
                                    logger,
                                    "multiroom.reconcile.camilla",
                                    result=(
                                        "active_leader_solo_restored_after_pcm_busy"
                                    ),
                                    path=restored,
                                )
                        except (
                            CamillaUnavailable,
                            DspApplyError,
                            OSError,
                            RuntimeError,
                            TimeoutError,
                            ValueError,
                        ) as e:
                            log_event(
                                logger,
                                "multiroom.reconcile.camilla_failed",
                                action="active_leader_pcm_busy_restore",
                                error=e,
                                level=logging.ERROR,
                            )
                        _write_follower_status(
                            active_follower=False,
                            active_leader=False,
                            blocked_reason=endpoint_block_reason,
                            requested_cfg=requested_cfg,
                            local_sources_allowed=role.local_sources_allowed,
                            path=FOLLOWER_STATUS_FILE,
                        )
                        rc = 1
                    elif not _arm_crossover_unit():
                        rc = 1
            else:
                log_event(
                    logger,
                    "multiroom.reconcile.camilla",
                    result="active_leader_crossover_arm_skipped",
                    reason="crossover_not_ready",
                )
                rc = 1

    if role.active_leader and not active_leader_arm_blocked:
        # 6. Re-bind every PERSISTED snapcast group to our stream, because a stale
        # server.json binding silently mutes the whole bond behind green health. Last,
        # so snapserver has had its longest warm-up; an unreachable snapserver flips
        # the exit code.
        from .snapcast_rpc import ensure_groups_on_stream  # lazy: import cost — only main()'s bonded-leader stream-binding step needs it

        report = ensure_groups_on_stream(SNAP_STREAM_ID)
        log_event(
            logger,
            "multiroom.reconcile.stream_binding",
            reachable=report["reachable"],
            groups=report["groups"],
            fixed=report["fixed"],
            failed=report["failed"],
            want=SNAP_STREAM_ID,
        )
        if not report["reachable"] or report["failed"]:
            rc = 1

    # 5b. Active FOLLOWER CamillaDSP swap LAST (snapclient is up → the grouping ring
    #     has its writer, so CamillaDSP locks immediately). The readiness gate above
    #     proved the graph, so no capture content can produce a full-range driver
    #     feed. A failed swap keeps CamillaDSP on its prior safe solo-active graph.
    if role.active_follower:
        try:
            from .follower_config import apply_prebuilt_follower_config_sync  # lazy: import cost — only the active-follower branch of main() needs it

            applied = apply_prebuilt_follower_config_sync()
            log_event(
                logger,
                "multiroom.reconcile.camilla",
                result="active_follower",
                path=applied,
            )
        except Exception as e:  # noqa: BLE001 — fail-soft, surfaced via rc+doctor
            log_event(
                logger,
                "multiroom.reconcile.camilla_failed",
                action="active_follower_apply",
                error=e,
                level=logging.ERROR,
            )
            rc = 1

    # Grant local sources only AFTER every load-bearing solo transition has
    # succeeded: until this point the earlier status denies them, so a concurrent
    # systemd start cannot enter while the old follower graph is still live. Any
    # failed step leaves the deny in place for the next reconcile to repair.
    source_grant_pending = (
        role.refused_follower_fallback or role.transitioning_from_parked_role
    )
    if source_grant_pending:
        transition_landed = all(
            (
                wrote,
                env_ok,
                solo_restore_ok,
                outputd_restart_ok,
                voice_ok,
                voice_refresh_ok,
                airplay_ok,
                airplay_refresh_ok,
                apply_rc == 0,
            )
        )
        # A refused follower returns nonzero for the rejected bond even after its safe
        # solo fallback landed. An ordinary follower->solo/leader transition has no
        # such expected error.
        if role.transitioning_from_parked_role and not role.refused_follower_fallback:
            transition_landed = transition_landed and rc == 0
        if transition_landed:
            grant_published = _write_follower_status(
                active_follower=False,
                active_leader=(
                    role.active_speaker_leader
                    if role.transitioning_from_parked_role
                    else False
                ),
                blocked_reason=(
                    endpoint_block_reason if role.refused_follower_fallback else ""
                ),
                requested_cfg=requested_cfg,
                local_sources_allowed=True,
                path=FOLLOWER_STATUS_FILE,
            )
            if not grant_published:
                rc = 1
                log_event(
                    logger,
                    (
                        "multiroom.reconcile.fallback_source_grant_failed"
                        if role.refused_follower_fallback
                        else "multiroom.reconcile.role_transition_grant_failed"
                    ),
                    reason=endpoint_block_reason,
                    action="sources_remain_parked",
                    level=logging.ERROR,
                )
        else:
            log_event(
                logger,
                (
                    "multiroom.reconcile.fallback_sources_parked"
                    if role.refused_follower_fallback
                    else "multiroom.reconcile.role_transition_sources_parked"
                ),
                reason=endpoint_block_reason,
                action="retry_reconcile",
                level=logging.ERROR,
            )

    # 7. Hand the completed role to the one source owner, which reads grouping
    # permission fresh.
    if not _converge_sources_after_role(
        grouping_active=role.active,
        units_changed=units_changed,
    ):
        rc = 1

    log_event(logger, "multiroom.reconcile.done", rc=rc)
    # The kick for a change made during this pass waits in a child of
    # jasper-control and dies with it. `repr`: a NaN field is never equal to itself.
    if repr(config.load_config()) != repr(requested_cfg):
        return main(argv)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
