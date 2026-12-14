# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The reconcile pass's systemd steps: role-unit gating, the output park,
the restarts and the coupling kick.

Each step reads the pass's state and names what it did on the pass's own
journal line; ``Pass.execute`` decides which ones run, and in what order.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from jasper.audio_hardware.reconcile_common import _Abort, _log_token
from jasper.platform.service_units import (
    AEC_RECONCILE_SERVICE,
    FANIN_SERVICE,
    JASPER_VOICE_SERVICE,
    OUTPUTD_SERVICE,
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

def restart_dac_init_for_record_change(run: Pass) -> None:
    """Restart the mixer pin only when the record it reads CHANGED.

    RemainAfterExit makes a plain `start` a no-op otherwise, and a restart
    per pass would spawn an interpreter on every udev sound event
    (ADR-0226). --no-block: the unit is ordered Before= camilla and the
    renderers. Called from gate_role_services AND from every early exit
    between the record write and it, so a pass that aborts there still
    restarts the pin its own changed record earned.
    """
    if not run.record_changed:
        return
    restart_for_change(DAC_INIT_UNIT, no_block=True, executable=run.systemctl)
    run.log("dac_init_restarted", output_dac_id=run.output_dac_id or "unknown")


def gate_role_services(run: Pass) -> None:
    # The pin is enabled on every box: which controls a DAC pins is the
    # registry's answer, and jasper-dac-init is where it is asked.
    # --no-reload: this pass does not write the unit's file, so the
    # implicit reload `enable` would otherwise trigger buys nothing and
    # only costs time under memory pressure (#3639, the same fix
    # jasper/audio_routes/source_intent.py's _UNIT_ENABLEMENT_VERBS already made).
    # Unbounded: a blocking enable is bounded by this unit's own
    # TimeoutStartSec; capping it would abort a pass on a slow daemon-reload.
    try:
        rc = run_systemctl(
            ["enable", "--no-reload", DAC_INIT_UNIT], executable=run.systemctl,
            capture_output=False, timeout=None,
        ).returncode
    except OSError:
        rc = 127
    if rc != 0:
        raise _Abort(rc)
    if run.record_changed:
        restart_dac_init_for_record_change(run)
    else:
        start_for_change(DAC_INIT_UNIT, timeout=None, executable=run.systemctl)


def park_output_audio(run: Pass) -> None:
    stop_for_change(VOICE_UNIT, OUTPUTD_UNIT, no_block=True, executable=run.systemctl)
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
    """The box's install profile; only a genuinely absent marker gets the
    historical full-brain default."""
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
        stop_for_change(VOICE_UNIT, timeout=None, executable=run.systemctl)
    # These are SEPARATE transactions, deliberately unordered. Correctness
    # does not depend on winning the race with jasper-aec-init: it refuses
    # to certify a STATUS older than outputd.env and leaves the chip
    # bypassed; the AEC reconciler keeps the chip beam lane, disclosed, until
    # the init unit runs again (ADR-0450).
    restart_for_change(OUTPUTD_UNIT, no_block=True, executable=run.systemctl)
    if profile == "full":
        restart_for_change(
            AEC_RECONCILE_UNIT, no_block=True, executable=run.systemctl
        )
    run.log(
        "audio_restarted",
        output_dac_id=run.output_dac_id,
        output_dac_card=run.output_dac_card,
        brain_restarted=1 if profile == "full" else 0,
        install_profile=_log_token(profile[:32]),
    )


def restart_outputd_only(run: Pass) -> None:
    """Bounce ONLY jasper-outputd for an outputd.env-only change.

    None of those can move the mic/input profile, so unlike the full path
    this must NOT stop jasper-voice or kick the AEC reconciler: wake
    detection stays up across the restart instead of being deafened for
    ~10-15 s on a routine /sources/ toggle (#1257).
    """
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
    """Ask the coupling reconciler to converge after a successful runtime
    graph convergence — the DAC-swap edge (#2285 P7).

    --no-block IS LOAD-BEARING: the coupling pass kicks this unit back
    synchronously during its arm, so a blocking start would wait on a pass
    waiting on this one. systemd also coalesces starts of an already-active
    oneshot, so each external event causes at most one follow-up pass and
    the pair cannot ping-pong.
    """
    # Refused while an install owns the core-graph window (#5470).
    rc = start_for_change(
        COUPLING_AUTO_UNIT, no_block=True, executable=run.systemctl
    )
    result = "started" if rc == 0 else "start_failed"
    run.log(
        "coupling_kick",
        result=result,
        dac_env_changed=dac_changed,
        render_changed=render_moved,
    )


def start_outputd_if_recognized(run: Pass) -> None:
    start_for_change(OUTPUTD_UNIT, no_block=True, executable=run.systemctl)
    run.log(
        "outputd_start_requested",
        output_dac_id=run.output_dac_id,
        output_dac_card=run.output_dac_card,
        recognized=1,
    )
