# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Privileged restart broker: the mediated systemctl door for non-root daemons.

Security: SO_PEERCRED uid check, 0660 socket, a closed verb map, and a unit
allowlist the polkit grant is tested against; no enable/disable verb, because
manage-unit-files cannot be unit-scoped. Not brokered by design: read-only
probes, jasper-control's own calls, root oneshots. The root fallback re-checks
the same allowlists. Wire: one newline-delimited JSON request and response.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import pwd
import socket
import subprocess
import threading
from typing import Any

from jasper.platform import source_intent_units
from jasper.platform.log_event import log_event
from jasper.platform.service_units import (
    AEC_BRIDGE_SERVICE,
    AEC_RECONCILE_SERVICE,
    AUDIO_HARDWARE_RECONCILE_UNIT,
    CAMILLA_SERVICE,
    FANIN_SERVICE,
    OUTPUTD_SERVICE,
    JASPER_VOICE_SERVICE,
    LIBRESPOT_SERVICE,
    SHAIRPORT_SYNC_SERVICE,
    USBGADGET_SERVICE,
)
from jasper.platform.source_intent_units import (
    RECONCILE_UNIT as SOURCE_INTENT_RECONCILE_UNIT,
    RECONCILE_BROKER_TIMEOUT_SECONDS as _SOURCE_INTENT_EXEC_TIMEOUT_CEILING_SEC,
    USB_COUPLING_UNIT,
    unit_action_timeout_sec,
)

logger = logging.getLogger(__name__)
SELF_UNIT = "jasper-control.service"

# The broker socket. jasper-control declares RuntimeDirectory=jasper-control,
# so /run/jasper-control exists owned by the unit's user. Overridable for
# tests / headless runs.
DEFAULT_SOCKET_PATH = os.environ.get(
    "JASPER_RESTART_BROKER_SOCKET", "/run/jasper-control/restart.sock",
)

# SINGLE SOURCE OF TRUTH for the units the BROKER will act on — not a census of
# every unit the daemons touch (see the not-brokered list in the module
# docstring). The polkit rule grants the jasper-control user manage-units for
# exactly this set, so the two never drift. Keep entries fully-qualified
# (".service"); the broker normalizes bare names before checking.
MANAGED_UNITS = frozenset({
    # Tier-A daemons (debug-restart, /speaker rename, /rooms, /voice, /spotify)
    JASPER_VOICE_SERVICE,
    "jasper-control.service",
    "jasper-web.service",
    "jasper-mux.service",
    "jasper-input.service",
    # Audio chain + reconcilers (control endpoints / supervisors)
    AEC_BRIDGE_SERVICE,
    "jasper-aec-init.service",
    AEC_RECONCILE_SERVICE,
    "jasper-grouping-reconcile.service",
    "jasper-grouping-reconcile-trailing.service",
    CAMILLA_SERVICE,
    OUTPUTD_SERVICE,
    # jasper.route.coupling restarts fan-in to apply a coupling or
    # USB-combo flip; keep this allowlist in step with the polkit grant.
    FANIN_SERVICE,
    # Root oneshot that captures `jasper-doctor --probe --json` at full fidelity for the
    # /system/diagnostics card — the non-root jasper-control `systemctl start`s
    # it via its polkit manage-units grant.
    "jasper-doctor-json.service",
    # AirPlay / Spotify / USB renderers (/sources, /airplay, mux, correction)
    SHAIRPORT_SYNC_SERVICE,
    "nqptp.service",
    LIBRESPOT_SERVICE,
    "jasper-usbsink.service",
    # The UAC2 host-volume observer. jasper.local_sources.registry declares it a
    # USB-sink runtime/park/audio-refresh unit, so every restart path the
    # registry drives (dashboard audio refresh, follower parking) targets it.
    "jasper-usbsink-volume.service",
    # Durable, naturally-debounced USB microphone descriptor/producer apply.
    # jasper-control restarts it after persisting intent; the root oneshot owns
    # the delayed recompose so an in-process timer cannot be lost on exit.
    "jasper-usbmic-apply.service",
    # The relay itself (distinct from -apply above). /speaker rename's
    # post-gadget-rebuild refresh try-restarts this directly, the same
    # jasper-fanin incident repeating one unit over: never brokered before,
    # so it was missing here even though jasper-web (non-root) needs it.
    "jasper-usbmic.service",
    # jasper-usbgadget owns the hardware-gated composite ConfigFS gadget
    # (default-on USB network + wizard-toggled USB audio). The root coordinator restarts
    # it to recompose the audio function after source/role changes; /speaker
    # restarts it so the name-patch reruns. Replaces the deleted
    # jasper-usbsink-init.service.
    USBGADGET_SERVICE,
    # Bluetooth stack (/speaker rename restarts the whole BT chain)
    "bluetooth.service",
    "bluealsa.service",
    "bluealsa-aplay.service",
    "bt-agent.service",
})

