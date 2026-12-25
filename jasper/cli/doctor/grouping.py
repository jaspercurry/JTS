# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — grouping domain. Off (the default) reports one
``skipped`` row through :func:`grouping_gate`; only the checks in its
``runs_when_off`` still run, because they find leftovers on a solo box."""
from __future__ import annotations

import errno
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from jasper.platform.env_file import parse_env_mapping
from jasper.platform.env_load import GROUPING_ENV_FILE, parse_bool_value, read_env_file_state
from jasper.platform.service_units import JASPER_VOICE_SERVICE
from ...multiroom.reconcile_plan import SNAPCLIENT_UNIT, SNAPSERVER_UNIT
from ._evidence import evidence
from ._registry import GateVerdict, doctor_check, doctor_module_gate
from ._shared import (
    CheckResult,
    camilla_config_not_read,
    parse_systemd_environment,
    run,
)

if TYPE_CHECKING:
    from ...grouping.config import GroupingConfig

REASON_GROUPING_OFF = "grouping_off"
REASON_GROUPING_STATE_UNREADABLE = "grouping_state_unreadable"
REASON_NOT_APPLICABLE = "not_applicable"

REASON_CONFIG_INVALID = "config_invalid"
REASON_RUNTIME_DEGRADED = "runtime_degraded"

REASON_RING_CONFD_MISSING = "ring_confd_missing"
REASON_RING_PROBE_UNAVAILABLE = "ring_probe_unavailable"
REASON_RING_PCM_UNRESOLVED = "ring_pcm_unresolved"

REASON_SNAPCAST_BINARY_MISSING = "snapcast_binary_missing"

REASON_RATE_ADJUST_ON = "rate_adjust_on"
REASON_RATE_ADJUST_UNCONFIRMED = "rate_adjust_unconfirmed"

REASON_LEADER_PIPE_NOT_WIRED = "leader_pipe_not_wired"

REASON_CHANNEL_PICK_TOPOLOGY_UNKNOWN = "channel_pick_topology_unknown"
REASON_CHANNEL_PICK_LANE_MISSING = "channel_pick_lane_missing"
REASON_CHANNEL_PICK_ENV_UNREADABLE = "channel_pick_env_unreadable"
REASON_CHANNEL_PICK_ACTIVE_ENDPOINT_LANE_ARMED = "channel_pick_active_endpoint_lane_armed"
REASON_CHANNEL_PICK_FLAT_OUTPUT_DENIED = "channel_pick_flat_output_denied"
REASON_CHANNEL_PICK_DRIFT = "channel_pick_drift"

REASON_TTS_VOICE_ENV_UNRESOLVED = "tts_voice_env_unresolved"
REASON_TTS_SOCKET_DRIFT = "tts_socket_drift"
REASON_TTS_PARK_FLAG_DRIFT = "tts_park_flag_drift"
REASON_TTS_OUTPUTD_ENV_UNREADABLE = "tts_outputd_env_unreadable"
REASON_TTS_OUTPUTD_LANE_ARMED = "tts_outputd_lane_armed"
REASON_TTS_OUTPUTD_LANE_UNARMED = "tts_outputd_lane_unarmed"

REASON_PAIR_CHANNELS_LEADER_UNREACHABLE = "pair_channels_leader_unreachable"
REASON_PAIR_CHANNELS_BOND_MISMATCH = "pair_channels_bond_mismatch"
REASON_PAIR_CHANNELS_SAME_CHANNEL = "pair_channels_same_channel"

REASON_HOUSEHOLD_CREDENTIAL_MISSING = "household_credential_missing"

REASON_AIRPLAY_LATENCY_TIGHT = "airplay_latency_tight"

REASON_CROSSOVER_UNIT_MISSING = "crossover_unit_missing"
REASON_CROSSOVER_UNIT_UNVERIFIED = "crossover_unit_unverified"
REASON_CROSSOVER_UNIT_INVALID = "crossover_unit_invalid"


@doctor_module_gate(
    runs_when_off=("check_grouping_ring_device", "check_grouping_tts_lane"),
)
def grouping_gate() -> GateVerdict:
    """Off only when the env file reads cleanly, the owner says off, and no
    snap unit is active."""
    state = read_env_file_state(GROUPING_ENV_FILE)
    units = {u: _unit_active_word(u) for u in (SNAPSERVER_UNIT, SNAPCLIENT_UNIT)}
    facts: dict[str, str | int | float | bool | None] = {
        "gate": "grouping", "file": GROUPING_ENV_FILE, "file_status": state.status,
        "JASPER_GROUPING": state.values.get("JASPER_GROUPING"), **units,
    }
    if state.status == "unreadable":
        return GateVerdict("unknown", REASON_GROUPING_STATE_UNREADABLE, facts)
    if evidence.grouping_config().enabled or "active" in units.values():
        return GateVerdict("on")
    return GateVerdict("off", REASON_GROUPING_OFF, facts)


def _camilla_block_field(text: str, block: str, key: str) -> str | None:
    """The FIRST value of ``key`` inside the top-level ``block:`` of a
    CamillaDSP config text (comment + surrounding quotes stripped), or None when
    block or key is absent. ``""`` for a key whose value is a nested block.

    A line scan that never raises, unlike ``yaml.safe_load`` on a malformed
    config. Not depth-scoped: use it only for keys unambiguous at any depth
    within their block. Depth-sensitive safety fields such as
    ``devices.volume_limit`` use
    :func:`jasper.camilla.config_contract.parse_camilla_devices_config`."""
    in_block = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw.startswith((" ", "\t")):
            in_block = stripped == f"{block}:"
            continue
        if not in_block:
            continue
        match = re.match(rf"^\s+{re.escape(key)}:\s*([^#]*)", raw)
        if match:
            return match.group(1).strip().strip("'\"")
    return None


def _devices_rate_adjust_from_text(text: str) -> bool | None:
    """``devices.enable_rate_adjust``, or None when absent or unparseable."""
    value = _camilla_block_field(text, "devices", "enable_rate_adjust")
    return parse_bool_value(value)


def _unit_active_word(unit: str) -> str:
    """A unit's ``systemctl is-active`` word; ``"unknown"`` when systemctl
    itself is unavailable."""
    state = evidence.unit_state(unit)
    if state is None:
        return "unknown"
    return state.get("active_state") or "unknown"


def _compute_grouping_runtime(cfg: GroupingConfig) -> dict:
    """The snap-unit states, the leader's stream-client probe, and
    :func:`derive_grouping_runtime` on both."""
    from ...grouping.config import SNAP_STREAM_ID
    from ...multiroom.leader_config import active_leader_pipe_path
    from ...multiroom.reconcile_plan import plan
    from ...multiroom.snapcast_rpc import read_stream_clients
    from ...multiroom.state import derive_grouping_runtime, self_client_name

    units = [it.unit for it in plan(cfg).intents]
    states = {u: _unit_active_word(u) for u in units}

    # The leader's pipe sink is read from the ACTIVE CamillaDSP config that
    # camilla's own statefile names, never from an env-intent mirror.
    stream_clients: list[dict[str, object]] | str | None = None
    if cfg.role == "leader":
        # Detects a silent bond (stale group→stream binding, muted client,
        # leader's own client absent).
        stream_clients = read_stream_clients()
        if stream_clients is None:
            stream_clients = "unreachable"

    return derive_grouping_runtime(
        cfg, states,
        leader_tap_path=active_leader_pipe_path(),
        stream_clients=stream_clients,
        self_name=self_client_name(),
        want_stream=SNAP_STREAM_ID,
        local_outputd_status=evidence.outputd_status().payload,
    )


def _grouping_runtime(cfg: GroupingConfig) -> dict:
    """:func:`_compute_grouping_runtime`, read once per doctor run."""
    return evidence.get("grouping_runtime", lambda: _compute_grouping_runtime(cfg))


@doctor_check()
def check_grouping() -> CheckResult:
    """Verify /var/lib/jasper/grouping.env is consistent AND actually up: warns
    on an invalid config, or when `derive_grouping_runtime`, which ``/grouping``
    also serves, says degraded. Only this check gives it outputd's STATUS, so
    only it sees an enabled bonded lane that gets no bytes."""
    label = "grouping"
    cfg = evidence.grouping_config()
    if cfg.error is not None:
        return CheckResult(label, "warn", cfg.error, reason=REASON_CONFIG_INVALID)

    runtime = _grouping_runtime(cfg)

    base = (
        f"on — role={cfg.role} channel={cfg.channel} "
        f"bond_id={cfg.bond_id} buffer_ms={cfg.buffer_ms}"
    )
    if cfg.role == "follower":
        base += f" leader_addr={cfg.leader_addr}"

    detail = f"{base} — {runtime['detail']}"
    if runtime["health"] == "degraded":
        return CheckResult(label, "warn", detail, reason=REASON_RUNTIME_DEGRADED)
    return CheckResult(label, "ok", detail)


# The PCM-resolution probe. It opens and closes, and never plays, records or
# reaches `prepare`: the ioplug attaches the SHM ring in its `prepare` callback
# (`jts_ring_prepare` / `jts_ring_capture_prepare` in
# `c/jts-ring-ioplug/pcm_jts_ring.c`), and its open function uses `path` only as a
# string. So this resolves the name AND dlopen()s the ioplug while it touches no
# ring file, takes no writer flock and stamps no pid, which makes it safe against
# a LIVE bond. `_jts_ring_pcm_resolves` in the audio_runtime domain is not: it runs
# `aplay`/`arecord`, which reach `prepare`. `tests/test_grouping_ring_observability.py`
# pins the attach-site claim against the C source.
#
# In a CHILD interpreter: `snd_pcm_open` dlopens plugin code, and a fault in it
# must not lose the results of every other check.
_GROUPING_PCM_PROBE = """\
import ctypes, sys
lib = ctypes.CDLL("libasound.so.2")
lib.snd_pcm_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p,
                             ctypes.c_int, ctypes.c_int]
