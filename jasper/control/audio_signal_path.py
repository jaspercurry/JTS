# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The live signal-path classifier and its cause-naming detectors, read by the
audio-health composer every fast tick. The composer owns their rank order.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from jasper.output.classify import detected_hardware_adoption_precondition
from jasper.output.topology_observation import declared_hardware_mismatch
from ..fanin.status import DIRECT_HEALTH_BROKEN
from jasper.local_sources.music_sources import MUSIC_SOURCE_SPECS
from jasper.platform.install_remedy import INSTALL_AGAIN
from ..platform.status_socket import outputd_backend, work_loop_progress
from jasper.platform.service_units import CAMILLA_SERVICE, unit_not_running
from ._health_fields import (
    DIAGNOSTICS_REMEDY,
    RESTART_REMEDY,
    as_int,
    finite_number,
    mapping,
)
from ._health_sources import SOURCE_LABELS
from .transport_eligibility import (
    PARK_MONO_FULL_RANGE,
    PARK_ROLEFUL_ACTIVE_ENDPOINT_UNCONVERGED,
    SAVED_DAC_NOT_ATTACHED_REMEDY,
)


class PathShape(NamedTuple):
    status: str
    silent: bool | None
    headline: str
    detail: str = ""


# Two detectors, one household fact: no transport serves this box.
_PARKED = PathShape(
    "issue", True, "Sound cannot come out of the speaker",
    "The speaker's audio setup does not fit together, so nothing can play. "
    f"Check the speaker layout at /sound/speaker/. {DIAGNOSTICS_REMEDY}",
)
_DSP_STOPPED = "Sound processing has stopped"
_SOURCE_LOST = "This source is not reaching the speaker"

# Every `code` a signal path can carry, with the household's words for it.
# ``silent`` is the published verdict (ADR-0270 rule 3): True = the speaker emits
# nothing, None = not judged. An empty ``detail`` names something only its
# producer knows.
SIGNAL_PATH_CODES: dict[str, PathShape] = {
    "activity_unknown": PathShape(
        "unknown", None, "Playback activity unavailable",
        "JTS cannot tell which source is playing right now.",
    ),
    "camilla_not_installed": PathShape(
        "issue", True, _DSP_STOPPED,
        "This speaker's sound processing is not installed, and all sound runs "
        f"through it, so nothing can play. {INSTALL_AGAIN}.",
    ),
    "camilla_stopped": PathShape(
        "issue", True, _DSP_STOPPED,
        "All sound runs through this speaker's processing, and it is not "
        f"running, so nothing will play until it starts. {RESTART_REMEDY}",
    ),
    "clean": PathShape(
        "ok", False, "Sound path is healthy",
        "Everything between your sources and the speaker is responding.",
    ),
    "input_absent": PathShape("issue", True, _SOURCE_LOST),
    "input_broken": PathShape("issue", True, _SOURCE_LOST),
    "input_stalled": PathShape(
        "issue", True, "No sound is arriving from this source",
    ),
    "output_absent": PathShape(
        "issue", True, "The speaker's sound output is not running",
        f"Nothing will play until it comes back. {RESTART_REMEDY} "
        f"{DIAGNOSTICS_REMEDY}",
    ),
    "output_backend_inactive": PathShape(
        "issue", True, "The speaker is not connected to its sound hardware",
        "Sound is being processed but has nowhere to go, so nothing will play. "
        f"{RESTART_REMEDY} {DIAGNOSTICS_REMEDY}",
    ),
    "output_deaf": PathShape(
        "issue", True, "The speaker is playing silence",
        "Sound is reaching the speaker's last step, but nothing is arriving "
        f"for it to play. {RESTART_REMEDY} {DIAGNOSTICS_REMEDY}",
    ),
    "output_ring_stalled": PathShape(
        "issue", True, "Sound is stuck inside the speaker",
        "Sound from your sources is arriving but cannot move on to the "
        f"speaker's output. {RESTART_REMEDY}",
    ),
    "output_stalled": PathShape(
        "issue", True, "Sound has stopped reaching the speaker",
        "Sound stopped moving out to the speaker a few seconds ago. "
        f"{RESTART_REMEDY}",
    ),
    "path_pressured": PathShape(
        "warn", False, "Sound is only just keeping up",
        "Music is playing, but the speaker is right at the edge of keeping up "
        f"with it, so it may skip. {RESTART_REMEDY}",
    ),
    "path_stalled": PathShape(
        "issue", True, "Sound has stopped moving through the speaker",
        "Sound from your sources stopped moving through the speaker a few "
        f"seconds ago. {RESTART_REMEDY}",
    ),
    "path_unreported": PathShape(
        "unknown", None, "Sound status unavailable",
        "JTS cannot tell whether sound is reaching the speaker right now, so "
        f"music may be missing. {RESTART_REMEDY}",
    ),
    "starting": PathShape(
        "idle", None, "Audio is starting", "Sound will be ready in a moment.",
    ),
    "transport_parked": _PARKED,
    "transport_unservable": _PARKED,
    "tts_queue_full": PathShape(
        "warn", False, "Voice replies are delayed",
        "JTS has more spoken replies waiting than it can play right now, so "
        "answers may arrive late. Music is unaffected.",
    ),
    "undeclared_hardware": PathShape(
        "issue", True, "Detected hardware is ready — finish setup",
    ),
}


