# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What the reconcile pass renders from its verdict: asound.conf, the shm-ring
conf.d wire, the flat cutover graph, and the boot statefile the graph
selector proves for the saved topology."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from jasper.audio_hardware.reconcile_common import _Abort, _ensure_dir, _log_token
from jasper.camilla import topology_gate_state

if TYPE_CHECKING:
    from jasper.audio_hardware.reconcile import Pass


def render_asound_if_needed(run: Pass) -> bool:
    source = Path(run.asound_source_template)
    if not source.is_file():
        run.log(
            "asound_skip", source_template=run.asound_source_template, missing=1
        )
        return False
    try:
        return _publish_asound(run, source, Path(run.asound_conf))
    except OSError as exc:
        # Fails the unit: nothing has been restarted yet, and continuing would
        # restart outputd against an asound.conf that names a different DAC
        # than the outputd.env this pass already committed.
        raise _Abort(
            run.rejected_stage_exit(
                "asound_render_failed",
                stage="asound_conf",
                detail=_log_token(f"{type(exc).__name__}: {exc}"),
                output_dac_id=run.output_dac_id,
                output_dac_card=_log_token(run.output_dac_card),
                preserved_existing=1,
            )
        ) from None


def _publish_asound(run: Pass, source: Path, destination: Path) -> bool:
    _ensure_dir(destination.parent, 0o755)
    handle, tmp = tempfile.mkstemp(
        prefix=destination.name + ".", dir=destination.parent
    )
    os.close(handle)
    run.asound_conf_temp = tmp
    # Render and validate BEFORE replacing the live asound.conf: the shared
    # renderer fails closed on a recognized DAC with no card, and an ignored
    # failure would clobber the working file with an empty one.
    rendered = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; jasper_asound_render_template "$2" "$3"',
            "jasper-asound-render",
            run.asound_render_lib,
            str(source),
            tmp,
        ],
        check=False,
        env={
            **os.environ,
            "OUTPUT_DAC_CARD": run.output_dac_card,
            "OUTPUT_DAC_ID": run.output_dac_id,
            "OUTPUT_DAC_RECOGNIZED": "1" if run.output_dac_recognized else "0",
        },
    )  # unbounded: bounded only by the unit's own TimeoutStartSec=50s
    if rendered.returncode != 0 or os.path.getsize(tmp) == 0:
        run.log(
            "asound_render_failed",
            stage="source_template",
            source_template=run.asound_source_template,
            output_dac_id=run.output_dac_id,
            output_dac_card=_log_token(run.output_dac_card),
            preserved_existing=1,
        )
        return False
    if destination.is_file() and destination.read_bytes() == Path(tmp).read_bytes():
        return False
    # World-readable: the renderers run as their own users and resolve their
    # PCM names here.
    os.chmod(tmp, 0o644)
    os.replace(tmp, destination)
    run.log(
        "asound_rendered",
        output_dac_id=run.output_dac_id,
        output_dac_card=run.output_dac_card,
        outputd_active_mode=int(run.outputd_active_mode),
        outputd_active_channels=_log_token(run.outputd_active_channels),
    )
    return True


def render_ring_conf_if_needed(run: Pass) -> None:
    """Render the shm-ring conf.d wire for the saved topology. An unrecognized
    DAC, or one with no declared latency floor, keeps the shipped conf.d.

    Restarts nothing: ALSA reads the conf.d at the next PCM open, and the
    coupling reconciler owns arming.
    """
    from jasper.route.ring_assets import ring_conf_wire_report  # lazy: --print-env skips it (ADR-0226)

    if not run.output_dac_recognized:
        run.log("ring_conf", result="skipped", reason="dac_unrecognized")
        return
    try:
        report = ring_conf_wire_report(
            profile_id=run.output_dac_id,
            conf_d=run.ring_conf_d,
            output_topology=run.output_topology_path,
            topology=run.saved_topology(),
        )
    # noqa reason: the conf.d render is best-effort — a failure leaves the
    # shipped wire in place and must not abort a hardware reconcile.
    except Exception as exc:  # noqa: BLE001
        run.log(
            "ring_conf",
            result="failed",
            output_dac_id=run.output_dac_id,
            detail=_log_token(f"{type(exc).__name__}: {exc}"),
        )
        return
    run.log(
        "ring_conf",
        result=report.get("result") or "unknown",
        output_dac_id=run.output_dac_id,
        period_frames=report.get("period_frames") or "none",
        previous_period_frames=report.get("previous_period_frames") or "none",
        sample_format=report.get("sample_format") or "none",
        ring_a_channels=report.get("ring_a_channels") or "none",
        ring_b_channels=report.get("ring_b_channels") or "none",
        ring_active_channels=report.get("ring_active_channels") or "none",
        topology=report.get("topology") or "none",
        reason=report.get("reason") or "none",
        ring_conf=_log_token(report.get("conf") or ""),
    )