# Fixed root helpers that non-root clients may only *start*. These remain out
# of MANAGED_UNITS so Tier-B reconcilers are not generally brokerable; this is
# just enough for graph transitions to request a bounded reconciliation pass.
START_ONLY_UNITS = frozenset({
    AUDIO_HARDWARE_RECONCILE_UNIT,
    # Root oneshot that resolves the fan-in coupling + USB low-latency combo
    # (jasper.route.coupling_auto). Normally runs at boot/deploy, but the
    # /system USB-latency apply (jasper-control, non-root) starts it so the
    # saved mode lands now. Start-only: a client may kick a reconcile pass, not
    # stop/restart the reconciler (mirrors jasper-wifi-scan-repair).
    USB_COUPLING_UNIT,
    # Root oneshot that persists /sources enable/disable intent
    # (jasper.audio_routes.source_intent). enable/disable is manage-unit-files, which the
    # non-root broker deliberately cannot run (can't be unit-scoped; systemctl
    # restart consults it → would re-open restart-of-any-unit). So the /sources/
    # wizard (jasper-web, non-root) records intent in source_intent.env and
    # starts this helper to apply it. Start-only: jasper-web may kick a
    # persistence pass, not stop/restart the helper (mirrors
    # jasper-wifi-scan-repair). The helper enforces its own source-unit allowlist
    # internally; the broker/polkit only allow STARTING it.
    SOURCE_INTENT_RECONCILE_UNIT,
    "jasper-wifi-scan-repair.service",
    # Root oneshot that reserves BLE connection-event length on the live WiiM
    # Remote 2 link (jasper.accessories.wiim_remote_ce). BlueZ hardcodes CE length to
    # 0, which starves the remote's mic to ~24 % of realtime on a Pi Zero 2 W.
    # The reservation lives on the connection, so the non-root adapter task
    # (inside jasper-input) must re-request it on every reconnect. Start-only:
    # the adapter may kick one reservation pass, not stop/restart the helper
    # (mirrors jasper-wifi-scan-repair). The helper
    # takes NO argument identifying a connection — it enumerates live LE links
    # and cross-checks them against BlueZ itself, so the caller cannot aim it
    # at an unrelated Bluetooth device.
    "jasper-wiim-remote-ce.service",
    "jasper-xvf-firmware-update.service",
    # Root oneshot running the audible chip-AEC re-measurement
    # (jasper.cli.aec_commission). The non-root jasper-control starts it
    # directly (POST /aec/commission) under the polkit manage-units grant this
    # set derives; start-only for broker clients like every maintenance
    # oneshot here.
    "jasper-aec-commission.service",
})

# Service users permitted to call the broker (root is always permitted — the
# still-root clients, and operator debugging). Resolved fresh per request so a
# user created by a deploy works without restarting the broker.
BROKER_CLIENT_USERS = (
    "jasper-control",
    "jasper-web",
    "jasper-mux",
    "jasper-voice",
    "jasper-input",
)

