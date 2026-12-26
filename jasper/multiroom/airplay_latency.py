# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Bonded-leader AirPlay latency-fit assessment for ``/rooms.json`` and the doctor.

Observability only: it never touches the offset derivation or any audio path.
AP2 latency is sender-authored, so a bonded leader whose pipeline plus
``buffer_ms`` exceeds the sender's budget plays with bounded lip-sync lag.
The journal is read only while this speaker is an active bonded leader.
See ADR-0118 and ADR-0205.
"""
from __future__ import annotations

import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from jasper.grouping import config
from jasper.grouping.config import GroupingConfig


# shairport logs the line _NOTIFIED_RE matches only when the negotiated value differs
# from this default (rtp.c's `!= 77175` gate), so ABSENCE of a match reliably means the
# default budget was used.
AP2_DEFAULT_NOTIFIED_FRAMES = 77175
# Fixed term shairport adds inside the PTP anchor, where the backend latency offset
# also lives: rtp.c's ap2_realttime_stream_latency_fudge_factor. 77175 + 11025 = 88200 =
# exactly 2.000 s at 44100 Hz.
SHAIRPORT_FIXED_ADD_FRAMES = 11025
# AP2 RTP audio frame clock.
AIRPLAY_FRAME_RATE_HZ = 44100
# The solo speaker's downstream delay above the AP2 anchor baseline (source lane + Ring A
# + CamillaDSP + Ring B + outputd), as a round-number WORST CASE: the per-box offset on
# the shipped config (chunksize = target_level = 128) is only ~0.044 s. The bound takes
# the last-tier defaults of deploy/bin/jasper-apply-airplay-mode at chunksize=1024,
# target_level=4096: (1100 + 512 + 4096 + 128 + 3072) / 48000 = 0.185583 s. High on purpose: a
# bound below the true worst case would silently pass a leader that is actually tight.
# Re-check it if those buffer defaults change.
PIPELINE_FIXED_DELAY_SEC = 0.19
# shairport's own desired output backend buffer
# (audio_backend_buffer_desired_length_in_seconds in deploy/shairport-sync.conf.template)
# sits ALONGSIDE the offset inside the AP2 budget: shairport DROPS the whole latency
# offset when budget < |offset| + this buffer (rtp.c, rtp_ap2_control_receiver:
# net_latency<=0 → "too short").
SHAIRPORT_BACKEND_BUFFER_SEC = 0.045

# Float slack so an exactly-fits budget is not reported as tight.
_FIT_EPSILON_SEC = 1e-6

# Covers the most recent AirPlay session without scanning the whole journal.
_JOURNAL_LOOKBACK = "-30min"
# The read returns tiny server-side-filtered output (-g); this bounds the worst-case
# cold-window page stall.
_JOURNAL_TIMEOUT_SEC = 2

_NOTIFIED_RE = re.compile(r"Stream-specified latency is (\d+) frames")


@dataclass(frozen=True)
class BondedAirplayLatencyFit:
    """Result of :func:`assess_fit`. All times in seconds."""

    buffer_ms: int
    negotiated_frames: int
    budget_source: str  # "journal" (a Notified-latency line) | "default"
    budget_sec: float  # AP2 latency budget the sender authored
    need_sec: float  # downstream delay + buffer_ms the offset must hide
    tight: bool  # budget cannot fit need + shairport's backend buffer
    # shairport DROPS the whole offset when tight, so the realized lip-sync lag is
    # need_sec, not the shortfall.
    residual_lag_sec: float

    def to_dict(self) -> dict[str, object]:
        return {
            "buffer_ms": self.buffer_ms,
            "negotiated_frames": self.negotiated_frames,
            "budget_source": self.budget_source,
            "budget_sec": round(self.budget_sec, 6),
            "need_sec": round(self.need_sec, 6),
            "tight": self.tight,
            "residual_lag_sec": round(self.residual_lag_sec, 6),
        }


def assess_fit(buffer_ms: int, notified_frames: int | None) -> BondedAirplayLatencyFit:
    """Does the bonded-leader downstream delay fit the AP2 budget? PURE.

    ``notified_frames`` is the sender-notified latency in frames, or None (see
    ``AP2_DEFAULT_NOTIFIED_FRAMES``). A non-positive value is treated as absent: never
    assume a smaller budget than the default from a garbage reading.
    """
    if notified_frames is None or notified_frames <= 0:
        frames = AP2_DEFAULT_NOTIFIED_FRAMES
        source = "default"
    else:
        frames = notified_frames
        source = "journal"

    budget_sec = (frames + SHAIRPORT_FIXED_ADD_FRAMES) / AIRPLAY_FRAME_RATE_HZ
    need_sec = PIPELINE_FIXED_DELAY_SEC + max(0, buffer_ms) / 1000.0
    tight = (need_sec + SHAIRPORT_BACKEND_BUFFER_SEC) - budget_sec > _FIT_EPSILON_SEC
    return BondedAirplayLatencyFit(
        buffer_ms=buffer_ms,
        negotiated_frames=frames,
        budget_source=source,
        budget_sec=budget_sec,
        need_sec=need_sec,
        tight=tight,
        residual_lag_sec=need_sec if tight else 0.0,
    )


def _default_journal_run(unit: str, lookback: str) -> subprocess.CompletedProcess:
    # `-g` filters server-side so the read stays cheap even over a 30-min window.
    return subprocess.run(
        [
            "journalctl",
            "-u",
            unit,
            "--since",
            lookback,
            "--no-pager",
            "-o",
            "cat",
            "-g",
            "Stream-specified latency is",
        ],
        capture_output=True,
        text=True,
        timeout=_JOURNAL_TIMEOUT_SEC,
        check=False,
    )


def read_notified_frames(
    *,
    unit: str = "shairport-sync",
    lookback: str = _JOURNAL_LOOKBACK,
    runner: Callable[[str, str], subprocess.CompletedProcess] | None = None,
) -> int | None:
    """Most-recent sender-notified AP2 latency (frames) from shairport's journal within
    ``lookback``, or None when no such line exists.

    None means the default ~2.0 s budget (see ``AP2_DEFAULT_NOTIFIED_FRAMES``). Any
    error also resolves to None, so the caller assumes the comfortable budget rather
    than a false warning.
    """
    run = runner or _default_journal_run
    try:
        proc = run(unit, lookback)
    except (OSError, subprocess.SubprocessError):
        return None
    frames: int | None = None
    for match in _NOTIFIED_RE.finditer(proc.stdout or ""):
        try:
            frames = int(match.group(1))
        except ValueError:
            continue
    return frames


# The negotiated budget changes only per AirPlay session, while the page re-polls
# /rooms.json every 7 s; without a cache an active bonded leader would spawn a
# `journalctl` over a verbose 30-min journal on every poll, during playback on a 1 GB
# Pi. The fail-soft None is cached too. Not keyed on bond identity: the worst case is a
# safe-direction value for <=30 s after an unbond and rebond.
_NOTIFIED_FRAMES_TTL_SEC = 30.0
_notified_frames_cache: tuple[float, int | None] | None = None
_notified_frames_lock = threading.Lock()


def cached_notified_frames(
    *,
    now: Callable[[], float] = time.monotonic,
    reader: Callable[[], int | None] = read_notified_frames,
) -> int | None:
    """:func:`read_notified_frames` behind a per-process TTL cache (monotonic clock).

    The reader runs OUTSIDE the lock so a slow journalctl cannot serialize concurrent
    requests; a double read on a cold window is harmless."""
    global _notified_frames_cache
    with _notified_frames_lock:
        cached = _notified_frames_cache
        if cached is not None and now() - cached[0] < _NOTIFIED_FRAMES_TTL_SEC:
            return cached[1]
    value = reader()
    with _notified_frames_lock:
        _notified_frames_cache = (now(), value)
    return value


def bonded_airplay_latency_snapshot(
    *,
    config_loader: Callable[[], GroupingConfig] | None = None,
    frames_reader: Callable[[], int | None] | None = None,
) -> dict[str, object] | None:
    """Fail-soft snapshot of the bonded-leader AirPlay latency fit.

    ``{"applicable": False}`` on solo / follower / invalid configs, WITHOUT reading the
    journal; None only if the read itself errors. Never raises.

    Gated on the SAME :func:`jasper.grouping.config.is_active_leader` that arms the
    bonded offset (grouping_env.airplay_grouping_env), so this can never claim
    "applicable" when the offset is not armed.
    """
    load = config_loader or config.load_config
    try:
        cfg = load()
        if not config.is_active_leader(cfg):
            return {"applicable": False}
        read = frames_reader or cached_notified_frames
        fit = assess_fit(cfg.buffer_ms, read())
        return {"applicable": True, **fit.to_dict()}
    except Exception:  # noqa: BLE001 — observability must never break the page
        return None


def with_airplay_latency_fit(
    grouping_state: dict[str, object] | None,
) -> dict[str, object] | None:
    """Attach ``airplay_latency_fit`` to a NEW copy of a grouping snapshot dict; a
    fail-soft ``None`` grouping read passes straight through.

    Only ``/rooms.json`` wraps ``read_grouping_state()`` with it: the consumers of
    ``GET /grouping`` do not need the journal read behind it.
    """
    if not isinstance(grouping_state, dict):
        return grouping_state
    return {**grouping_state, "airplay_latency_fit": bonded_airplay_latency_snapshot()}
