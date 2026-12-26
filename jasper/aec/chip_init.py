# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Silently restore and verify the volatile XVF3800 chip-AEC profile.

Production boot/reconcile samples the live native-reference queue, resolves
``SYS_DELAY = commissioned K - median(queue)``, applies the one fixed profile,
and verifies every chip write.  It never plays audio, resets the chip, searches
parameters, writes flash, or changes the commissioning artifact.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from jasper.chip_aec import health as chip_aec_health
from jasper.chip_aec import shipped as shipped_alignment
from jasper.output import classify as output_hardware
from jasper.platform.atomic_io import atomic_write_text
from jasper.output import dac as dac_registry

# The declaration outputd loads through `EnvironmentFile=`. Imported, never
# restated: an unreadable path leaves the ordering guard below fail-OPEN, so a
# drifted copy would silently disable it.
from jasper.platform.env_load import OUTPUTD_ENV_PATH
from jasper.chip_aec.alignment import (
    QUEUE_MAX_MEDIAN_DRIFT,
    AlignmentIdentity,
    identity_divergence,
    load_artifact,
    median_samples,
    queue_median_drift,
    queue_window_is_stable,
    required_queue_samples,
    runtime_sys_delay,
)
from jasper.platform.log_event import log_event
from jasper.mics import xvf3800
from jasper.platform.status_socket import OUTPUTD_STATUS_SOCKET, outputd_backend, read_status_socket
from jasper.platform.logging_setup import configure_logging
from jasper.platform.service_units import OUTPUTD_SERVICE

if TYPE_CHECKING:
    from jasper.platform.status_types import OutputdStatus

logger = logging.getLogger("jasper.aec_init")
# This run's `jasper.chip_aec.health` verdict, as shell assignments that
# jasper-aec-reconcile copies into /etc/jasper/jasper.env. The reconciler clears it
# before every restart and pairs absence with the exit status: a zero exit without a
# record is a fully applied alignment, a non-zero one is a fault.
ALIGNMENT_RECORD_PATH = "/run/jasper-aec-init/alignment"
OUTPUTD_ENV_STALE_EXIT = 3
OUTPUTD_UNIT = OUTPUTD_SERVICE
# Seconds for a queued outputd restart to land before this run refuses.
#
# The reconciler's activate_chip restarts this unit BLOCKING, so this wait spends
# jasper-aec-reconcile.service's TimeoutStartSec. Worst case inside aec-init:
#   _find_device            <= 10 s
#   this settle wait        <= 10 s + one SYSTEMCTL_QUERY_TIMEOUT_SEC overrun
#   collect_reference_queue <= 30 s
#   4 amixer calls          <= 4 s
# = <= 59 s, under this unit's own TimeoutStartSec; tests/test_aec_init.py pins it.
OUTPUTD_ENV_SETTLE_SEC = 10.0
# A timeout is treated as STALE, not as unknown: an unanswerable systemctl is not
# evidence that outputd is current.
SYSTEMCTL_QUERY_TIMEOUT_SEC = 5.0
AMIXER_TIMEOUT_SEC = 1.0
_MIXER_UNITY = re.compile(r"\[0\.00dB\].*\[on\]", re.IGNORECASE)
# How many mix periods outputd may have in flight to the chip-reference writer when
# STATUS is read: the one being written, plus the next one published before the
# writer dequeues it. The same at every mix period. A deeper backlog means the
# writer is losing ground on a rate-locked producer.
MAX_REFERENCE_PERIODS_IN_FLIGHT = 2
# outputd publishes raw per-write observations; every acceptance rule over them is
# here and in jasper/chip_aec/alignment.py.
RECENT_WRITES_KEY = "recent_writes"
QUEUE_POLL_INTERVAL_SEC = 0.25
# How long the reference queue has to hold still, however many readings that takes: a
# queue that walks steadily can hold a narrow spread across a short window and still
# be worthless to K, which is measured once and reused for months.
QUEUE_MIN_WINDOW_SEC = 2.0
# How far back the window reaches. It SLIDES, so one outlier write ages out instead
# of holding the spread, and with it the required reading count, up for the whole
# collection budget. It bounds the retained readings at the fleet's finest cadence:
# 375 writes/s x 8 s = 3000.
#
# It also caps how wide a spread a box can answer for: 375 readings at jts3's 46.9
# writes/s support a spread up to 109 frames against the 86 it measures, and 3000 at
# jts.local's 375 writes/s support 309 against 11.
QUEUE_WINDOW_MAX_SEC = 8.0
REFERENCE_WRITER_COUNTER_NAMES = (
    "open_error_count",
    "retry_count",
    "write_underrun_count",
    "write_xrun_count",
    "write_error_count",
    "write_recovery_count",
    "dropped_periods_due_to_full_queue",
    "dropped_periods_due_to_disconnected_writer",
    "dropped_periods_while_unavailable",
)