# Closed verb vocabulary: verb -> (systemctl argv tail before units,
# whether --no-block is meaningful). The broker only ever runs one of these.
_VERB_ARGV: dict[str, tuple[list[str], bool]] = {
    "restart": (["restart"], True),
    "try-restart": (["try-restart"], True),
    "start": (["start"], True),
    "stop": (["stop"], True),
    "reset-failed": (["reset-failed"], False),
    "reboot": (["reboot"], False),
    "poweroff": (["poweroff"], False),
}
ALLOWED_VERBS = frozenset(_VERB_ARGV)

# The unit-less verbs: logind actions, not unit actions (polkit grants them as
# org.freedesktop.login1.*). Every other verb must name an allowlisted unit.
POWER_VERBS = frozenset({"reboot", "poweroff"})

# Each client leg waits past the exec bound so the broker can return a verdict.
_DEFAULT_EXEC_TIMEOUT_SEC = 30.0
# Ordinary broker actions retain the original hard ceiling.  One extended
# shape is a blocking start of exactly the source-intent coordinator: its
# finite systemd bound covers all four sources, bounded owner barriers,
# failed-unit resets, and fail-closed cleanup, and this root boundary must
# never truncate it. See jasper.platform.source_intent_units.RECONCILE_BROKER_TIMEOUT_SECONDS
# (imported above); tests/test_source_intent_systemd.py fails if this ceiling
# drops below the coordinator's broker bound, which is the direction that
# truncates a pass.
# Derive that exception from the already-normalized, validated request on the
# server; a client-supplied number alone never grants a longer broker thread.
_EXEC_TIMEOUT_CEILING_SEC = 120.0
_SOURCE_INTENT_RECONCILE_UNIT = SOURCE_INTENT_RECONCILE_UNIT
_CAMILLA_UNIT = CAMILLA_SERVICE
# Blocking single-unit requests whose target can legally outrun the ordinary
# ceiling, keyed per (unit, verb) so the 120 s backstop still governs every other
# request — including every other verb against these same units.
_EXTENDED_EXEC_TIMEOUT_CEILING_SEC: dict[tuple[str, str], float] = {
    (_SOURCE_INTENT_RECONCILE_UNIT, "start"): _SOURCE_INTENT_EXEC_TIMEOUT_CEILING_SEC,
    (_CAMILLA_UNIT, "start"): source_intent_units._CAMILLA_START_TIMEOUT_SEC,
    (USB_COUPLING_UNIT, "start"): unit_action_timeout_sec(USB_COUPLING_UNIT, "start"),
}


def _clamp_exec_timeout(
    raw: Any,
    *,
    verb: str,
    units: list[str],
    no_block: bool,
) -> float:
    ceiling = _EXEC_TIMEOUT_CEILING_SEC
    if not no_block and len(units) == 1:
        # An exemption is per (unit, verb) and only for a blocking single-unit
        # request; a batch or a --no-block kick keeps the ordinary ceiling.
        ceiling = _EXTENDED_EXEC_TIMEOUT_CEILING_SEC.get((units[0], verb), ceiling)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_EXEC_TIMEOUT_SEC
    return min(max(value, 1.0), ceiling)


class BrokerUnavailable(RuntimeError):
    """The restart broker socket could not be reached or did not answer."""


def _normalize_unit(unit: str) -> str:
    """Append the default ``.service`` suffix when a bare unit name is given,
    matching systemctl's own behaviour. ``jasper-voice`` -> ``jasper-voice.service``;
    a name that already carries a unit suffix (``.service``/``.socket``/...) is
    returned unchanged."""
    name = unit.strip()
    if "." not in name.rsplit("/", 1)[-1]:
        return name + ".service"
    return name


def _build_argv(verb: str, units: list[str], *, no_block: bool) -> list[str]:
    """Build the fixed systemctl argv for a validated verb + units. Raises
    KeyError for an unknown verb (callers validate first)."""
    tail, supports_no_block = _VERB_ARGV[verb]
    argv = ["systemctl", *tail]
    if no_block and supports_no_block:
        argv.append("--no-block")
    argv.extend(units)
    return argv