def path_signal(code: str, detail: str = "") -> dict[str, Any]:
    shape = SIGNAL_PATH_CODES[code]
    return {
        "code": code,
        "status": shape.status,
        "silent": shape.silent,
        "headline": shape.headline,
        "detail": detail or shape.detail,
    }


# One household sentence per ADR-0178 park class; the classifier's own `detail`
# is operator copy and is never spliced in here (#2472).
_PARK_MESSAGES: dict[str, str] = {
    PARK_MONO_FULL_RANGE: (
        "This speaker is set up as a single mono output, and JTS now needs at "
        "least two channels. The speaker layout is at /sound/speaker/."
    ),
    PARK_ROLEFUL_ACTIVE_ENDPOINT_UNCONVERGED: (
        "This speaker's per-driver outputs are ready, but sound is not pointed "
        "at them yet."
    ),
}

# Added when the class carries a recorded command rather than a tracked issue.
# The command itself stays in doctor and `/system/snapshot`'s `transport_park`.
_PARK_REPAIRABLE = "Run diagnostics for the one step that repairs it."

_LABEL_TO_SOURCE = {
    spec.fanin_label: spec.id.value for spec in MUSIC_SOURCE_SPECS
}


def fanin_selected_source(airplay: Mapping[str, Any]) -> str | None:
    current = mapping(airplay.get("current"))
    fanin = mapping(current.get("fanin"))
    selected = fanin.get("selected_input")
    if not isinstance(selected, str):
        return None
    normalized = selected.strip().lower()
    if normalized in _LABEL_TO_SOURCE:
        normalized = _LABEL_TO_SOURCE[normalized]
    return normalized if normalized in SOURCE_LABELS else None


def source_playing(
    mux_status: Mapping[str, Any] | None,
    source_id: str | None,
) -> bool | None:
    """Mux's own answer for ``source_id``; None when it gave none."""
    if source_id is None or not isinstance(mux_status, Mapping):
        return None
    source = mapping(mapping(mux_status.get("sources")).get(source_id))
    playing = source.get("playing")
    return playing if isinstance(playing, bool) else None


def resolve_active_source(
    airplay: Mapping[str, Any],
    mux_status: Mapping[str, Any] | None,
) -> str | None:
    selected = fanin_selected_source(airplay)
    return selected if source_playing(mux_status, selected) is True else None


def activity_truth_unknown(
    airplay: Mapping[str, Any],
    mux_status: Mapping[str, Any] | None,
) -> bool:
    """Whether mux cannot authoritatively classify the selected lane."""
    if not isinstance(mux_status, Mapping) or not isinstance(
        mux_status.get("sources"),
        Mapping,
    ):
        return True
    selected = fanin_selected_source(airplay)
    return selected is not None and source_playing(mux_status, selected) is None