lib.snd_pcm_open.restype = ctypes.c_int
lib.snd_pcm_close.argtypes = [ctypes.c_void_p]
lib.snd_pcm_close.restype = ctypes.c_int
handle = ctypes.c_void_p()
# stream 0 = SND_PCM_STREAM_PLAYBACK, mode 1 = SND_PCM_NONBLOCK.
rc = lib.snd_pcm_open(ctypes.byref(handle), sys.argv[1].encode(), 0, 1)
if rc == 0:
    lib.snd_pcm_close(handle)
print(rc)
"""

#: Generous against a cold interpreter start on a Pi; the probe does no I/O beyond
#: parsing /etc/alsa/conf.d and one dlopen.
_GROUPING_PCM_PROBE_TIMEOUT_SEC = 15.0


def _probe_grouping_pcm(pcm: str) -> tuple[int | None, str]:
    """Open-and-close ``pcm`` in a child interpreter.

    ``(rc, "")`` with alsa-lib's own return code, or ``(None, reason)`` when the
    probe could not be run at all, which is no verdict about the PCM.
    """
    try:
        proc = run(
            [sys.executable, "-c", _GROUPING_PCM_PROBE, pcm],
            timeout=_GROUPING_PCM_PROBE_TIMEOUT_SEC,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"could not run the PCM probe: {exc}"
    answer = (proc.stdout or "").strip().splitlines()
    try:
        return int(answer[-1]), ""
    except (IndexError, ValueError):
        stderr = " ".join((proc.stderr or "").split())[-200:]
        return None, f"PCM probe returned no result{f': {stderr}' if stderr else ''}"


@doctor_check(probe=True)
def check_grouping_ring_device() -> CheckResult:
    """Does ``pcm.jts_ring_grouping`` actually open on this box?

    The ring's conf.d block installs on every box, but the ioplug ``.so`` it names
    is BUILT, and a failed build does not abort the deploy. The name then resolves
    to nothing, and snapclient is the first to notice (``-EINVAL`` at open) when
    the household bonds a pair.

    An unresolved name is ``fail`` on a bonded box and ``warn`` on a solo one,
    where nothing opens it yet. A ring busy with live audio still resolves: every
    ``-EBUSY`` comes from the ``prepare`` callbacks this probe never enters (see
    :data:`_GROUPING_PCM_PROBE`).
    """
    from ...route.grouping_ring import GROUPING_RING_CONF_D, GROUPING_RING_PCM
    from jasper.route.ring_assets import RING_ALSA_PLUGIN_DIR, RING_IOPLUG_SO

    label = "grouping ring device"
    if not Path(GROUPING_RING_CONF_D).is_file():
        return CheckResult(
            label,
            "fail",
            f"{GROUPING_RING_CONF_D} is not installed — pcm.{GROUPING_RING_PCM} "
            "cannot resolve; redeploy (bash scripts/deploy-to-pi.sh)",
            reason=REASON_RING_CONFD_MISSING,
        )
    rc, probe_detail = _probe_grouping_pcm(GROUPING_RING_PCM)
    if rc is None:
        return CheckResult(
            label, "warn", probe_detail, reason=REASON_RING_PROBE_UNAVAILABLE
        )
    if rc == 0:
        return CheckResult(
            label, "ok", f"pcm.{GROUPING_RING_PCM} resolves and the ioplug loads"
        )
    named = errno.errorcode.get(-rc, "") if rc < 0 else ""
    bonded = evidence.grouping_config().enabled
    return CheckResult(
        label,
        "fail" if bonded else "warn",
        f"pcm.{GROUPING_RING_PCM} did not open: rc={rc}"
        + (f" ({named})" if named else "")
        + " — the conf.d block is installed but alsa-lib could not resolve it; "
        f"check that {RING_IOPLUG_SO} is present in {RING_ALSA_PLUGIN_DIR} and "
        "redeploy to rebuild it"
        + ("" if bonded else " (this box is not bonded, so nothing opens it yet)"),
        reason=REASON_RING_PCM_UNRESOLVED,
    )


@doctor_check()
def check_grouping_snapcast_installed() -> CheckResult:
    """Fails when snapserver or snapclient is missing. On the full profile install.sh
    ships the JTS snap units but not the binaries, and the grouping reconciler
    installs those at the first opt-in; the streambox profile installs them with its
    packages (deploy/lib/install/deps.sh)."""
    label = "grouping: snapcast installed"
    missing = [b for b in ("snapserver", "snapclient") if shutil.which(b) is None]
    if missing:
        return CheckResult(
            label,
            "fail",
            f"grouping is configured but {', '.join(missing)} not installed — the "
            "snap units fail on every start (grouping silently does nothing; on an "
            "active leader the reconciler fails closed to solo). Install with: "
            "sudo apt install snapserver snapclient",
            reason=REASON_SNAPCAST_BINARY_MISSING,
        )
    return CheckResult(label, "ok", "snapserver + snapclient present")


@doctor_check(needs=("check_camilla_volume_limit",))
def check_grouping_rate_adjust() -> CheckResult:
    """No CamillaDSP **in a bonded chain** runs ``enable_rate_adjust: true``.

    snapclient's sample-stuffing is the single rate-tracker for the synced chain.
    A second one in the leader's pipe-writing CamillaDSP would fight it and
    oscillate (the ``rate_adjust`` + ``AsyncSinc`` trap); a File sink has no output
    clock to follow anyway.

    On an ACTIVE follower, whose CamillaDSP captures the grouping ring, a stray
    ``true`` is inert: CamillaDSP finds no mixer element on an ioplug (ADR-0218).
    Hence ``warn`` and not ``fail``: it means a bond apply did not land, as does a
    config generated BEFORE the bond formed. A DUMB (passive) follower is out of
    scope: its local CamillaDSP never joins the bonded chain."""
    from ...grouping.config import is_active_member
    from ...multiroom.grouping_env import is_active_speaker_box

    label = "grouping: rate_adjust"
    cfg = evidence.grouping_config()
    # The config this check reads is camilla#1's on a passive leader and on an
    # active follower, camilla#2's on an active leader. `is_active_speaker_box`
    # answers False for an unreadable topology, which narrows the scope rather
    # than inventing a warn.
    in_bonded_chain = is_active_member(cfg) and (
        cfg.role == "leader" or is_active_speaker_box()
    )
    if not in_bonded_chain:
        return CheckResult(
            label, "skipped", "no local CamillaDSP in a bonded chain here",
            reason=REASON_NOT_APPLICABLE,
        )

    config_path = evidence.camilla_config_path()
    text = evidence.camilla_config_text()
    if text is None:
        return camilla_config_not_read(label)
    rate_adjust = _devices_rate_adjust_from_text(text)

    if rate_adjust is True:
        return CheckResult(
            label, "warn",
            f"{config_path} has enable_rate_adjust:true but this box is a "
            "bonded member — snapclient is the chain's only rate-tracker; "
            "the reconciler's bond apply did not land (check "
            "jasper-grouping-reconcile's journal, or re-save /sound)",
            reason=REASON_RATE_ADJUST_ON,
        )
    if rate_adjust is None:
        # ABSENT *or* unparseable; neither supports the claim "rate_adjust off".
        return CheckResult(
            label, "warn",
            f"could not confirm enable_rate_adjust in {config_path} — the "
            "devices block has no readable enable_rate_adjust key, so this "
            "bonded member's rate-tracking cannot be verified",
            reason=REASON_RATE_ADJUST_UNCONFIRMED,
        )
    return CheckResult(label, "ok", f"rate_adjust off for bonded member ({config_path})")


def _airplay_latency_fit_finding(cfg) -> tuple[str, str]:
    """Does a bonded LEADER's hidden downstream delay (~150 ms pipeline + the
    Snapcast ``buffer_ms``) fit inside the budget the AirPlay sender negotiated? A
    miss lands leader output AFTER the AirPlay anchor: a bounded lip-sync lag.

    Observability only. Without a notified budget in shairport's journal it
    assumes the default ~2.0 s. ``/rooms.json`` uses the same
    :func:`jasper.multiroom.airplay_latency.assess_fit`.
    """
    from ...multiroom.airplay_latency import (
        SHAIRPORT_BACKEND_BUFFER_SEC,
        assess_fit,
        read_notified_frames,
    )

    fit = assess_fit(cfg.buffer_ms, read_notified_frames())
    budget_desc = (
        f"AirPlay budget ~{fit.budget_sec:.3f}s ({fit.budget_source}) vs "
        f"need ~{fit.need_sec:.3f}s (150 ms + buffer_ms={cfg.buffer_ms}) + "
        f"shairport backend buffer {SHAIRPORT_BACKEND_BUFFER_SEC:.3f}s"
    )
    if fit.tight:
        # The budget is sender-authored (AP2) and no /sound/pair/ control writes
        # buffer_ms, so the one lever is JASPER_GROUPING_BUFFER_MS (default 400)
        # in /var/lib/jasper/grouping.env.
        return (
            f"AirPlay budget too short for the bonded round-trip: {budget_desc} "
            f"=> shairport drops the offset => ~{fit.residual_lag_sec * 1000:.0f} ms "
            "residual lip-sync lag (it also logs 'stream latency too short to "
            "accommodate an offset'). The sender's budget can't be grown locally; "
            "if JASPER_GROUPING_BUFFER_MS (grouping.env, default 400) was raised, "
            "lowering it shrinks the need.",
            REASON_AIRPLAY_LATENCY_TIGHT,
        )
    return f"{budget_desc} fits", ""


@doctor_check(needs=("check_camilla_volume_limit",))
def check_grouping_leader_pipe() -> CheckResult:
    """A bonded LEADER's ACTIVE CamillaDSP config must write snapserver's pipe
    (``devices.playback`` = File → SNAPFIFO), or every member, the leader
    included, hears silence while every unit shows green.

    An ``ok`` row also carries the AirPlay-latency budget fit
    (:func:`_airplay_latency_fit_finding`).
    """
    from ...grouping.config import is_active_leader
    from jasper.camilla.config_contract import playback_is_pipe
    from ...grouping.snapfifo import SNAPFIFO

    label = "grouping: leader pipe"
    cfg = evidence.grouping_config()
    if not is_active_leader(cfg):
        return CheckResult(
            label, "skipped", "not an active bond leader",
            reason=REASON_NOT_APPLICABLE,
        )

    config_path = evidence.camilla_config_path()
    text = evidence.camilla_config_text()
    if text is None:
        return camilla_config_not_read(label)
    if not playback_is_pipe(text, SNAPFIFO):
        return CheckResult(
            label, "warn",
            f"{config_path} does not write the snapserver pipe ({SNAPFIFO}) "
            "but this is an active bond leader — the stream is silent; the "
            "reconciler's bond apply did not land (check "
            "jasper-grouping-reconcile's journal)",
            reason=REASON_LEADER_PIPE_NOT_WIRED,
        )
    airplay_detail, airplay_reason = _airplay_latency_fit_finding(cfg)
    return CheckResult(
        label, "ok", f"leader CamillaDSP writes {SNAPFIFO}; {airplay_detail}",
        reason=airplay_reason,
    )


def _outputd_grouping_env_or_error() -> tuple[dict[str, str] | None, OSError | None]:
    """``grouping-outputd.env``'s parsed mapping, read once per run.

    ``(None, None)``: no such file, the ordinary state of a solo box.
    ``(None, the OSError)``: it exists but could not be read. ``(mapping, None)``:
    parsed, possibly empty.
    """
    from jasper.platform.env_load import OUTPUTD_GROUPING_ENV_FILE  # lazy: tests patch env_load.OUTPUTD_GROUPING_ENV_FILE at call time

    def read() -> tuple[dict[str, str] | None, OSError | None]:
        path = Path(OUTPUTD_GROUPING_ENV_FILE)
        if not path.exists():
            return None, None
        try:
            return parse_env_mapping(path.read_text()), None
        except OSError as e:
            return None, e

    return evidence.get("outputd_grouping_env", read)


def _resolved_jasper_voice_env() -> tuple[dict[str, str] | None, str]:
    """The environment jasper-voice actually starts with, or None.

    ``systemctl show -p Environment`` reports a unit's inline ``Environment=``
    ONLY, never its ``EnvironmentFile=`` layers, where the reconciler-owned
    grouping keys live (issue #2387). jasper-voice.service layers
    ``grouping-voice.env`` LAST, so that file is overlaid here the same way.

    None means no authority answered: the grouping file cannot be read, or
    systemctl was unreadable AND the file carried nothing. The fail-soft
    ``env_load.parse_env_file`` would collapse an unreadable file into ``{}``, a
    false green.
    """
    from jasper.platform.env_load import VOICE_GROUPING_ENV_FILE, read_env_file_state

    unit_env: dict[str, str] | None = None
    error = ""
    values = evidence.unit_property("Environment", (JASPER_VOICE_SERVICE,))
    if values is None:
        error = "systemctl unavailable"
    else:
        unit_env = parse_systemd_environment(values[0])
    grouping = read_env_file_state(VOICE_GROUPING_ENV_FILE)
    if grouping.status == "unreadable":
        return None, f"{VOICE_GROUPING_ENV_FILE}: {grouping.error}"
    resolved = {**(unit_env or {}), **grouping.values}
    if unit_env is None and not resolved:
        return None, error
    return resolved, error


@doctor_check()
def check_grouping_channel_pick() -> CheckResult:
    """An ACTIVE member's outputd round-trip lane must be wired with THIS
    speaker's channel. A missing or drifted env is SILENT (the speaker plays the
    full stereo program), so this row is the only place it shows."""
    from jasper.platform.env_load import (  # lazy: tests patch env_load.OUTPUTD_GROUPING_ENV_FILE at call time
        OUTPUTD_GROUPING_ENV_FILE,
    )
    from jasper.fanin.coupling import dac_content_lane_marker_armed
    from ...grouping.config import is_active_member
    from ...route.dac_content_ring import OUTPUTD_DAC_CONTENT_CHANNEL_ENV
    from ...multiroom.grouping_env import (
        LANE_REFUSED_ACTIVE_ENDPOINT,
        LANE_REFUSED_FLAT_OUTPUT_DENIED,
        member_lane_decision,
        output_topology_state,
    )

    label = "grouping: channel pick"
    cfg = evidence.grouping_config()
    if not is_active_member(cfg):
        return CheckResult(
            label, "skipped", "solo / not an active bond member",
            reason=REASON_NOT_APPLICABLE,
        )

    # The reconciler's OWN rule on the reconciler's own inputs, so this check
    # cannot expect a lane the writer would not have armed.
    active_box_state, flat_output_allowed = output_topology_state()
    if active_box_state is None:
        # The reconciler took this branch too and never asked the lane rule, so
        # "the topology does not permit a flat graph" would name the wrong fault.
        return CheckResult(
            label, "warn",
            "this box's saved output topology could not be read, so the "
            "grouping reconciler preserved the running graph instead of wiring "
            "the round-trip lane (blocked_reason=active_speaker_topology_unknown)",
            reason=REASON_CHANNEL_PICK_TOPOLOGY_UNKNOWN,
        )
    active_endpoint = active_box_state is True
    decision = member_lane_decision(
        cfg,
        active_endpoint=active_endpoint,
        flat_output_allowed=flat_output_allowed,
    )
    env, env_err = _outputd_grouping_env_or_error()
    if env_err is not None:
        return CheckResult(
            label, "skipped", f"could not read {OUTPUTD_GROUPING_ENV_FILE}: {env_err}",
            reason=REASON_CHANNEL_PICK_ENV_UNREADABLE,
        )
    if env is None and decision.armed:
        return CheckResult(
            label, "warn",
            f"{OUTPUTD_GROUPING_ENV_FILE} missing but this is an active bond "
            "member — outputd is not wired for the round-trip lane (run "
            "jasper-grouping-reconcile)",
            reason=REASON_CHANNEL_PICK_LANE_MISSING,
        )
    # The writer leaves no file when it has no key to write.
    env = env or {}

    want_channel = cfg.channel or "stereo"
    # The lane is armed by a BARE marker: the ring file is derived at both ends
    # from one constant and no env names it.
    lane_armed = dac_content_lane_marker_armed(env)
    channel = env.get(OUTPUTD_DAC_CONTENT_CHANNEL_ENV, "")
    if decision.reason == LANE_REFUSED_ACTIVE_ENDPOINT:
        if lane_armed or channel:
            return CheckResult(
                label, "warn",
                f"active endpoint should have outputd channel-pick lane cleared "
                f"(lane={'armed' if lane_armed else '(disarmed)'} "
                f"channel={channel or '(unset)'}) — active speakers receive the "
                "round-trip through the grouping ring jts_ring_grouping; run "
                "jasper-grouping-reconcile",
                reason=REASON_CHANNEL_PICK_ACTIVE_ENDPOINT_LANE_ARMED,
            )
        return CheckResult(
            label, "ok",
            "active endpoint picks its channel off jts_ring_grouping",
        )
    # The reconciler's own decision, not drift, so the row prescribes no reconcile.
    if decision.reason == LANE_REFUSED_FLAT_OUTPUT_DENIED:
        return CheckResult(
            label, "warn",
            "this box's saved output topology does not permit a flat "
            "final-output graph, so the round-trip lane stays cleared and this "
            "member plays nothing from the bond",
            reason=REASON_CHANNEL_PICK_FLAT_OUTPUT_DENIED,
        )
    if not lane_armed or channel != want_channel:
        return CheckResult(
            label, "warn",
            f"outputd lane env drifted (lane="
            f"{'armed' if lane_armed else '(disarmed)'} "
            f"channel={channel or '(unset)'}, want lane=armed "
            f"channel={want_channel}) — this member would play the wrong "
            "channel; run jasper-grouping-reconcile",
            reason=REASON_CHANNEL_PICK_DRIFT,
        )
    return CheckResult(label, "ok", f"outputd lane wired, channel={want_channel}")


@doctor_check()
def check_grouping_tts_lane() -> CheckResult:
    """A bonded passive member's assistant TTS must route to its OWN outputd, not
    ride the synced stream (delayed by the sync buffer and audible on every
    bonded speaker). Active endpoints are the crossover safety exception. The
    voice socket, the voice park flag and outputd's TTS server state must agree."""
    # lazy: tests patch env_load.OUTPUTD_GROUPING_ENV_FILE / VOICE_GROUPING_ENV_FILE at call time
    from jasper.platform.env_load import OUTPUTD_GROUPING_ENV_FILE, VOICE_GROUPING_ENV_FILE
    from ...grouping.config import is_active_member
    from ...multiroom.grouping_env import output_topology_state
    from ...multiroom.tts_route import (
        VOICE_PARK_ENV,
        expected_grouping_tts_route,
    )
    from jasper.fanin.tts_routing import (
        FANIN_TTS_SOCKET,
        OUTPUTD_TTS_SOCKET,
        OUTPUTD_TTS_SOCKET_ENV,
        VOICE_TTS_SOCKET_ENV,
    )

    label = "grouping: TTS lane"
    cfg = evidence.grouping_config()
    active = is_active_member(cfg)
    # Both facts from the reconciler's own one read: with only one, this would
    # expect a socket the writer never armed.
    active_box_state, flat_output_allowed = (
        output_topology_state() if active else (False, False)
    )
    route = expected_grouping_tts_route(
        cfg,
        active_endpoint=active_box_state is True,
        flat_output_allowed=flat_output_allowed,
    )

    voice_runtime_env, voice_runtime_error = _resolved_jasper_voice_env()
    voice_socket = (
        voice_runtime_env.get(VOICE_TTS_SOCKET_ENV, "")
        if voice_runtime_env is not None
        else ""
    )
    voice_parked = (
        voice_runtime_env is not None
        and voice_runtime_env.get(VOICE_PARK_ENV, "") == "1"
    )

    # Ahead of the solo/bonded split: every guard below reads this env, so an
    # unresolvable authority must never render as a clean verdict (#2387).
    if voice_runtime_env is None:
        return CheckResult(
            label, "warn",
            "could not resolve jasper-voice's env from its unit directives "
            f"or {VOICE_GROUPING_ENV_FILE} ({voice_runtime_error}) — the "
            "grouped-voice guards cannot run",
            reason=REASON_TTS_VOICE_ENV_UNRESOLVED,
        )

    if not active:
        # A stale bonded override can target an unarmed socket or leave voice
        # parked after unbond. A PRESENT-but-empty key is drift too: systemd
        # resolves it to an empty socket path, which breaks TTS playout.
        if (
            VOICE_TTS_SOCKET_ENV in voice_runtime_env
            and voice_socket != FANIN_TTS_SOCKET
        ):
            return CheckResult(
                label, "warn",
                f"solo but jasper-voice runtime env resolves "
                f"{VOICE_TTS_SOCKET_ENV} to {voice_socket or '(unset)'} "
                f"instead of {FANIN_TTS_SOCKET} — assistant voice targets an "
                "un-armed socket; run "
                "jasper-grouping-reconcile",
                reason=REASON_TTS_SOCKET_DRIFT,
            )
        if voice_parked:
            return CheckResult(
                label, "warn",
                f"solo but jasper-voice runtime env still carries "
                f"{VOICE_PARK_ENV}=1 — voice may remain parked; run "
                "jasper-grouping-reconcile",
                reason=REASON_TTS_PARK_FLAG_DRIFT,
            )
        return CheckResult(label, "ok", route.ok_detail)

    outputd_env, outputd_err = _outputd_grouping_env_or_error()
    if outputd_err is not None:
        return CheckResult(
            label, "skipped",
            f"could not read {OUTPUTD_GROUPING_ENV_FILE}: {outputd_err}",
            reason=REASON_TTS_OUTPUTD_ENV_UNREADABLE,
        )
    outputd_socket = (outputd_env or {}).get(OUTPUTD_TTS_SOCKET_ENV, "")
    lane_armed = bool(outputd_socket)

    if route.voice_parked and not voice_parked:
        return CheckResult(
            label, "warn",
            f"{route.kind} route expects {VOICE_PARK_ENV}=1, but "
            "jasper-voice runtime env does not carry the park flag; run "
            "jasper-grouping-reconcile",
            reason=REASON_TTS_PARK_FLAG_DRIFT,
        )
    if not route.voice_parked and voice_parked:
        return CheckResult(
            label, "warn",
            f"{route.kind} route should not park voice, but jasper-voice "
            f"runtime env still carries {VOICE_PARK_ENV}=1; run "
            "jasper-grouping-reconcile",
            reason=REASON_TTS_PARK_FLAG_DRIFT,
        )

    if not route.outputd_tts_armed:
        if lane_armed:
            return CheckResult(
                label, "warn",
                f"{route.kind} route must keep outputd's TTS socket unarmed "
                f"but {OUTPUTD_TTS_SOCKET_ENV}={outputd_socket!r}; run "
                "jasper-grouping-reconcile",
                reason=REASON_TTS_OUTPUTD_LANE_ARMED,
            )
        if (
            route.expected_voice_socket is not None
            and voice_socket
            and voice_socket != route.expected_voice_socket
        ):
            return CheckResult(
                label, "warn",
                f"{route.kind} route expects jasper-voice runtime env "
                f"{VOICE_TTS_SOCKET_ENV}={route.expected_voice_socket}, "
                f"but it resolves to {voice_socket}; run "
                "jasper-grouping-reconcile",
                reason=REASON_TTS_SOCKET_DRIFT,
            )
        return CheckResult(label, "ok", route.ok_detail)

    if voice_socket == OUTPUTD_TTS_SOCKET and outputd_socket != OUTPUTD_TTS_SOCKET:
        return CheckResult(
            label, "warn",
            f"bonded: jasper-voice runtime env targets {OUTPUTD_TTS_SOCKET} but "
            f"{OUTPUTD_GROUPING_ENV_FILE} does not arm "
            f"{OUTPUTD_TTS_SOCKET_ENV} — assistant voice is BROKEN "
            "(writing to a socket nobody serves); run "
            "jasper-grouping-reconcile",
            reason=REASON_TTS_OUTPUTD_LANE_UNARMED,
        )
    if voice_socket != OUTPUTD_TTS_SOCKET:
        return CheckResult(
            label, "warn",
            f"bonded but jasper-voice runtime env resolves "
            f"{VOICE_TTS_SOCKET_ENV} to {voice_socket or '(unset)'} instead of "
            f"{OUTPUTD_TTS_SOCKET} — assistant "
            f"voice rides the synced stream (delayed ~{cfg.buffer_ms} ms, "
            "plays on all bonded speakers); check "
            f"{VOICE_GROUPING_ENV_FILE} precedence and run jasper-grouping-reconcile",
            reason=REASON_TTS_SOCKET_DRIFT,
        )
    return CheckResult(label, "ok", route.ok_detail)