def _journal_detached_result(
    proc: subprocess.Popen[str], verb: str, units_label: str,
) -> None:
    """Journal a detached spawn's verdict once it lands. The reply already went
    out as ``queued_unconfirmed``, so this is the only record a denial (polkit,
    logind) ever gets; a spawn that succeeds takes the box or the broker down
    before it reports, so in practice only failures reach the log.

    Only the exit status decides. A *successful* ``systemctl reboot`` under
    jasper-control's polkit grant still prints "Failed to set wall message,
    ignoring: Interactive authentication required." on stderr and exits 0 —
    the grant covers login1.reboot, not login1.set-wall-message — so gating
    on stderr would journal a WARNING on every healthy reboot.

    Bounded by the broker's own ordinary ceiling
    (:data:`_EXEC_TIMEOUT_CEILING_SEC`) -- this thread is daemon=True and the
    broker never blocks on it, but a child wedged forever (rather than merely
    failing) would otherwise leak the thread silently instead of leaving a
    journal line.
    """
    try:
        _, err = proc.communicate(timeout=_EXEC_TIMEOUT_CEILING_SEC)
    except subprocess.TimeoutExpired:
        proc.kill()
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            proc.communicate()
        log_event(
            logger, "restart_broker.deferred_reap_timeout", verb=verb,
            units=units_label, timeout=_EXEC_TIMEOUT_CEILING_SEC,
            level=logging.WARNING,
        )
        return
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    if proc.returncode == 0:
        return
    log_event(
        logger, "restart_broker.deferred_failed", verb=verb,
        units=units_label, rc=proc.returncode,
        detail=(err or "").strip()[:200],
        level=logging.WARNING,
    )


def _spawn_detached(argv: list[str], *, verb: str, units_label: str) -> None:
    """Fire a systemctl call the broker must not wait on — the transition it
    starts can kill the broker before it has answered. The rc can never reach
    the caller, so stderr goes to a reaper thread instead of DEVNULL."""
    proc = subprocess.Popen(  # unbounded: bounded by _journal_detached_result's communicate(timeout=_EXEC_TIMEOUT_CEILING_SEC)
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        close_fds=True,
    )
    try:
        threading.Thread(
            target=_journal_detached_result,
            args=(proc, verb, units_label),
            daemon=True,
        ).start()
    except RuntimeError:
        # Out of threads: the spawn already happened and must not be retried,
        # so drop the pipe and lose only the journal line.
        if proc.stderr is not None:
            proc.stderr.close()


def _unit_allowed_for_verb(unit: str, verb: str) -> bool:
    return unit in MANAGED_UNITS or (verb == "start" and unit in START_ONLY_UNITS)


def _power_verb_uids() -> tuple[int, ...]:
    """Uids that may ask for a POWER_VERB: root and the ``jasper-control``
    service account. polkit grants org.freedesktop.login1.reboot/power-off to
    the jasper-control user alone (deploy/polkit/49-jasper-control.rules), so
    neither the broker's other peers nor manage_units' dead-broker fallback
    may borrow it. Resolved by name (not the caller's own euid) so this set
    means the same thing whether it checks a connecting peer's credentials or
    the current process's own identity."""
    uids = [0]
    try:
        uids.append(pwd.getpwnam("jasper-control").pw_uid)
    except KeyError:
        pass
    return tuple(uids)


# ---------------------------------------------------------------- client side


