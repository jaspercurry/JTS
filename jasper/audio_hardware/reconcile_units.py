# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The reconcile pass's systemd steps: role-unit gating, the output park,
the restarts and the coupling kick."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from jasper.audio_hardware.reconcile_common import _Abort, _log_token
from jasper.platform.service_units import (
    AEC_RECONCILE_SERVICE,
    FANIN_SERVICE,
    JASPER_VOICE_SERVICE,
    OUTPUTD_SERVICE,
    SYSTEMCTL_TIMEOUT_SEC,
    restart_for_change,
    run_systemctl,
    start_for_change,
    stop_for_change,
)

if TYPE_CHECKING:
    from jasper.audio_hardware.reconcile import Pass

DAC_INIT_UNIT = "jasper-dac-init.service"
OUTPUTD_UNIT = OUTPUTD_SERVICE
VOICE_UNIT = JASPER_VOICE_SERVICE
AEC_RECONCILE_UNIT = AEC_RECONCILE_SERVICE
FANIN_UNIT = FANIN_SERVICE
COUPLING_AUTO_UNIT = "jasper-fanin-coupling-auto.service"

#: ``systemctl_call(timeout=...)``'s "use SYSTEMCTL_TIMEOUT_SEC" default, read
#: at CALL time rather than bound at import. Not a legal timeout itself.
_MANAGER_BOUND = -1.0


def systemctl_call(
    run: Pass, *args: str, quiet: bool = False, timeout: float | None = _MANAGER_BOUND
) -> int:
    """Run one systemctl verb. Returns its exit code, never raises.

    ``timeout`` bounds only how long an UNRESPONSIVE MANAGER may stall the
    pass. A BLOCKING lifecycle verb passes ``None`` and is bounded by this
    unit's own ``TimeoutStartSec=50s``: a shorter cap on ``stop
    jasper-voice.service`` (``TimeoutStopSec=14s``) would report a failure for
    a stop still within its budget, and one on ``enable`` would abort the pass
    mid-restart on a slow daemon-reload.
    """
    bound = SYSTEMCTL_TIMEOUT_SEC if timeout == _MANAGER_BOUND else timeout
    try:
        return run_systemctl(
            args, executable=run.systemctl, capture_output=False, quiet=quiet,
            timeout=bound,
        ).returncode
    except OSError:
        return 127
    except subprocess.TimeoutExpired:
        # An unresponsive manager is a FAILED call. 124 is timeout(1)'s code.
        run.log(
            "systemctl_timeout",
            command=" ".join(args),
            timeout_sec=bound,
        )
        return 124


def systemctl_required(
    run: Pass, *args: str, timeout: float | None = _MANAGER_BOUND
) -> None:
    rc = systemctl_call(run, *args, timeout=timeout)
    if rc != 0:
        raise _Abort(rc)


def restart_dac_init_for_record_change(run: Pass) -> None:
    """Restart the mixer pin only when the record it reads CHANGED.

    RemainAfterExit makes a plain `start` a no-op, and a restart per pass would
    spawn an interpreter on every udev sound event (ADR-0226). --no-block: the
    unit is ordered Before= camilla and the renderers. An early exit after the
    record write calls this too, so the pin its changed record earned still
    restarts.
    """
    if not run.record_changed:
        return
    restart_for_change(DAC_INIT_UNIT, no_block=True, executable=run.systemctl)
    run.log("dac_init_restarted", output_dac_id=run.output_dac_id or "unknown")


def gate_role_services(run: Pass) -> None:
    # Enabled on every box: jasper-dac-init asks the registry which controls a
    # DAC pins. --no-reload: this pass does not write the unit's file, so the
    # reload only costs time under memory pressure.
    systemctl_required(run, "enable", "--no-reload", DAC_INIT_UNIT, timeout=None)
    if run.record_changed:
        restart_dac_init_for_record_change(run)
    else:
        start_for_change(DAC_INIT_UNIT, timeout=None, executable=run.systemctl)