@doctor_check(probe=True)
def check_grouping_pair_channels() -> CheckResult:
    """Cross-MEMBER channel coherence. A same-channel pair is the residue of an
    interrupted swap whose rollback also failed: audibly wrong, yet each member's
    env matches its OWN config, so every member-local check reads green. The
    FOLLOWER probes, because it knows its leader's address. Swap on /sound/pair/ repairs a
    same-channel pair to left/right."""
    from ...grouping.config import is_active_member

    label = "grouping: pair channels"
    cfg = evidence.grouping_config()
    if not is_active_member(cfg) or cfg.role != "follower":
        return CheckResult(
            label, "skipped", "solo / not a bonded follower",
            reason=REASON_NOT_APPLICABLE,
        )
    if cfg.channel not in ("left", "right"):
        return CheckResult(
            label, "skipped", f"channel={cfg.channel or '?'} (not an L/R pair, n/a)",
            reason=REASON_NOT_APPLICABLE,
        )
    from ...platform import control_client
    from ...multiroom.state import parse_grouping_response

    try:
        resp = control_client.get(
            "/grouping",
            base_url=f"http://{cfg.leader_addr}:{control_client.CONTROL_PORT}",
            max_bytes=control_client.PEER_RESPONSE_MAX_BYTES,
            timeout=2.0,
        )
        leader = parse_grouping_response(resp.json()) or {}
    except Exception as e:  # noqa: BLE001 — connectivity has its own check
        return CheckResult(
            label, "skipped",
            f"could not compare (leader {cfg.leader_addr} unreachable: {e} "
            "— connectivity is covered by the grouping health check)",
            reason=REASON_PAIR_CHANNELS_LEADER_UNREACHABLE,
        )
    leader_channel = str(leader.get("channel") or "")
    if str(leader.get("bond_id") or "") != cfg.bond_id:
        return CheckResult(
            label, "warn",
            f"leader {cfg.leader_addr} reports bond "
            f"{leader.get('bond_id') or '(none)'} but this follower is in "
            f"{cfg.bond_id} — re-pair from /sound/pair/",
            reason=REASON_PAIR_CHANNELS_BOND_MISMATCH,
        )
    if leader_channel == cfg.channel:
        return CheckResult(
            label, "warn",
            f"BOTH speakers play the {cfg.channel} channel — an interrupted "
            "swap left the pair on one side; press Swap on /sound/pair/ (it "
            "repairs a same-channel pair to left/right)",
            reason=REASON_PAIR_CHANNELS_SAME_CHANNEL,
        )
    return CheckResult(
        label, "ok",
        f"this={cfg.channel} leader={leader_channel or '?'} (coherent)",
    )


