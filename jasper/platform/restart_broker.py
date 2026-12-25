# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Privileged restart broker: the mediated systemctl door for non-root daemons.

Security: SO_PEERCRED uid check, 0660 socket, a closed verb map, and a unit
allowlist the polkit grant is tested against. No enable/disable verb, because
manage-unit-files cannot be unit-scoped. Not brokered: read-only probes and root
oneshots. The root fallback re-checks the same allowlists. Wire: one
newline-delimited JSON request and response.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import pwd
import socket
import struct
import subprocess
import threading
from socketserver import StreamRequestHandler, ThreadingUnixStreamServer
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

# jasper-control declares RuntimeDirectory=jasper-control, so the directory exists
# owned by the unit's user.
DEFAULT_SOCKET_PATH = "/run/jasper-control/restart.sock"

# The units the BROKER will act on; deploy/polkit/49-jasper-control.rules grants
# manage-units for exactly this set plus START_ONLY_UNITS. Keep entries
# fully-qualified (".service").
MANAGED_UNITS = frozenset({
    # Daemons (debug restart, /speaker rename, /rooms, /voice, /spotify)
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
    CAMILLA_SERVICE,
    OUTPUTD_SERVICE,
    # jasper.route.coupling restarts fan-in to apply a coupling or USB-combo flip.
    FANIN_SERVICE,
    # Root oneshot that captures `jasper-doctor --probe --json` for the
    # /system/diagnostics card.
    "jasper-doctor-json.service",
    # AirPlay / Spotify / USB renderers (/sources, /airplay, mux, correction)
    SHAIRPORT_SYNC_SERVICE,
    "nqptp.service",
    LIBRESPOT_SERVICE,
    "jasper-usbsink.service",
    # jasper.local_sources.registry declares it a USB-sink runtime unit, so every
    # restart path the registry drives targets it.
    "jasper-usbsink-volume.service",
    # jasper-control restarts it after persisting intent; the root oneshot owns the
    # delayed recompose, so an in-process timer cannot be lost on exit.
    "jasper-usbmic-apply.service",
    # The relay itself: /speaker rename try-restarts it after a gadget rebuild.
    "jasper-usbmic.service",
    # The composite ConfigFS gadget: the root coordinator restarts it after
    # source/role changes, /speaker so the name-patch reruns.
    USBGADGET_SERVICE,
    # Bluetooth stack (/speaker rename restarts the whole BT chain)
    "bluetooth.service",
    "bluealsa.service",
    "bluealsa-aplay.service",
    "bt-agent.service",
})

# Fixed root helpers that a broker client may only *start*.
START_ONLY_UNITS = frozenset({
    AUDIO_HARDWARE_RECONCILE_UNIT,
    # Resolves the fan-in coupling + USB low-latency combo
    # (jasper.route.coupling_auto); the /system USB-latency apply starts it so the
    # saved mode lands now.
    USB_COUPLING_UNIT,
    # Persists /sources enable/disable intent. jasper-web cannot enable or disable:
    # manage-unit-files cannot be unit-scoped, so granting it would open every unit.
    # It records intent in source_intent.env and starts this helper, which enforces
    # its own source-unit allowlist.
    SOURCE_INTENT_RECONCILE_UNIT,
    "jasper-wifi-scan-repair.service",
    # Reserves BLE connection-event length on the live WiiM Remote 2 link. BlueZ
    # hardcodes CE length to 0, which starves the remote's mic to ~24 % of realtime
    # on a Pi Zero 2 W, and the reservation lives on the connection, so jasper-input
    # must re-request it on every reconnect. The helper takes NO connection
    # argument: it cross-checks live LE links against BlueZ, so the caller cannot
    # aim it at an unrelated device.
    "jasper-wiim-remote-ce.service",
    "jasper-xvf-firmware-update.service",
    # The audible chip-AEC re-measurement (jasper.cli.aec_commission), for POST
    # /aec/commission.
    "jasper-aec-commission.service",
})

# Service users permitted to call the broker, besides root. Resolved per request, so
# a user created by a deploy works without restarting the broker.
BROKER_CLIENT_USERS = (
    "jasper-control",
    "jasper-web",
    "jasper-mux",
    "jasper-voice",
    "jasper-input",
)

# verb -> (systemctl argv tail before units, whether --no-block is meaningful). The
# broker runs nothing else.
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

# logind actions, which polkit grants as org.freedesktop.login1.*. Every other verb
# must name an allowlisted unit.
POWER_VERBS = frozenset({"reboot", "poweroff"})