def _tts_backlog_ratio(*lanes: Any) -> float:
    """Deepest ``pending/budget`` across every armed TTS lane; 0.0 if none is."""
    deepest = 0.0
    for lane_raw in lanes:
        lane = mapping(lane_raw)
        if lane.get("enabled") is not True:
            continue
        budget_frames = as_int(lane.get("budget_frames"))
        if budget_frames <= 0:
            continue
        deepest = max(deepest, as_int(lane.get("pending_frames")) / budget_frames)
    return deepest


def classify_signal_path(
    airplay: Mapping[str, Any],
    outputd: Mapping[str, Any] | None,
    active_source: str | None,
) -> dict[str, Any]:
    current = mapping(airplay.get("current"))
    fanin_raw = current.get("fanin")
    warmup = bool(airplay.get("warmup_active"))
    if not isinstance(fanin_raw, Mapping):
        return path_signal("starting" if warmup else "path_unreported")
    if outputd is None:
        return path_signal("starting" if warmup else "output_absent")

    outputd_map = mapping(outputd)
    if outputd_backend(outputd_map).state == "other":
        return path_signal("output_backend_inactive")
    if work_loop_progress(outputd_map, "outputd").state == "stale":
        return path_signal("output_stalled")

    fanin = mapping(fanin_raw)
    if work_loop_progress(fanin, "fanin").state == "stale":
        return path_signal("path_stalled")

    output = mapping(fanin.get("output"))
    ring = mapping(output.get("ring"))
    if ring.get("stall_active") is True:
        # Above `output_deaf`: an undrained ring is what leaves outputd with
        # nothing to play, and the cause outranks its symptom.
        return path_signal("output_ring_stalled")

    # outputd writes periods of unintended silence while both watchdogs progress
    # and every xrun count stays flat (#3458). Below the fan-in watchdog: a
    # stalled fan-in empties the ring, and outputd latches deaf at 2 s while
    # FANIN_STALE_MS trips only at 5 s. Not during warmup: outputd reads an empty
    # ring before CamillaDSP produces.
    if not warmup and mapping(outputd_map.get("content")).get("deaf") is True:
        return path_signal("output_deaf")

    source_id = active_source or ""
    active_input = mapping(mapping(fanin.get("inputs")).get(source_id))
    source = SOURCE_LABELS.get(source_id, "The source")
    if active_input.get("present") is False:
        return path_signal(
            "input_absent",
            f"{source} is playing, but the speaker has no open connection for "
            "it. Play it again, or try another source.",
        )
    if active_input.get("health") == DIRECT_HEALTH_BROKEN:
        return path_signal(
            "input_broken",
            f"{source} stopped sending sound to the speaker. Play it again, or "
            "try another source.",
        )
    frames_per_sec = finite_number(active_input.get("frames_per_sec"))
    if frames_per_sec is not None and frames_per_sec < 1000.0:
        return path_signal(
            "input_stalled",
            f"{source} is selected, but no sound is coming from it. Play it "
            "again, or try another source.",
        )
    # Both terms are rates, so neither latches once the box recovers.
    ring_drops = finite_number(ring.get("drops_per_sec"))
    input_xrun_rate = finite_number(active_input.get("xruns_per_sec"))
    if (
        (ring_drops is not None and ring_drops > 0.0)
        or (input_xrun_rate is not None and input_xrun_rate > 0.0)
    ):
        return path_signal("path_pressured")

    # Both TTS lanes can be armed at once, so the enabled flag cannot pick
    # between them: report the deepest against its own budget.
    if _tts_backlog_ratio(fanin.get("tts"), outputd_map.get("tts")) >= 1.0:
        return path_signal("tts_queue_full")
    return path_signal("clean")