@doctor_check()
def check_grouping_household_credential() -> CheckResult:
    """A BONDED member must hold the household credential that authenticates the
    cross-device ``/grouping/set`` fan-out.

    Without it (filesystem loss, an incomplete adopt) ``/grouping/set`` is
    fail-safe-OPEN to any LAN caller until the member re-pairs. Secret-free: it
    reports only whether the file is present, never the value."""
    from ...multiroom import household_credential
    from ...grouping.config import is_active_member

    label = "grouping: household credential"
    cfg = evidence.grouping_config()
    if not is_active_member(cfg):
        return CheckResult(
            label, "skipped", "solo / not a bonded member",
            reason=REASON_NOT_APPLICABLE,
        )
    if household_credential.is_paired():
        return CheckResult(
            label, "ok",
            "present — cross-device /grouping/set is authenticated",
        )
    return CheckResult(
        label, "warn",
        "bonded but the household credential is missing — cross-device "
        "/grouping/set is unauthenticated (fail-safe open) until this speaker "
        "re-pairs; re-save the bond from http://jts.local/sound/pair/ to restore it",
        reason=REASON_HOUSEHOLD_CREDENTIAL_MISSING,
    )


@doctor_check(probe=True)
def check_crossover_unit_installed() -> CheckResult:
    """An ACTIVE LEADER must have ``jasper-camilla-crossover.service`` installed
    and parseable.

    That is camilla#2 (:1235), the per-driver crossover instance the grouping
    reconciler arms beside the always-on camilla#1. install.sh ships the unit on
    every box, but only an active leader runs it: any other box is ``skipped``.
    Whether the unit is running is not judged here."""
    from ...grouping.config import is_active_leader
    from jasper.output.topology import OutputTopologyError

    label = "grouping: crossover unit"
    cfg = evidence.grouping_config()
    if not is_active_leader(cfg):
        return CheckResult(
            label, "skipped", "not an active bond leader",
            reason=REASON_NOT_APPLICABLE,
        )

    # Only a box that runs a per-driver crossover needs camilla#2; a passive
    # leader skips.
    from ...active_speaker.output_contract import (
        active_topology_requires_roleful_graph,
    )

    try:
        topology = evidence.output_topology_strict()
    except OutputTopologyError:
        # No usable topology means no commissioned active speaker. The active
        # speaker runtime graph check owns topology-validity reporting.
        return CheckResult(
            label, "skipped", "no active-speaker topology",
            reason=REASON_NOT_APPLICABLE,
        )
    if not active_topology_requires_roleful_graph(topology):
        return CheckResult(
            label, "skipped", "passive leader — no crossover",
            reason=REASON_NOT_APPLICABLE,
        )

    unit = "jasper-camilla-crossover.service"
    # `not-found` / `masked` are the only "nothing to arm" states: a
    # broken-but-present unit file (`error` / `bad-setting`) counts as installed.
    state = evidence.unit_state(unit)
    load_state = state.get("load_state") if state else None
    if load_state in (None, "not-found", "masked"):
        return CheckResult(
            label, "warn",
            f"active leader but {unit} is not installed — the endpoint-"
            "crossover instance cannot be armed; re-run the JTS installer "
            "(bash scripts/deploy-to-pi.sh)",
            reason=REASON_CROSSOVER_UNIT_MISSING,
        )

    # systemd-analyze is absent on dev hosts; a parse probe that cannot run must
    # not produce a false warning.
    if shutil.which("systemd-analyze") is None:
        return CheckResult(
            label, "skipped",
            f"installed ({unit}); systemd-analyze unavailable, parse unchecked",
            reason=REASON_CROSSOVER_UNIT_UNVERIFIED,
        )
    verify = run(["systemd-analyze", "verify", unit])
    if verify.returncode != 0:
        detail = (verify.stderr or verify.stdout or "").strip().replace("\n", " ")
        return CheckResult(
            label, "warn",
            f"{unit} failed systemd-analyze verify: {detail[:200]}",
            reason=REASON_CROSSOVER_UNIT_INVALID,
        )
    return CheckResult(
        label, "ok", f"installed + parseable ({unit}), INERT until armed",
    )