class ChipInitError(RuntimeError):
    pass


class ReferenceCountersMovedError(ChipInitError):
    """The reference writer's error counters advanced mid-window."""


class ChipProfileError(ChipInitError):
    pass


class OutputdEnvStale(ChipInitError):
    """The live outputd predates its own declaration, so STATUS is not current."""


class _SystemctlTimeout(RuntimeError):
    """`systemctl show` did not answer inside its own per-call budget."""


@dataclass(frozen=True)
class ReferenceWrite:
    """One completed chip-reference write, as outputd's writer saw it."""

    delay: int
    # Cumulative frames_written AFTER this write, so it is strictly increasing
    # across the ring and is the entry's identity.
    frames: int
    sequence: int | None
    age_ms: int


@dataclass(frozen=True)
class ReferenceSnapshot:

    counters: tuple[int, ...]
    writes: tuple[ReferenceWrite, ...]


def native_reference_pcm(card: str) -> str:
    return (
        f"{xvf3800.CHIP_AEC_REFERENCE_PCM_ACCESS}:CARD={card},"
        f"DEV={xvf3800.CHIP_AEC_REFERENCE_DEVICE_INDEX}"
    )


def _mapping(value: object, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ChipInitError(f"outputd STATUS missing {name}")
    return value


def _integer(value: object, name: str, *, positive: bool = False) -> int:
    if type(value) is not int or value < (1 if positive else 0):
        raise ChipInitError(f"outputd STATUS {name} is invalid")
    return value


def _reference_writes(writer: Mapping[str, Any]) -> tuple[ReferenceWrite, ...]:
    """The writer's recent per-write observations out of STATUS.

    A missing ring is an error: the single latest reading cannot replace it. An EMPTY
    ring is a writer that has just opened its PCM; the next read will have some.
    """

    entries = writer.get(RECENT_WRITES_KEY)
    if not isinstance(entries, list):
        raise ChipInitError(
            "outputd STATUS has no chip-ref sample ring — deploy an outputd "
            "that reports it before commissioning chip AEC"
        )
    writes: list[ReferenceWrite] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ChipInitError("outputd STATUS chip-ref sample ring is malformed")
        sequence = entry.get("reference_sequence")
        if sequence is not None and (type(sequence) is not int or sequence < 0):
            raise ChipInitError(
                "outputd STATUS chip-ref sample ring has an invalid reference_sequence"
            )
        writes.append(
            ReferenceWrite(
                _integer(
                    entry.get("snd_pcm_delay_frames"),
                    f"{RECENT_WRITES_KEY}.snd_pcm_delay_frames",
                ),
                _integer(
                    entry.get("frames_written"),
                    f"{RECENT_WRITES_KEY}.frames_written",
                    positive=True,
                ),
                sequence,
                _integer(entry.get("age_ms"), f"{RECENT_WRITES_KEY}.age_ms"),
            )
        )
    if any(
        later.frames <= earlier.frames
        for earlier, later in zip(writes, writes[1:], strict=False)
    ):
        raise ChipInitError("outputd STATUS chip-ref sample ring is not in write order")
    return tuple(writes)


def validate_reference_status(
    status: OutputdStatus, *, expected_pcm: str
) -> ReferenceSnapshot:
    if outputd_backend(status).state != "alsa":
        raise ChipInitError("outputd ALSA backend is not active")
    refs = _mapping(status.get("reference_outputs"), "reference_outputs")
    expected = {
        "speaker_reference_source": "outputd_final_electrical",
        "speaker_reference_is_fallback": False,
        "speaker_reference_channels": xvf3800.CHIP_AEC_REFERENCE_CHANNELS,
        "chip_ref_pcm": expected_pcm,
        "chip_ref_sample_rate": xvf3800.CHIP_AEC_REFERENCE_SAMPLE_RATE_HZ,
        "chip_ref_period_frames": xvf3800.CHIP_AEC_REFERENCE_PERIOD_FRAMES,
        "chip_ref_buffer_frames": xvf3800.CHIP_AEC_REFERENCE_BUFFER_FRAMES,
        "chip_ref_transform": xvf3800.CHIP_AEC_REFERENCE_TRANSFORM,
    }
    for name, wanted in expected.items():
        if refs.get(name) != wanted:
            raise ChipInitError(
                f"outputd reference {name}={refs.get(name)!r}; expected {wanted!r}"
            )
    writer = _mapping(refs.get("chip_ref_writer"), "chip_ref_writer")
    if (
        writer.get("desired") is not True
        or writer.get("active") is not True
        or writer.get("status") != "active"
    ):
        raise ChipInitError("native chip-reference writer is not current and active")
    lag = _integer(writer.get("reference_sequence_lag"), "reference_sequence_lag")
    if lag > MAX_REFERENCE_PERIODS_IN_FLIGHT:
        raise ChipInitError(
            f"native chip-reference writer is {lag} mix periods behind outputd"
        )
    for name in ("snd_pcm_delay_sample_age_ms", "last_write_age_ms"):
        if _integer(writer.get(name), name) > 250:
            raise ChipInitError(f"native chip-reference writer {name} is stale")
    return ReferenceSnapshot(
        tuple(
            _integer(writer.get(name), name)
            for name in REFERENCE_WRITER_COUNTER_NAMES
        ),
        _reference_writes(writer),
    )


def _log_ordering_probe_anomaly(
    outcome: str, *, returncode: int, value: str
) -> None:
    """WARN that the ordering guard is inert. Without this it fails silent: it returns
    "not stale", and nothing says the check did not run. A unit that never started
    this boot is a legitimate quiet case and does not land here.
    """

    log_event(
        logger,
        "chip_aec_init.ordering_probe",
        outcome=outcome,
        unit=OUTPUTD_UNIT,
        returncode=returncode,
        # Truncated: systemctl's stderr/stdout is not a trusted length.
        value=value[:120],
        action="ordering guard is inert; inspect systemctl and jasper-outputd",
        level=logging.WARNING,
    )


def outputd_main_start_realtime(
    *, env: Mapping[str, str] | None = None
) -> float | None:
    """The epoch instant outputd's main process started, or None if unknown.

    ``ExecMainStartTimestamp`` is CLOCK_REALTIME, so the caller can compare it with a
    file mtime. ``--timestamp=unix`` (systemd 247+) renders it as ``@<seconds>``
    instead of a locale-formatted string.

    None leaves the guard inert. Quiet: the unit never started this boot (systemd
    prints an EMPTY value; probed on jts3/jts4, systemd 257), or there is no
    ``systemctl`` binary. WARN-logged: a non-zero exit, an unparseable value, or any
    other ``OSError``.

    A timeout fails closed because the flag is known to be supported. A non-zero exit
    is the unsupported-flag class and fails open: failing closed would park every
    speaker on an older systemd.

    None does NOT mean "outputd is stopped": systemd RETAINS this timestamp after a
    unit stops, so a stopped outputd with a newer declaration reads as stale.

    Raises:
        _SystemctlTimeout: the query did not answer inside its own budget.
    """

    source = os.environ if env is None else env
    systemctl = source.get("JASPER_SYSTEMCTL") or "systemctl"
    try:
        result = subprocess.run(
            [
                systemctl,
                "show",
                "--timestamp=unix",
                "-p",
                "ExecMainStartTimestamp",
                "--value",
                OUTPUTD_UNIT,
            ],
            capture_output=True,
            text=True,
            timeout=SYSTEMCTL_QUERY_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired as exc:
        raise _SystemctlTimeout(str(exc)) from exc
    except FileNotFoundError:
        # Not a systemd host (tests, dev shells).
        return None
    except OSError as exc:
        # systemctl IS present but exec failed (EACCES, ENOEXEC, EAGAIN, ENOMEM).
        _log_ordering_probe_anomaly(
            "systemctl_oserror", returncode=-1, value=str(exc)
        )
        return None
    raw = result.stdout.strip()
    if result.returncode:
        _log_ordering_probe_anomaly(
            "systemctl_failed", returncode=result.returncode, value=raw
        )
        return None
    if not raw:
        # Never started this boot.
        return None
    digits = raw.removeprefix("@")
    if not digits.isdigit():
        _log_ordering_probe_anomaly("unparseable", returncode=0, value=raw)
        return None
    return float(digits)


def outputd_env_staleness(env: Mapping[str, str] | None = None) -> str:
    """Why the live outputd predates its declaration, or "" when it does not.

    Compares two CLOCK_REALTIME INSTANTS, the env file's mtime and outputd's recorded
    start: both move together under an NTP step. A realtime age against a monotonic
    one would flip, and forward steps are routine on an RTC-less Pi at boot (ADR-0169).

    An env at most as old as the start fails closed. systemd reads
    ``EnvironmentFile=`` just BEFORE forking the main process, so a write that ties
    the fork instant was not loaded. ``--timestamp=unix`` truncates to whole seconds,
    which can only over-report staleness (a bounded false defer).

    Residual: a BACKWARD clock step that lands between the two stamps and exceeds
    their separation inverts their order. No unit ordering can close it, because both
    stamps are written by other processes.
    """

    source = os.environ if env is None else env
    path = source.get("JASPER_OUTPUTD_ENV_FILE") or OUTPUTD_ENV_PATH
    try:
        env_mtime = os.stat(path).st_mtime
    except OSError:
        # No declaration on this box, so there is nothing to be stale against.
        return ""
    try:
        started = outputd_main_start_realtime(env=source)
    except _SystemctlTimeout:
        return (
            f"systemctl show {OUTPUTD_UNIT} did not answer within "
            f"{SYSTEMCTL_QUERY_TIMEOUT_SEC:.0f}s, so the output declaration "
            "outputd is running cannot be confirmed"
        )
    if started is None:
        return ""
    if env_mtime < started:
        return ""
    return (
        f"{OUTPUTD_UNIT} started {env_mtime - started:.1f}s before {path} was "
        "written, so it has not loaded the current output declaration"
    )


def require_outputd_env_loaded(
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = OUTPUTD_ENV_SETTLE_SEC,
    interval: float = 0.5,
) -> None:
    """Refuse to certify outputd STATUS that predates outputd's own declaration.

    jasper-audio-hardware-reconcile writes ``outputd.env`` and then kicks
    jasper-outputd and jasper-aec-reconcile as two SEPARATE ``--no-block`` systemd
    transactions, and udev starts the reconciler in one of its own.
    ``After=jasper-outputd.service`` only orders jobs that share one transaction, so
    the outputd that answers STATUS may still be the old process, with the PREVIOUS
    geometry and final-edge format (ADR-0169).

    Waits ``timeout`` for the queued restart to land, then fails. The deadline is
    checked after a poll, so the worst case adds one ``SYSTEMCTL_QUERY_TIMEOUT_SEC``.
    """

    deadline = time.monotonic() + timeout
    while True:
        reason = outputd_env_staleness(env)
        if not reason:
            return
        if time.monotonic() >= deadline:
            raise OutputdEnvStale(reason)
        time.sleep(interval)


def _merge_writes(
    window: list[tuple[float, ReferenceWrite]],
    writes: Sequence[ReferenceWrite],
    now: float,
    floor: float,
) -> list[tuple[float, ReferenceWrite]]:
    """Fold one read's ring into the sliding window and drop what aged out.

    Each observation is placed on the local monotonic clock from the age STATUS
    reported for it.

    ``floor`` is the instant the window may reach back to. The ring is HISTORY: after a
    seam (a moved error counter, a restarted writer) the next read hands back the same
    pre-seam observations.

    A ring whose newest write is older than the window's means the cumulative frame
    counter went backwards: outputd restarted, and no median spans two processes.
    """

    if writes and window and writes[-1].frames < window[-1][1].frames:
        raise ChipInitError("chip-reference writer did not progress cleanly")
    merged = list(window)
    for write in writes:
        # The rings of two reads overlap by design.
        if merged and write.frames <= merged[-1][1].frames:
            continue
        merged.append((now - write.age_ms / 1_000, write))
    horizon = max(now - QUEUE_WINDOW_MAX_SEC, floor)
    return [item for item in merged if item[0] >= horizon]


def collect_reference_queue(
    expected_pcm: str,
    *,
    socket_path: str = OUTPUTD_STATUS_SOCKET,
    interval: float = QUEUE_POLL_INTERVAL_SEC,
    timeout: float = 30.0,
) -> tuple[OutputdStatus, tuple[int, ...]]:
    """Collect a run of per-write queue readings precise enough to carry K.

    outputd records ``snd_pcm_delay`` once per completed chip-reference write (47-375
    times a second, depending on the mix cadence) and publishes the recent ones as a
    ring, so the window holds the WRITER's observations, not this loop's polls.

    The window is accepted once it has spanned `QUEUE_MIN_WINDOW_SEC` AND
    `queue_window_is_stable` holds. `runtime_sys_delay` re-validates with that same
    rule, so boot cannot reject the window commissioning accepted.

    A queue that will not settle fails inside the budget and logs its own numbers.
    """

    # Both consumers of a live STATUS, this oneshot and jasper-aec-commission, come
    # through here. Before the poll, so a stale verdict propagates as itself instead of
    # being folded into last_error.
    require_outputd_env_loaded()

    deadline = time.monotonic() + timeout
    window: list[tuple[float, ReferenceWrite]] = []
    # The counter baseline and the instant it was taken; that instant is the window's
    # floor. The error counters are cumulative, so a seam before the baseline is
    # invisible. With this floor, every retained reading lies between two instants at
    # which the counters were observed equal.
    baseline: tuple[tuple[int, ...], float] | None = None
    status_reads = 0
    last_error = "no STATUS response"
    last_error_cls: type[ChipInitError] = ChipInitError
    while time.monotonic() < deadline:
        try:
            status = cast("OutputdStatus", read_status_socket(socket_path))
            # Sampled AFTER the read: outputd's state server sleeps up to its accept
            # poll BEFORE it takes the snapshot, so sampling first would carry that
            # wait into the placement and move the floor EARLIER, the loosening
            # direction.
            now = time.monotonic()
            status_reads += 1
            snapshot = validate_reference_status(status, expected_pcm=expected_pcm)
            if baseline is None:
                baseline = (snapshot.counters, now)
                window = []
            elif snapshot.counters != baseline[0]:
                raise ReferenceCountersMovedError(
                    "chip-reference writer error counters moved"
                )
            window = _merge_writes(window, snapshot.writes, now, baseline[1])
        except (OSError, ValueError, ChipInitError) as exc:
            # An xrun, a reopen or a restart splits the readings into different
            # pipeline states. A fresh baseline carries the floor past the seam, or the
            # next read's ring would hand the discarded observations straight back.
            window = []
            baseline = None
            last_error = str(exc)
            last_error_cls = type(exc) if isinstance(exc, ChipInitError) else ChipInitError
        else:
            delays = tuple(item.delay for _at, item in window)
            held = _window_span(window)
            if held >= QUEUE_MIN_WINDOW_SEC and queue_window_is_stable(delays):
                _log_reference_queue(
                    "stable",
                    delays=delays,
                    held=held,
                    status_reads=status_reads,
                    interval=interval,
                )
                return status, delays
            last_error = _queue_shortfall(delays, held)
            last_error_cls = ChipInitError
        time.sleep(interval)
    _log_reference_queue(
        "unstable",
        delays=tuple(item.delay for _at, item in window),
        held=_window_span(window),
        status_reads=status_reads,
        interval=interval,
        # An outputd with no ring and a writer that never went active both log all
        # zeros; only the reason tells them apart.
        reason=last_error,
        level=logging.WARNING,
    )
    raise last_error_cls(f"native chip-reference writer not ready: {last_error}")


def _window_span(window: Sequence[tuple[float, ReferenceWrite]]) -> float:
    """Seconds between the oldest and newest retained readings."""

    if not window:
        return 0.0
    instants = [at for at, _write in window]
    return max(instants) - min(instants)


def _log_reference_queue(
    outcome: str,
    *,
    delays: Sequence[int],
    held: float,
    status_reads: int,
    interval: float,
    reason: str = "",
    level: int = logging.INFO,
) -> None:
    """Journal the window one collection closed on, a refused one included: the STATUS
    read count and poll interval separate "the queue would not hold still" from "the
    reader could not sample it"."""

    spread = max(delays) - min(delays) if delays else 0
    fields: dict[str, Any] = {
        "outcome": outcome,
        "samples": len(delays),
        "spread": spread,
        "required": required_queue_samples(spread) if delays else 0,
        "median": median_samples(delays) if delays else 0,
        "median_drift": queue_median_drift(delays),
        "held_sec": round(held, 2),
        "status_reads": status_reads,
        "poll_interval_ms": round(interval * 1_000, 1),
    }
    if reason:
        fields["reason"] = reason
    log_event(logger, "chip_aec_init.reference_queue", level=level, **fields)


def _queue_shortfall(delays: Sequence[int], held: float) -> str:
    if not delays:
        return "chip-reference writer has published no queue readings yet"
    spread = max(delays) - min(delays)
    required = required_queue_samples(spread)
    # The readings the window can ever hold are this box's write rate times the
    # retention horizon. Past that ceiling, a plain reading shortfall would send an
    # operator looking for a longer budget that can never close it.
    reachable = len(delays) / held * QUEUE_WINDOW_MAX_SEC if held > 0 else 0.0
    if reachable and required > reachable:
        return (
            f"chip-reference queue spread {spread} needs {required} readings, "
            f"more than the {reachable:.0f} this cadence produces inside the "
            f"{QUEUE_WINDOW_MAX_SEC:g}s retention window; the queue is wider "
            "than this output cadence can carry K at"
        )
    return (
        f"chip-reference queue spread {spread} needs "
        f"{required} readings over "
        f"{QUEUE_MIN_WINDOW_SEC:g}s with its halves within "
        f"{QUEUE_MAX_MEDIAN_DRIFT} frames; held {len(delays)} over "
        f"{held:.1f}s with halves {queue_median_drift(delays)} apart"
    )


def _chip_text(dev, name: str) -> str:
    values = dev.read(name)
    text = "".join(str(value) for value in values).replace("\x00", "").strip()
    if not text:
        raise ChipInitError(f"XVF {name} is empty")
    return text


def xvf_factory_serial(dev) -> str:
    try:
        serial = dev.factory_serial()
    except Exception as exc:  # noqa: BLE001 - normalize the host-wrapper failure
        raise ChipInitError(f"XVF factory identity is unavailable: {exc}") from exc
    if not isinstance(serial, str) or not serial.strip():
        raise ChipInitError("XVF factory identity is unavailable")
    return serial.strip()


def output_hardware_key(
    source: Mapping[str, str],
    state: output_hardware.OutputHardwareState | None = None,
) -> str:
    output_id = source.get("JASPER_AUDIO_DAC_ID", "").strip()
    profile = dac_registry.by_id(output_id)
    snapshot = (
        output_hardware.load_state(
            source.get("JASPER_OUTPUT_HARDWARE_STATE_PATH") or None
        )
        if state is None
        else state
    )
    if profile is None:
        raise ChipInitError("output profile identity is unknown")
    if snapshot is None:
        raise ChipInitError("output hardware identity is unavailable")
    if snapshot.status != "ready" or snapshot.profile_id != output_id:
        raise ChipInitError("output hardware identity does not match the active profile")
    if not snapshot.selected_card_id:
        raise ChipInitError("output hardware card identity is unavailable")
    if profile.connection == "i2s":
        return f"i2s:{output_id}:{snapshot.selected_card_id}"

    selected = tuple(
        child
        for child in snapshot.child_devices
        if child.card_id == snapshot.selected_card_id
    )
    if len(selected) != 1 or not selected[0].serial:
        raise ChipInitError("USB output factory identity is unavailable")
    return f"usb-serial:{selected[0].serial}"


def build_identity(
    dev,
    plan: xvf3800.ChipBeamPlan,
    status: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    output_state: output_hardware.OutputHardwareState | None = None,
) -> AlignmentIdentity:
    source = os.environ if env is None else env
    dac = _mapping(status.get("dac"), "dac")
    sink = status.get("sink_mode")
    pcm = dac.get("pcm")
    if not isinstance(sink, str) or not isinstance(pcm, str):
        raise ChipInitError("outputd output identity is incomplete")
    # Never substitute a default here: a guess would certify an artifact against an
    # edge nobody verified, and re-running the commissioner would not fix it either.
    output_format = dac.get("format")
    if not isinstance(output_format, str) or not output_format.strip():
        raise ChipInitError(
            "outputd STATUS has no dac.format — deploy an outputd that reports "
            "the final-edge format before commissioning chip AEC"
        )
    try:
        return AlignmentIdentity(
            xvf_variant=source.get("JASPER_XVF_VARIANT", ""),
            xvf_serial=xvf_factory_serial(dev),
            xvf_firmware=_chip_text(dev, "BLD_REPO_HASH"),
            beam_plan=plan.plan_id,
            fixed_profile=xvf3800.chip_aec_fixed_profile_fingerprint(plan),
            output_id=dac_registry.output_identity_id(
                source.get("JASPER_AUDIO_DAC_ID", "")
            ),
            output_hardware_key=output_hardware_key(source, output_state),
            output_pcm=f"{sink}:{pcm}",
            output_format=output_format,
            output_rate=_integer(dac.get("sample_rate"), "dac.sample_rate", positive=True),
            # outputd treats an unset or blank active width as two channels.
            output_channels=int(
                source.get("JASPER_OUTPUTD_ACTIVE_CHANNELS", "").strip() or "2"
            ),
            output_period=_integer(dac.get("period_frames"), "dac.period_frames", positive=True),
            output_buffer=_integer(dac.get("buffer_frames"), "dac.buffer_frames", positive=True),
        )
    except (TypeError, ValueError) as exc:
        raise ChipInitError(f"live alignment identity is invalid: {exc}") from exc


def _matches(expected: Sequence[int | float], actual: object) -> bool:
    if not isinstance(actual, Sequence) or isinstance(actual, str | bytes):
        actual = (actual,)
    return len(expected) == len(actual) and all(
        abs(float(want) - float(got)) <= (1e-4 if isinstance(want, float) else 0)
        for want, got in zip(expected, actual, strict=True)
    )


def write_required(dev, name: str, values: list[int | float]) -> None:
    try:
        dev.write(name, values)
        actual = dev.read(name)
    except Exception as exc:  # noqa: BLE001
        raise ChipProfileError(f"{name}={values} failed: {exc}") from exc
    if not _matches(values, actual):
        raise ChipProfileError(f"{name} readback mismatch: {actual!r}")


def set_uac_unity(card: str) -> None:
    for control in ("PCM,0", "PCM,1"):
        try:
            result = subprocess.run(
                ["amixer", "-c", card, "sset", control, "60", "unmute"],
                capture_output=True, text=True, timeout=AMIXER_TIMEOUT_SEC,
            )
            readback = subprocess.run(
                ["amixer", "-c", card, "sget", control],
                capture_output=True, text=True, timeout=AMIXER_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired as exc:
            raise ChipProfileError(f"{control}: {exc}") from exc
        lines = [
            line
            for line in readback.stdout.splitlines()
            if "Playback " in line and "[" in line
        ]
        if result.returncode or readback.returncode or not lines or any(
            _MIXER_UNITY.search(line) is None for line in lines
        ):
            raise ChipProfileError(f"{control} did not verify at 0 dB/unmuted")


def apply_profile(
    dev,
    plan: xvf3800.ChipBeamPlan,
    sys_delay: int,
    *,
    card: str,
    arm: bool = True,
) -> None:
    profile = xvf3800.chip_aec_profile_commands(plan, sys_delay=sys_delay)
    if profile[0] != ("SHF_BYPASS", [1]) or profile[-1] != ("SHF_BYPASS", [0]):
        raise ChipProfileError("canonical profile is not SHF-bracketed")
    for name, values in profile[:-1]:
        write_required(dev, name, values)
    set_uac_unity(card)
    if arm:
        write_required(dev, *profile[-1])


def _safe_bypass(dev) -> None:
    try:
        write_required(dev, "SHF_BYPASS", [1])
    except ChipProfileError:
        pass


def _find_device(xvf_host):
    for _ in range(10):
        device = xvf_host.find()
        if device is not None:
            return device
        time.sleep(1)
    raise ChipInitError("XVF3800 did not enumerate")


def shipped_class_alignment(
    dev, plan: xvf3800.ChipBeamPlan, status: Mapping[str, Any]
) -> shipped_alignment.ShippedAlignment:
    """The alignment shipped for this box's hardware class. Raises ChipInitError naming
    the nearest row and the class fields it disagrees on.
    """

    live = build_identity(dev, plan, status)
    entry = shipped_alignment.for_identity(live)
    if entry is not None:
        return entry
    nearest, changed = min(
        ((row, row.divergence(live)) for row in shipped_alignment.REGISTRY),
        key=lambda pair: len(pair[1]),
    )
    raise ChipInitError(
        f"nearest shipped class {nearest.label} differs in " + ", ".join(changed)
    )


@dataclass(frozen=True)
class BankedAlignment:
    """The K one run resolved, and what it says about its source.

    ``commissioned_sys_delay`` is the delay banked alongside K, by this unit's own
    artifact or by the row shipped for its hardware class; it is only journalled.
    ``sys_delay`` is what the live reference queue resolves K to, and is what the chip
    is written with; it is not bounded against the commissioned one (ADR-0223).

    ``k_samples`` is None when nothing banked or shipped resolves on this box: the
    chip then runs on ``CHIP_AEC_SYS_DELAY_DEFAULT`` and ``default_reason`` says why
    (ADR-0450). ``shipped_label`` names the hardware-class row; ``identity_diff`` is
    what the unit's own commissioned identity disagrees with live.
    """

    k_samples: int | None
    commissioned_sys_delay: int | None
    sys_delay: int
    queue: tuple[int, ...]
    shipped_label: str
    identity_diff: tuple[str, ...]
    default_reason: str = ""


def _default_alignment(reason: str) -> BankedAlignment:
    return BankedAlignment(
        None, None, xvf3800.CHIP_AEC_SYS_DELAY_DEFAULT, (), "", (), reason
    )


def resolve_banked_alignment(
    dev, plan: xvf3800.ChipBeamPlan, *, card: str
) -> BankedAlignment:
    """Resolve the SYS_DELAY this run applies.

    Per-unit banked K, else the row shipped for the hardware class, each against the
    live native-reference queue; else ``CHIP_AEC_SYS_DELAY_DEFAULT``. An unproven delay
    is applied and disclosed, never parked (ADR-0101, ADR-0450). A per-unit K that will
    not resolve is a fault, not a default: something it was measured against broke.
    """

    shipped_label = ""
    changed: tuple[str, ...] = ()
    commissioned_identity: AlignmentIdentity | None = None
    absent: str | None = None
    try:
        artifact = load_artifact()
        k_samples = artifact.k_samples
        commissioned_sys_delay = artifact.sys_delay
        commissioned_identity = artifact.identity
    except (OSError, ValueError) as exc:
        # Matching the shipped table needs the live identity from STATUS, but an EMPTY
        # table can match nothing, so don't spend the queue budget.
        if not shipped_alignment.REGISTRY:
            return _default_alignment(str(exc))
        absent = str(exc)
    try:
        status, queue = collect_reference_queue(native_reference_pcm(card))
    except ChipInitError as exc:
        if absent is None or isinstance(exc, OutputdEnvStale):
            raise
        return _default_alignment(f"{absent}; {exc}")
    if absent is not None:
        try:
            shipped = shipped_class_alignment(dev, plan, status)
        except ChipInitError as exc:
            return _default_alignment(f"{absent}; {exc}")
        k_samples = shipped.k_samples
        commissioned_sys_delay = shipped.sys_delay
        shipped_label = shipped.label
    elif commissioned_identity is not None:
        changed = identity_divergence(
            commissioned_identity, build_identity(dev, plan, status)
        )
    try:
        delay = runtime_sys_delay(k_samples, queue)
    except ValueError as exc:
        if absent is not None:
            return _default_alignment(f"{absent}; {exc}")
        raise ChipInitError(str(exc)) from exc
    return BankedAlignment(
        k_samples, commissioned_sys_delay, delay, queue, shipped_label, changed
    )


def publish_alignment_record(
    health: chip_aec_health.AlignmentHealth | None,
) -> None:
    """Publish this run's verdict for jasper-aec-reconcile, or clear it.

    Best-effort: on a disclosed pass the box is already hearing, so a failed ``/run``
    write must not turn a disclosure back into a park.
    """

    path = os.environ.get("JASPER_AEC_ALIGNMENT_RECORD_FILE") or ALIGNMENT_RECORD_PATH
    try:
        if health is None:
            Path(path).unlink(missing_ok=True)
        else:
            atomic_write_text(path, health.to_shell())
    except OSError as exc:
        log_event(
            logger,
            "chip_aec_init.alignment_record_unpublished",
            path=path,
            reason=str(exc),
            level=logging.WARNING,
        )


def main() -> int:
    configure_logging()
    dev = None
    record: chip_aec_health.AlignmentHealth | None = None
    try:
        from jasper.xvf import xvf_host

        dev = _find_device(xvf_host)
        card = xvf3800.alsa_card_name()
        plan = xvf3800.chip_beam_plan_from_env(os.environ)
        if plan is None:
            raise ChipInitError(
                "detected XVF has no validated production beam plan"
            )
        banked = resolve_banked_alignment(dev, plan, card=card)
        apply_profile(dev, plan, banked.sys_delay, card=card)
        if banked.k_samples is None:
            record = chip_aec_health.alignment_health(
                chip_aec_health.COMMISSION_REQUIRED
            )
        else:
            record = chip_aec_health.alignment_health(
                chip_aec_health.APPLIED,
                shipped_label=banked.shipped_label,
                identity_diff=banked.identity_diff,
            )
        disclosure = (
            "" if record.status == chip_aec_health.STATUS_READY
            else banked.default_reason or record.reason
        )
        queue_fields = {
            "queue_median": median_samples(banked.queue),
            "queue_spread": max(banked.queue) - min(banked.queue),
            "queue_samples": len(banked.queue),
        } if banked.queue else {}
        log_event(
            logger,
            "chip_aec_init.result",
            level=logging.WARNING if disclosure else logging.INFO,
            fields={
                "outcome": record.status,
                "sys_delay": banked.sys_delay,
                "commissioned_sys_delay": banked.commissioned_sys_delay,
                "k_samples": banked.k_samples,
                **queue_fields,
                **({"reason": disclosure} if disclosure else {}),
                **({"action": "run jasper-aec-commission"} if banked.k_samples is None else {}),
            },
        )
        return 0
    except OutputdEnvStale as exc:
        # Nothing is broken: the output declaration just has not reached the running
        # daemon yet. A separate exit code, so the reconciler and /state name the
        # ordering problem instead of sending a household at the commissioner.
        record = chip_aec_health.alignment_health(
            chip_aec_health.OUTPUTD_ENV_STALE
        )
        if dev is not None:
            _safe_bypass(dev)
        log_event(
            logger, "chip_aec_init.result", outcome="deferred",
            reason=str(exc),
            action=f"wait for {OUTPUTD_UNIT} to restart, then run jasper-aec-reconcile",
            level=logging.ERROR,
        )
        return OUTPUTD_ENV_STALE_EXIT
    except Exception as exc:  # noqa: BLE001
        record = chip_aec_health.alignment_health(
            chip_aec_health.REAPPLY_FAILED
        )
        if dev is not None:
            _safe_bypass(dev)
        log_event(
            logger, "chip_aec_init.result", outcome="failed", reason=str(exc),
            action="inspect jasper-aec-init and outputd", level=logging.ERROR,
        )
        return 1
    finally:
        publish_alignment_record(record)
        if dev is not None:
            try:
                if hasattr(dev, "close"):
                    dev.close()
                else:
                    dev.dev.close()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    sys.exit(main())