def park_output_audio(run: Pass) -> None:
    # Voice only on a full box, where the AEC reconcile starts it again. Elsewhere
    # jasper-accessory-reconcile owns it, and no DAC event starts that (ADR-0217).
    full = install_profile(run.install_profile_file) == "full"
    units = (VOICE_UNIT, OUTPUTD_UNIT) if full else (OUTPUTD_UNIT,)
    # Blocking, in one transaction, so the reset finds both stopped and the
    # sweep leaves them off: voice's TimeoutStopSec=14s bounds it (outputd's is
    # 5s), inside this unit's TimeoutStartSec=50s.
    stop_for_change(*units, timeout=None, executable=run.systemctl)
    run.log(
        "output_parked",
        output_dac_id=run.output_dac_id,
        output_dac_card=run.output_dac_card,
        recognized=int(run.output_dac_recognized),
        observed_blockers=_log_token(
            ",".join(run.observed.blocker_codes) or "none"
        ),
    )


def install_profile(path: str) -> str:
    """The box's install profile; only a genuinely absent marker means full."""
    marker = Path(path)
    if not marker.exists() and not marker.is_symlink():
        return "full"
    try:
        first = marker.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError, UnicodeDecodeError):
        return "unknown"
    return first or "unknown"


def restart_audio_if_needed(run: Pass) -> None:
    profile = install_profile(run.install_profile_file)
    if profile == "full":
        systemctl_call(run, "stop", VOICE_UNIT, quiet=True, timeout=None)
    # SEPARATE transactions, deliberately unordered: jasper-aec-init refuses to
    # certify a STATUS older than outputd.env, and the AEC reconciler keeps the
    # chip beam lane, disclosed, until that unit runs again (ADR-0450).
    restart_for_change(OUTPUTD_UNIT, no_block=True, executable=run.systemctl)
    if profile == "full":
        # A plain restart: this oneshot declares no start-rate limit, so there
        # is no parked state to reset.
        systemctl_call(
            run, "--no-block", "restart", AEC_RECONCILE_UNIT, quiet=True
        )
    run.log(
        "audio_restarted",
        output_dac_id=run.output_dac_id,
        output_dac_card=run.output_dac_card,
        brain_restarted=1 if profile == "full" else 0,
        install_profile=_log_token(profile[:32]),
    )


def restart_outputd_only(run: Pass) -> None:
    """Bounce ONLY jasper-outputd for an outputd.env-only change, which cannot
    move the mic/input profile: stopping jasper-voice would deafen the speaker
    for ~10-15 s."""
    restart_for_change(OUTPUTD_UNIT, no_block=True, executable=run.systemctl)
    run.log(
        "outputd_only_restarted",
        output_dac_id=run.output_dac_id,
        output_dac_card=run.output_dac_card,
    )


def restart_route_runtime_if_needed(run: Pass) -> None:
    if run.route_fanin_changed:
        restart_for_change(FANIN_UNIT, no_block=True, executable=run.systemctl)
    run.log(
        "route_runtime_restarted",
        fanin_env=run.fanin_env_file,
        fanin_restarted=int(run.route_fanin_changed),
    )


def kick_fanin_coupling_auto(run: Pass, dac_changed: int, render_moved: int) -> None:
    """Ask the coupling reconciler to converge: it owns the ring files that a
    DAC swap to another width leaves stale. That pass can start this one too:
    jasper.control.fanin_converge does so after it re-emits the graph at the ring.

    --no-block: the coupling pass can run for minutes, and this unit's
    TimeoutStartSec is 50 s.
    """
    # The installer refuses this start (fence_fanin_coupling) and runs the coupling
    # pass itself later (resolve_fanin_coupling_default).
    if run.reason == "install":
        return
    rc = systemctl_call(run, "--no-block", "start", COUPLING_AUTO_UNIT, quiet=True)
    result = "started" if rc == 0 else "start_failed"
    run.log(
        "coupling_kick",
        result=result,
        dac_env_changed=dac_changed,
        render_changed=render_moved,
    )


def start_outputd_if_recognized(run: Pass) -> None:
    # A plain start, no reset-failed (ADR-0409): jasper-camilla Wants= this
    # unit, so a reset here would let a camilla crash loop keep an outputd
    # crash loop off its StartLimitAction.
    systemctl_call(run, "--no-block", "start", OUTPUTD_UNIT, quiet=True)
    run.log(
        "outputd_start_requested",
        output_dac_id=run.output_dac_id,
        output_dac_card=run.output_dac_card,
        recognized=1,
    )