def request_restart(
    *units: str,
    verb: str = "restart",
    reason: str = "",
    no_block: bool = True,
    timeout: float = 5.0,
    socket_path: str | None = None,
) -> dict[str, Any]:
    """Ask the broker to run one closed-vocabulary systemctl action.

    Returns the broker's response dict (always carries ``ok``). Raises
    :class:`BrokerUnavailable` if the socket can't be reached or the broker
    doesn't answer with a parseable line — callers that want best-effort
    behaviour should use :func:`manage_units` instead.

    ``socket_path`` defaults to :data:`DEFAULT_SOCKET_PATH` resolved at CALL
    time. Spelling it as a ``None`` sentinel rather than a default argument
    value is deliberate: a default is bound once at def time, so rebinding the
    module attribute would not reach it — which silently sent every
    :func:`manage_units` call to the import-time path regardless.
    """
    if socket_path is None:
        socket_path = DEFAULT_SOCKET_PATH
    payload = json.dumps({
        "verb": verb,
        "units": [_normalize_unit(u) for u in units],
        "reason": reason,
        "no_block": no_block,
        # The broker bounds its systemctl call to this; we wait a little
        # longer on the socket (below) so its verdict always reaches us.
        "exec_timeout": timeout,
    })
    buf = b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout + source_intent_units._CLIENT_SOCKET_MARGIN_SEC)
            sock.connect(socket_path)
            # The broker answers its two pre-auth rejections from the peer
            # credentials alone, so it can reply and close before this send
            # completes — and its reply is already queued on our side when
            # that happens. Raising here without looking would turn
            # "unauthorized peer" into "broken pipe" and leave the journal's
            # event=restart_broker.denied line as the only evidence of why
            # (measured: 6% of denials under 8-wide load on a Pi 5, 0% idle).
            # So remember the send failure and go read the answer first.
            #
            # Exactly the two "peer already closed on us" errors, not
            # OSError. A peer that has fully closed makes the read below
            # return at once, whereas a send that TIMED OUT would buy a
            # second full socket deadline on top of the first — settimeout is
            # per-operation — and the source-intent budget has no room for
            # it: 2567 s + a 5 s margin, doubled, is 5144 s against nginx's
            # derived proxy_read_timeout of 5700s.
            #
            # The honest cost of narrowing: a send failing ENOBUFS under
            # memory pressure could in principle have an answer waiting and
            # will not salvage it. That degrades to the pre-existing symptom
            # (a transport error instead of the denial), never to a new
            # failure, and it is not worth re-opening the timeout hole for.
            send_error: OSError | None = None
            try:
                sock.sendall((payload + "\n").encode("utf-8"))
            except (BrokenPipeError, ConnectionResetError) as exc:
                send_error = exc
            try:
                while b"\n" not in buf and len(buf) < 8192:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            except OSError:
                if send_error is None:
                    raise  # an ordinary read failure, reported as always
                buf = b""  # nothing legible arrived; the send error is the story
            if send_error is not None and not buf:
                raise send_error
    except (OSError, socket.timeout) as exc:
        raise BrokerUnavailable(str(exc)) from exc
    line = buf.split(b"\n", 1)[0].strip()
    if not line:
        raise BrokerUnavailable("empty broker response")
    try:
        resp = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BrokerUnavailable(f"invalid broker response: {exc}") from exc
    if not isinstance(resp, dict):
        raise BrokerUnavailable("broker response was not an object")
    return resp


def _direct_systemctl(
    verb: str, units: list[str], *, no_block: bool, timeout: float,
) -> dict[str, Any]:
    """Run the action directly (root fallback). Mirrors the broker's result
    shape so callers can't tell which path executed."""
    if verb not in ALLOWED_VERBS:
        log_event(
            logger, "restart_broker.denied", reason="verb",
            verb=repr(verb), level=logging.WARNING,
        )
        return {"ok": False, "error": f"unknown verb {verb!r}"}
    if verb in POWER_VERBS and units:
        log_event(
            logger, "restart_broker.denied", reason="unit",
            verb=verb, units=",".join(units), level=logging.WARNING,
        )
        return {"ok": False, "error": f"{verb} takes no units"}
    units = [_normalize_unit(u) for u in units]
    bad = [u for u in units if not _unit_allowed_for_verb(u, verb)]
    if bad:
        log_event(
            logger, "restart_broker.denied", reason="unit",
            verb=verb, units=",".join(bad), level=logging.WARNING,
        )
        return {"ok": False, "error": f"unit(s) not in allowlist: {','.join(bad)}"}
    argv = _build_argv(verb, units, no_block=no_block)
    try:
        if verb in POWER_VERBS:
            _spawn_detached(argv, verb=verb, units_label="-")
            return {"ok": True, "action": verb, "units": [], "rc": None, "stderr": ""}
        proc = subprocess.run(
            argv, check=False, timeout=timeout,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": proc.returncode == 0,
        "action": verb,
        "units": units,
        "rc": proc.returncode,
        "stderr": (proc.stderr or "").strip()[:500] if proc.returncode != 0 else "",
    }