def render_flat_cutover_if_needed(run: Pass) -> None:
    """Render the flat cutover startup graph for the saved topology.

    The graph is width-matched to that topology, and the web pages that change
    it run in jasper-web's sandbox, which cannot write /etc/camilladsp.
    Write-on-change; a failed render leaves the previous bytes.
    """
    # lazy: import cost: the --print-env path never reaches the YAML emitters
    # (ADR-0226).
    from jasper.output.topology import OutputTopologyError
    from jasper.active_speaker.graph.emit.flat import render_flat_cutover_configs

    try:
        result = render_flat_cutover_configs(
            config_dir=run.camilla_conf_dir, topology=run.saved_topology()
        )
    except (OutputTopologyError, OSError, ValueError) as exc:
        run.log(
            "flat_cutover",
            result="failed",
            detail=_log_token(f"{type(exc).__name__}: {exc}"),
        )
        return
    run.log(
        "flat_cutover",
        result="ok",
        changed="yes" if result.changed else "no",
        config_dir=run.camilla_conf_dir,
        topology=run.output_topology_path,
    )


def open_runtime_graph_attempt(run: Pass) -> None:
    """Stamp "this pass is working on THIS topology, unproved" before it acts.

    :func:`converge_runtime_graph` closes the stamp when it writes. Opened
    before the pass mutates anything, because EVERY later exit (an i2s apply
    error, a rejected outputd candidate, an OOM kill) also proved no graph, and
    jasper-camilla-topology-gate must see that.
    """
    topology = run.saved_topology()
    if topology is None:
        return
    # lazy: import cost — the stamp writers live beside the topology, and
    # the --print-env path returns before this point (ADR-0226).
    from jasper.output.topology_store import stamp_statefile_convergence  # lazy: --print-env skips topology imports

    stamp_statefile_convergence(run.camilla_statefile, topology, proved=False)


def converge_runtime_graph(run: Pass) -> bool:
    """Seed the proved boot statefile for the saved topology.

    Never mutates live CamillaDSP: web save/reset owns the immediate locked
    convergence, and coupling reconciliation the live route transitions.
    """
    # lazy: import cost: the --print-env path never reaches it (ADR-0226).
    from jasper.active_speaker.tune.apply.converge import converge_boot_statefile

    try:
        result = converge_boot_statefile(
            topology_path=run.output_topology_path,
            topology=run.saved_topology(),
            statefile_path=run.camilla_statefile,
            flat_config_path=os.path.join(
                run.camilla_conf_dir, "outputd-cutover.yml"
            ),
            write_statefile=True,
        )
    # noqa reason: a convergence that cannot decide fails the pass through its
    # own return, and the unproved stamp blocks CamillaDSP at boot.
    except Exception as exc:  # noqa: BLE001
        run.mark_degraded()
        run.log(
            "runtime_graph",
            result="failed",
            detail=_log_token(f"{type(exc).__name__}: {exc}"),
        )
        return False
    if not result.ok:
        run.log(
            "runtime_graph",
            result="failed",
            detail=_log_token(
                result.error or f"{result.decision.status}:{result.decision.reason}"
            ),
        )
        return False
    # jasper-recover leaves CamillaDSP stopped while a refusal stands. This proof ends
    # the refusal; the gate reads the stamps again at each start.
    topology_gate_state.state_path().unlink(missing_ok=True)
    run.log(
        "runtime_graph",
        result="ok",
        apply_mode="write-statefile",
        selected=result.decision.selected_config_path,
        detail=_log_token(
            f"{result.decision.status}:"
            f"{'wrote' if result.statefile_written else 'unchanged'}"
        ),
    )
    return True
