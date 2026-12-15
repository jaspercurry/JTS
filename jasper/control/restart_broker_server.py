# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The restart broker's server: the Unix socket jasper-control serves and its
request handler. The verb map, the unit and peer allow-lists and the client
door live in :mod:`jasper.platform.restart_broker`."""
from __future__ import annotations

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

from jasper.platform.log_event import log_event
from jasper.platform.restart_broker import (
    ALLOWED_VERBS,
    BROKER_CLIENT_USERS,
    DEFAULT_SOCKET_PATH,
    POWER_VERBS,
    SELF_UNIT,
    _build_argv,
    _clamp_exec_timeout,
    _normalize_unit,
    _power_verb_uids,
    _spawn_detached,
    _unit_allowed_for_verb,
)

logger = logging.getLogger(__name__)
_MAX_REQUEST_BYTES = 4096


def _run_systemctl_request(
    verb: str,
    units: list[str],
    *,
    no_block: bool,
    exec_timeout: float,
) -> tuple[int | None, str, bool]:
    """Execute a validated request and return ``(rc, stderr, deferred)``.
    ``rc=None`` means the action was queued detached — a control self-restart,
    or a power verb — and cannot be confirmed without risking the broker dying
    before it replies.

    Restarting jasper-control from inside jasper-control is special: a single
    ``systemctl restart voice control mux`` can kill the broker before systemd
    has queued the later units. Queue non-self units first, then fire the
    control restart as a detached no-block command so the broker can answer.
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


def _allowed_uids() -> set[int]:
    """The set of uids permitted to drive the broker — root plus whichever JTS
    service users currently exist on the host."""
    uids = {0}
    for name in BROKER_CLIENT_USERS:
        try:
            uids.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            continue
    return uids


# SO_PEERCRED is Linux-only (the broker runs on the Pi). Resolve it once;
# on a platform without it (a macOS dev box) peer-cred auth can't work, so the
# handler fail-closes rather than crashing the worker thread.
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", None)


def _peer_cred(conn: socket.socket) -> tuple[int, int, int]:
    """Return ``(pid, uid, gid)`` of the connected peer via SO_PEERCRED."""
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
        # A power verb is also `deferred` (spawned detached, unconfirmable)
        # but it never restarts jasper-control itself — reserve the
        # `self_deferred` field for the actual self-unit-restart case so it
        # is not a misnomer for reboot/poweroff replies.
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
    # One thread per connection (restarts are rare); threads die with the
    # daemon process, so they need not block jasper-control shutdown.
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.exception("restart broker handler crashed")


def start_broker(socket_path: str | None = None) -> _BrokerServer | None:
    """Bind the broker UDS (0660) and serve it on a daemon thread.

    Returns the server (so callers can ``shutdown()`` it) or ``None`` if
    binding failed. Binding failure is non-fatal and logged: jasper-control's
    other surfaces (volume, /state, supervisors) must keep running even if the
    broker can't come up — the wizards degrade to their existing fail-soft
    "restart didn't happen, logged" behaviour.

    ``socket_path`` defaults to :data:`DEFAULT_SOCKET_PATH` resolved at CALL
    time. Spelling it as a ``None`` sentinel rather than a default argument
    value is deliberate: a default is bound once at def time, so rebinding the
    module attribute would not reach it.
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