# Each client leg waits past the exec bound so the broker can return a verdict.
_DEFAULT_EXEC_TIMEOUT_SEC = 30.0
# The backstop for ordinary actions. An exception comes from the server's own
# validated request (unit, verb), never from a client-supplied number alone.
_EXEC_TIMEOUT_CEILING_SEC = 120.0
_SOURCE_INTENT_RECONCILE_UNIT = SOURCE_INTENT_RECONCILE_UNIT
_CAMILLA_UNIT = CAMILLA_SERVICE
# Blocking single-unit requests whose target can legally outrun that ceiling. This
# boundary must never truncate a source-intent pass; see
# jasper.platform.source_intent_units.RECONCILE_BROKER_TIMEOUT_SECONDS.
_EXTENDED_EXEC_TIMEOUT_CEILING_SEC: dict[tuple[str, str], float] = {
    (_SOURCE_INTENT_RECONCILE_UNIT, "start"): _SOURCE_INTENT_EXEC_TIMEOUT_CEILING_SEC,
    (_CAMILLA_UNIT, "start"): source_intent_units._CAMILLA_START_TIMEOUT_SEC,
    (USB_COUPLING_UNIT, "start"): unit_action_timeout_sec(USB_COUPLING_UNIT, "start"),
}
_MAX_REQUEST_BYTES = 4096


def _clamp_exec_timeout(
    raw: Any,
    *,
    verb: str,
    units: list[str],
    no_block: bool,
) -> float:
    ceiling = _EXEC_TIMEOUT_CEILING_SEC
    if not no_block and len(units) == 1:
        # A batch or a --no-block kick keeps the ordinary ceiling.
        ceiling = _EXTENDED_EXEC_TIMEOUT_CEILING_SEC.get((units[0], verb), ceiling)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_EXEC_TIMEOUT_SEC
    return min(max(value, 1.0), ceiling)


class BrokerUnavailable(RuntimeError):
    """The restart broker socket could not be reached or did not answer."""


def _normalize_unit(unit: str) -> str:
    """Append the default ``.service`` suffix to a bare unit name, as systemctl
    does."""
    name = unit.strip()
    if "." not in name.rsplit("/", 1)[-1]:
        return name + ".service"
    return name


def _build_argv(verb: str, units: list[str], *, no_block: bool) -> list[str]:
    """The fixed systemctl argv. KeyError for an unknown verb (callers validate
    first)."""
    tail, supports_no_block = _VERB_ARGV[verb]
    argv = ["systemctl", *tail]
    if no_block and supports_no_block:
        argv.append("--no-block")
    argv.extend(units)
    return argv