def parked_signal(route: Mapping[str, Any]) -> dict[str, Any] | None:
    """The parked signal path, or None when the transport is coherent.

    A DAC that cannot host the saved layout is named, because no reconcile or
    restart clears it. Any other contradiction is operator evidence and stays
    in doctor's ``content transport coherence`` row.
    """
    transport = mapping(route.get("transport"))
    errors = [
        error
        for error in transport.get("coherence_errors") or []
        if isinstance(error, str) and error
    ]
    if not errors:
        return None
    gap = mapping(transport.get("capability_gap"))
    label = str(gap.get("device_label") or "").strip()
    return path_signal(
        "transport_parked",
        f"{label} cannot drive an active speaker layout, so nothing can play. "
        "Choose \"Normal speaker\" at /sound/speaker/ (a normal speaker gets "
        "full-range on every output; it needs its own crossover) or attach an "
        "active-capable DAC." if label else "",
    )


def park_detail(parks: Any) -> str:
    """One household sentence per live transport park, joined: a box can be in
    two classes at once (ADR-0178). Falls back to the shared parked sentence
    when no park has a message.
    """
    messages: list[str] = []
    for park in parks if isinstance(parks, (list, tuple)) else []:
        park = mapping(park)
        message = _PARK_MESSAGES.get(str(park.get("park_class") or ""))
        if message is None:
            continue
        issue = str(park.get("issue") or "").strip()
        if issue:
            message = f"{message} Tracked as {issue}."
        elif str(park.get("remedy") or "").strip():
            message = f"{message} {_PARK_REPAIRABLE}"
        messages.append(message)
    return " ".join(messages) or _PARKED.detail


def transport_park_signal(
    transport_park: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """The signal path for a live transport park, or ``None``. Only
    ``status="parked"`` reaches the household: no transport serves this box, so
    it emits nothing.
    """
    state = mapping(transport_park)
    if state.get("status") != "parked":
        return None
    return path_signal("transport_unservable", park_detail(state.get("parks")))


def stopped_dsp_signal(
    airplay: Mapping[str, Any],
    service_states: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """The stopped-CamillaDSP signal path, or None when the unit runs or is on
    the way up.

    :func:`classify_signal_path` cannot see this: with CamillaDSP gone, fan-in
    free-run-drops, outputd zero-fills, and both `last_progress_age_ms`
    counters time the work loop's iteration, not audio actually moving.

    A clean stop and a park (ADR-0487) count as well as a failure
    (:func:`~jasper.platform.service_units.unit_not_running`). A never-installed
    unit keeps its own code: no restart can clear it. Silent during warmup, so
    a deploy's coordinated restart does not flicker the card.
    """
    if bool(airplay.get("warmup_active")):
        return None
    code = unit_not_running(mapping(mapping(service_states).get(CAMILLA_SERVICE)))
    if code is None or code == "starting":
        return None
    return path_signal(
        "camilla_not_installed" if code == "missing" else "camilla_stopped"
    )


def undeclared_hardware_signal(
    output_hardware: Any,
    output_topology_snapshot: Any,
) -> dict[str, Any] | None:
    """The "ready hardware is waiting to be declared" signal, or None.

    Two conditions (#2812): the detected hardware is usable at all, and the
    declared topology does not already match it. Without the second, an
    ordinary outputd fault on a configured box would say "finish setup".

    A never-declared box is told by ``revision == "missing"``, not by the
    second condition: ``load_output_topology``'s missing-file draft seeds
    ``hardware`` from the observed record, which always matches. That is why
    this takes the :class:`~jasper.output.topology_store.OutputTopologySnapshot`
    and not the bare topology.
    """
    if output_hardware is None or output_topology_snapshot is None:
        return None

    if not detected_hardware_adoption_precondition(output_hardware)["allowed"]:
        return None
    remedy = "finish the setup at /sound/speaker/"
    if output_topology_snapshot.revision != "missing":
        if declared_hardware_mismatch(
            output_topology_snapshot.topology, output_hardware
        ) is None:
            return None
        remedy = SAVED_DAC_NOT_ATTACHED_REMEDY
    return path_signal(
        "undeclared_hardware",
        f"{output_hardware.profile_label} is connected. To hear the speaker, {remedy}.",
    )