def manage_units(
    *units: str,
    verb: str = "restart",
    reason: str = "",
    no_block: bool = True,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Route a privileged unit action through the broker, best-effort.

    Never raises — returns a result dict with ``ok``. When the broker is
    unreachable, falls back to a direct ``systemctl`` (logged loudly) if this
    process is still root or the verb is a power verb. A non-root client has
    no unit-verb fallback, so for those the broker is the only path.
    """
    if not units and verb not in POWER_VERBS:
        return {"ok": True, "action": verb, "units": []}
    label = ",".join(units) or "-"
    try:
        resp = request_restart(
            *units, verb=verb, reason=reason, no_block=no_block, timeout=timeout,
        )
    except BrokerUnavailable as exc:
        # A power verb keeps the direct path for the non-root jasper-control
        # specifically: the broker's bind failure is deliberately non-fatal
        # (jasper.control.server), and polkit grants login1 reboot/power-off
        # to jasper-control itself, the only caller that issues one. Any
        # OTHER non-root caller gets no fallback here either — mirrors the
        # broker's own peer-uid check for POWER_VERBS.
        if os.geteuid() == 0 or (
            verb in POWER_VERBS and os.geteuid() in _power_verb_uids()
        ):
            log_event(
                logger, "restart_broker.fallback_direct", verb=verb,
                units=label, error=str(exc), level=logging.WARNING,
            )
            normalized_units = [_normalize_unit(unit) for unit in units]
            direct_timeout = _clamp_exec_timeout(
                timeout,
                verb=verb,
                units=normalized_units,
                no_block=no_block,
            )
            return _direct_systemctl(
                verb,
                normalized_units,
                no_block=no_block,
                timeout=direct_timeout,
            )
        log_event(
            logger, "restart_broker.unavailable", verb=verb, units=label,
            error=str(exc), level=logging.ERROR,
        )
        return {"ok": False, "error": f"restart broker unavailable: {exc}"}
    if not resp.get("ok"):
        log_event(
            logger, "restart_broker.client_error", verb=verb, units=label,
            error=str(resp.get("error") or f"rc={resp.get('rc')}"),
            level=logging.WARNING,
        )
    return resp


def reset_then_manage(
    *units: str,
    verb: str = "restart",
    reason: str = "",
    no_block: bool = True,
    timeout: float = 5.0,
    reset_timeout: float = source_intent_units._RESET_TIMEOUT_SEC,
) -> dict[str, Any]:
    """The broker spelling of ``service_units.restart_for_change``: clear the
    units' failed state, then run ``verb``. Only for a changed config or
    hardware; a failure path calls :func:`manage_units` (ADR-0487 decision 6).
    Only the ACTION's result is returned — a failed reset (including a denied
    or already-GC'd reset, #3237) is logged and discarded, never reported as a
    failed action.
    ``reset_timeout`` bounds the reset exec; each leg also pays a socket margin.
    """
    reset = manage_units(
        *units, verb="reset-failed", reason=reason, no_block=False, timeout=reset_timeout,
    )
    if not reset.get("ok"):
        log_event(
            logger, "restart_broker.reset_failed_skipped", verb=verb,
            units=",".join(units), reason=reason,
            error=str(reset.get("error") or f"rc={reset.get('rc')}"),
            level=logging.WARNING,
        )
    return manage_units(
        *units, verb=verb, reason=reason, no_block=no_block, timeout=timeout,
    )