def _journal_detached_result(
    proc: subprocess.Popen[str], verb: str, units_label: str,
) -> None:
    """Journal a detached spawn's verdict once it lands: the reply already went out
    as ``queued_unconfirmed``, so this is the only record a denial ever gets.

    Only the exit status decides. A *successful* ``systemctl reboot`` under
    jasper-control's polkit grant still prints "Failed to set wall message,
    ignoring: Interactive authentication required." on stderr and exits 0 (the
    grant covers login1.reboot, not login1.set-wall-message), so gating on stderr
    would journal a WARNING on every healthy reboot.

    Bounded, so a wedged child leaves a journal line instead of a leaked thread.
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
    """Fire a systemctl call the broker must not wait on: the transition it starts
    can kill the broker before it has answered. stderr goes to a reaper thread."""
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
        # Out of threads: the spawn already happened and must not be retried, so
        # lose only the journal line.
        if proc.stderr is not None:
            proc.stderr.close()


def _run_systemctl_request(
    verb: str,
    units: list[str],
    *,
    no_block: bool,
    exec_timeout: float,
) -> tuple[int | None, str, bool]:
    """Execute a validated request and return ``(rc, stderr, deferred)``.
    ``rc=None`` means the action was queued detached and cannot be confirmed.

    A restart that includes jasper-control itself can kill the broker before
    systemd has queued the later units. Queue the other units first, then fire the
    control restart detached so the broker can answer.
    """
    if verb in POWER_VERBS:
        _spawn_detached(
            _build_argv(verb, units, no_block=False), verb=verb, units_label="-",
        )
        return None, "", True

    if verb == "restart" and SELF_UNIT in units:
        non_self_units = [u for u in units if u != SELF_UNIT]
        if non_self_units:
            first = subprocess.run(
                _build_argv(verb, non_self_units, no_block=no_block),
                check=False,
                timeout=exec_timeout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            if first.returncode != 0:
                return first.returncode, (first.stderr or "").strip(), False

        _spawn_detached(
            _build_argv(verb, [SELF_UNIT], no_block=True),
            verb=verb,
            units_label=SELF_UNIT,
        )
        return None, "", True

    proc = subprocess.run(
        _build_argv(verb, units, no_block=no_block),
        check=False,
        timeout=exec_timeout,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc.returncode, (proc.stderr or "").strip(), False


def _unit_allowed_for_verb(unit: str, verb: str) -> bool:
    return unit in MANAGED_UNITS or (verb == "start" and unit in START_ONLY_UNITS)


def _allowed_uids() -> set[int]:
    """Root plus whichever JTS service users exist on the host."""
    uids = {0}
    for name in BROKER_CLIENT_USERS:
        try:
            uids.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            continue
    return uids


def _power_verb_uids() -> tuple[int, ...]:
    """Uids that may ask for a POWER_VERB: root and ``jasper-control``. polkit
    grants org.freedesktop.login1.reboot/power-off to the jasper-control user alone,
    so neither the broker's other peers nor manage_units' dead-broker fallback may
    borrow it. Resolved by name, because the set checks a connecting peer as well
    as the current process."""
    uids = [0]
    try:
        uids.append(pwd.getpwnam("jasper-control").pw_uid)
    except KeyError:
        pass
    return tuple(uids)


# SO_PEERCRED is Linux-only; without it the handler fail-closes.
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", None)


def _peer_cred(conn: socket.socket) -> tuple[int, int, int]:
    """``(pid, uid, gid)`` of the connected peer."""
    if _SO_PEERCRED is None:
        raise OSError("SO_PEERCRED is unsupported on this platform")
    raw = conn.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, gid = struct.unpack("3i", raw)
    return pid, uid, gid


class _BrokerHandler(StreamRequestHandler):
    timeout = 5.0  # socket read timeout; a stalled client can't pin a thread

    def handle(self) -> None:  # noqa: D401
        try:
            pid, uid, _gid = _peer_cred(self.connection)
        except OSError as exc:
            self._reply({"ok": False, "error": f"peercred unavailable: {exc}"})
            return

        if uid not in _allowed_uids():
            log_event(
                logger, "restart_broker.denied", reason="peer_uid",
                peer_uid=uid, peer_pid=pid, level=logging.WARNING,
            )
            self._reply({"ok": False, "error": "unauthorized peer"})
            return

        try:
            raw = self.rfile.readline(_MAX_REQUEST_BYTES + 1)
        except OSError as exc:
            self._reply({"ok": False, "error": f"read failed: {exc}"})
            return
        if len(raw) > _MAX_REQUEST_BYTES:
            self._reply({"ok": False, "error": "request too large"})
            return
        try:
            req = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._reply({"ok": False, "error": "invalid json request"})
            return
        if not isinstance(req, dict):
            self._reply({"ok": False, "error": "request must be a JSON object"})
            return

        verb = req.get("verb")
        if verb not in ALLOWED_VERBS:
            log_event(
                logger, "restart_broker.denied", reason="verb",
                verb=repr(verb), peer_uid=uid, peer_pid=pid,
                level=logging.WARNING,
            )
            self._reply({"ok": False, "error": f"unknown verb {verb!r}"})
            return

        raw_units = req.get("units")
        if verb in POWER_VERBS:
            if uid not in _power_verb_uids():
                log_event(
                    logger, "restart_broker.denied", reason="power_verb_peer_uid",
                    verb=verb, peer_uid=uid, peer_pid=pid, level=logging.WARNING,
                )
                self._reply({"ok": False, "error": f"{verb} not permitted for peer"})
                return
            if raw_units:
                self._reply({"ok": False, "error": f"{verb} takes no units"})
                return
            raw_units = []
        elif (
            not isinstance(raw_units, list)
            or not raw_units
            or not all(isinstance(u, str) for u in raw_units)
        ):
            self._reply(
                {"ok": False, "error": "units must be a non-empty list of strings"},
            )
            return
        units = [_normalize_unit(u) for u in raw_units]
        units_label = ",".join(units) or "-"
        bad = [u for u in units if not _unit_allowed_for_verb(u, verb)]
        if bad:
            log_event(
                logger, "restart_broker.denied", reason="unit",
                verb=verb, units=",".join(bad), peer_uid=uid, peer_pid=pid,
                level=logging.WARNING,
            )
            self._reply(
                {"ok": False, "error": f"unit(s) not in allowlist: {','.join(bad)}"},
            )
            return

        reason = str(req.get("reason") or "")
        no_block = bool(req.get("no_block", True))
        exec_timeout = _clamp_exec_timeout(
            req.get("exec_timeout"),
            verb=verb,
            units=units,
            no_block=no_block,
        )
        log_event(
            logger, "restart_broker.request", verb=verb,
            units=units_label, reason=reason or "-",
            peer_uid=uid, peer_pid=pid, no_block=no_block,
            exec_timeout=exec_timeout,
        )
        try:
            rc, err, deferred = _run_systemctl_request(
                verb, units, no_block=no_block, exec_timeout=exec_timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log_event(
                logger, "restart_broker.exec_failed", verb=verb,
                units=units_label, error=str(exc), level=logging.WARNING,
            )
            self._reply({"ok": False, "error": f"systemctl invocation failed: {exc}"})
            return
        if deferred:
            log_event(
                logger, "restart_broker.deferred", verb=verb,
                units=units_label, result="queued_unconfirmed",
            )
        queued_unconfirmed = deferred and rc is None
        # A power verb is deferred too, but it does not restart jasper-control.
        self_deferred = deferred and verb not in POWER_VERBS
        if rc is not None and rc != 0:
            log_event(
                logger, "restart_broker.exec_nonzero", verb=verb,
                units=units_label, rc=rc, detail=err[:200],
                level=logging.WARNING,
            )
        self._reply({
            "ok": queued_unconfirmed or rc == 0,
            "action": verb,
            "units": units,
            "rc": rc,
            "stderr": err[:500] if rc is not None and rc != 0 else "",
            "self_deferred": self_deferred,
            "confirmed": not queued_unconfirmed,
            "status": "queued_unconfirmed" if queued_unconfirmed else "confirmed",
        })

    def _reply(self, payload: dict[str, Any]) -> None:
        try:
            self.wfile.write((json.dumps(payload) + "\n").encode("utf-8"))
        except OSError:
            pass  # client hung up; nothing actionable


class _BrokerServer(ThreadingUnixStreamServer):
    # Daemon threads, so they do not block jasper-control shutdown.
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.exception("restart broker handler crashed")


def start_broker(socket_path: str | None = None) -> _BrokerServer | None:
    """Bind the broker UDS (0660) and serve it on a daemon thread.

    Returns ``None`` if binding failed: non-fatal and logged, because
    jasper-control's other surfaces (volume, /state, supervisors) must keep running
    without the broker.
    """
    if socket_path is None:
        socket_path = DEFAULT_SOCKET_PATH
    parent = os.path.dirname(socket_path)
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            os.unlink(socket_path)
        except FileNotFoundError:
            pass
        server = _BrokerServer(socket_path, _BrokerHandler)
        os.chmod(socket_path, 0o660)
    except OSError as exc:
        log_event(
            logger, "restart_broker.bind_failed", path=socket_path,
            error=str(exc), level=logging.WARNING,
        )
        return None
    threading.Thread(
        target=server.serve_forever, name="restart-broker", daemon=True,
    ).start()
    log_event(logger, "restart_broker.listening", path=socket_path)
    return server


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
    :class:`BrokerUnavailable` if the socket can't be reached or the answer is not a
    parseable line. ``socket_path`` is a ``None`` sentinel because a default
    argument is bound once at def time, so rebinding the module attribute would not
    reach it.
    """
    if socket_path is None:
        socket_path = DEFAULT_SOCKET_PATH
    payload = json.dumps({
        "verb": verb,
        "units": [_normalize_unit(u) for u in units],
        "reason": reason,
        "no_block": no_block,
        # We wait a little longer on the socket (below), so the broker's verdict
        # always reaches us.
        "exec_timeout": timeout,
    })
    buf = b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout + source_intent_units._CLIENT_SOCKET_MARGIN_SEC)
            sock.connect(socket_path)
            # The broker answers its pre-auth rejections from the peer credentials
            # alone, so it can reply and close before this send completes, with the
            # reply already queued on our side. Raising here would turn
            # "unauthorized peer" into "broken pipe" (measured: 6% of denials under
            # 8-wide load on a Pi 5, 0% idle), so read the answer first.
            #
            # Only the two "peer already closed" errors, not OSError: after those
            # the read returns at once, whereas a send that TIMED OUT would buy a
            # second full socket deadline, and doubling the 2567 s source-intent
            # budget would leave too little of nginx's 5700 s proxy_read_timeout.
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
                    raise
                buf = b""  # nothing legible arrived; report the send error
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
    """Run the action directly (root fallback), with the broker's result shape."""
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

    Never raises; returns a result dict with ``ok``. When the broker is unreachable
    it falls back to a direct ``systemctl`` if this process is root, or if the verb
    is a power verb and polkit lets this user run it.
    """
    if not units and verb not in POWER_VERBS:
        return {"ok": True, "action": verb, "units": []}
    label = ",".join(units) or "-"
    try:
        resp = request_restart(
            *units, verb=verb, reason=reason, no_block=no_block, timeout=timeout,
        )
    except BrokerUnavailable as exc:
        # polkit grants login1 reboot/power-off to jasper-control itself, so it
        # keeps a direct path when the broker's (non-fatal) bind failed.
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
    """The broker spelling of ``service_units.restart_for_change``: clear the units'
    failed state, then run ``verb``. Only for a changed config or hardware; a failure
    path calls :func:`manage_units` (ADR-0487 decision 6). Only the ACTION's result
    is returned: a failed reset (including a denied or already-GC'd one) is logged,
    never reported as a failed action.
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
