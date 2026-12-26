# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""HTTP control surface (stdlib ``ThreadingHTTPServer``) for local and
household-network clients.

Volume dispatch builds a fresh ``VolumeCoordinator`` per call from the persisted
volume state. Inbound volume observers run in jasper-mux (ADR-0455), not here.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import os
import signal
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, Callable

from jasper.platform.http_json import Refused, RequestFailureAnswer, answer_json
from jasper.platform.log_event import log_event
from jasper.platform import flight_recorder
from jasper.platform.logging_setup import configure_logging

if TYPE_CHECKING:
    from jasper.volume.volume_state import VolumeState

from jasper.camilla.config_contract import DEFAULT_CAMILLA_PORT
from ..identity.identity_state import management_read_allowed, mutating_request_allowed
from jasper.local_sources.music_sources import Source
from ..platform.control_client import CONTROL_PORT
from ..platform.status_socket import VOICE_CONTROL_SOCKET_PATH
from . import (
    grouping_supervisor,
    shairport_supervisor,
    system_supervisor,
)
from jasper.identity.install_profile import (
    STREAMBOX_INSTALL_PROFILE,
    Capability,
    install_profile_has_capability,
    read_install_profile,
)
from ..multiroom import household_credential
from . import reboot_record
from jasper.platform import restart_broker
from . import volume_ops as _volume_ops
from jasper.volume.volume_process import install_env_canonical_target_provider
from jasper.platform.watchdog import Heartbeat
from .audio_incidents import IncidentStore
from .ha_status_cache import HomeAssistantStatusCache
from .handlers._base import CONTROL_MAX_POST_BYTES
from .handlers.aec import AecRoutes
from .handlers.grouping import GroupingRoutes
from .handlers.measurement import MeasurementRoutes
from .handlers.system import SystemRoutes
from .handlers.voice import VoiceRoutes
from .handlers.volume import VolumeRoutes
from .peering_supervisor import start_peering_daemon_if_enabled, stop_peering_daemon
from .single_flight import SingleFlightTTLCache

logger = logging.getLogger(__name__)


# Each route names its body and the Capability an install profile must grant to
# be served it (None: every profile).
_RouteTable = dict[str, tuple[Callable[[Any], Any], Capability | None]]
_GET_ROUTES: _RouteTable = {
    "/healthz": (SystemRoutes._get_healthz, None),
    "/volume": (VolumeRoutes._get_volume, None),
    "/mic": (VoiceRoutes._get_mic, Capability.WAKE_DETECTION),
    "/source/state": (VolumeRoutes._get_source_state, None),
    "/aec": (AecRoutes._get_aec, Capability.WAKE_DETECTION),
    "/debug": (SystemRoutes._get_debug, None),
    "/state": (SystemRoutes._get_state, None),
    "/measurement": (MeasurementRoutes._get_measurement, None),
    "/grouping": (GroupingRoutes._get_grouping, None),
    "/system/snapshot": (SystemRoutes._get_system_snapshot, None),
    "/system/diagnostics": (SystemRoutes._get_system_diagnostics, None),
}
_POST_ROUTES: _RouteTable = {
    "/volume/adjust": (VolumeRoutes._post_volume_adjust, None),
    "/volume/set": (VolumeRoutes._post_volume_set, None),
    "/grouping/set": (GroupingRoutes._post_grouping_set, None),
    "/volume/mute": (VolumeRoutes._post_volume_mute, None),
    "/transport/toggle": (VolumeRoutes._post_transport, None),
    "/transport/next": (VolumeRoutes._post_transport, None),
    "/transport/previous": (VolumeRoutes._post_transport, None),
    "/source/select": (VolumeRoutes._post_source_select, None),
    "/session/start": (VoiceRoutes._post_session, None),
    "/session/end": (VoiceRoutes._post_session, None),
    "/cue/play": (VoiceRoutes._post_cue_play, None),
    "/mic/mute": (VoiceRoutes._post_mic_mute, Capability.WAKE_DETECTION),
    "/aec/usb-mic": (AecRoutes._post_aec_usb_mic, Capability.WAKE_DETECTION),
    "/aec/usb-mic-leg": (AecRoutes._post_aec_usb_mic_leg, Capability.WAKE_DETECTION),
    "/aec/firmware/update": (AecRoutes._post_aec_firmware_update, Capability.WAKE_DETECTION),
    "/aec/commission": (AecRoutes._post_aec_commission, Capability.WAKE_DETECTION),
    "/debug": (SystemRoutes._post_debug, None),
    "/system/usb-latency": (SystemRoutes._post_system_usb_latency, None),
    "/measurement/hold": (MeasurementRoutes._post_measurement_hold, None),
    "/measurement/release": (MeasurementRoutes._post_measurement_release, None),
    "/system/restart/voice": (SystemRoutes._post_restart_voice, None),
    "/system/restart/audio": (SystemRoutes._post_restart_audio, None),
    "/system/reboot": (SystemRoutes._post_reboot, None),
    "/system/poweroff": (SystemRoutes._post_poweroff, None),
}


def _control_install_profile() -> str:
    try:
        return read_install_profile()
    except ValueError as e:
        log_event(
            logger,
            "install_profile.invalid",
            surface="jasper-control",
            error=repr(str(e)),
            level=logging.WARNING,
        )
        # An unparseable marker must not widen the route surface.
        return STREAMBOX_INSTALL_PROFILE


def _control_route_allowed_for_install_profile(
    profile: str,
    *,
    method: str,
    path: str,
) -> bool:
    route = {"GET": _GET_ROUTES, "POST": _POST_ROUTES}.get(method, {}).get(path)
    if route is None:
        # Not a route for this method: dispatch 404s it after the other guards.
        return True
    _body, requires = route
    return requires is None or install_profile_has_capability(profile, requires)


CONTROL_MAX_WORKERS = 8
CONTROL_REQUEST_QUEUE_SIZE = 16
CONTROL_REQUEST_TIMEOUT_SEC = 5.0
CONTROL_OVERLOAD_LOG_INTERVAL_SEC = 5.0
STATE_RESPONSE_CACHE_TTL_SEC = 1.0
# How long a /state caller waits on someone else's in-flight aggregate before
# it is served the last value instead. Admission is non-blocking and there are
# eight request workers, so a longer wait starves every other route. Retire if
# the cache stops bounding waiters, or the request pool stops being bounded.
STATE_RESPONSE_WAIT_SEC = 2.0


class VolumeOps:
    """The volume operations one handler class serves. `get` reads the persisted
    state without building a coordinator or actuators."""

    def __init__(self, camilla_host: str, camilla_port: int) -> None:
        self._camilla_host = camilla_host
        self._camilla_port = camilla_port

    async def _run(self, op: Callable[[Any], Any]) -> Any:
        return await _volume_ops.with_coordinator(
            op,
            camilla_host=self._camilla_host, camilla_port=self._camilla_port,
        )

    async def set(self, percent: int) -> VolumeState:
        async def _op(coord):
            await coord.set_listening_level(percent)
            return coord.get_volume_state()
        return await self._run(_op)

    async def observe(
        self,
        source_name: str,
        percent: int,
        *,
        initial: bool = False,
    ) -> tuple[VolumeState, bool]:
        """Route a source-observed volume change (AirPlay's volume hook,
        ADR-0206) through the coordinator's echo-prevented observe path. An
        unknown source name falls back to the authoritative set path.

        Returns the level plus whether the observation was accepted: HTTP 200
        alone does not say so.
        """
        try:
            source_enum = Source(source_name)
        except ValueError:
            return await self.set(percent), True

        async def _op(coord):
            applied = await coord.observe_source_volume(
                source_enum,
                percent,
                initial=initial,
            )
            return coord.get_volume_state(), bool(applied)
        return await self._run(_op)

    async def adjust(self, delta_percent: int) -> VolumeState:
        async def _op(coord):
            await coord.adjust_listening_level(delta_percent)
            return coord.get_volume_state()
        return await self._run(_op)

    @staticmethod
    def get() -> VolumeState:
        return _volume_ops.read_volume_state()

    async def mute_set(self, want_muted: bool) -> VolumeState:
        async def _op(coord):
            return await coord.set_muted(want_muted)
        return await self._run(_op)

    async def mute_toggle(self) -> VolumeState:
        async def _op(coord):
            return await coord.toggle_mute()
        return await self._run(_op)


class _ControlHandler(
    VolumeRoutes,
    VoiceRoutes,
    AecRoutes,
    GroupingRoutes,
    MeasurementRoutes,
    SystemRoutes,
):
    """Request guards and dispatch around the concern route mixins."""

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        logger.info("%s - %s", self.address_string(), fmt % args)

    def log_request(  # noqa: A003
        self, code: int | str = "-", size: int | str = "-",
    ) -> None:
        # Every open page polls GETs, some of them each 500 ms, so log only a
        # refused read and every POST.
        if code == 200 and self.command == "GET":
            return
        super().log_request(code, size)

    def _guard_management_read(self) -> None:
        if self.path == "/healthz":
            ok, reason = management_read_allowed(
                {"Host": self.headers.get("Host") or ""},
            )
        else:
            ok, reason = management_read_allowed(self.headers)
        if ok:
            return
        log_event(
            logger,
            "http.reject",
            reason=reason,
            host=repr(self.headers.get("Host")),
            sec_fetch_site=repr(self.headers.get("Sec-Fetch-Site")),
            path=self.path,
            client=self.address_string(),
            level=logging.WARNING,
        )
        raise Refused(reason, 403)

    def _guard_mutating_request(self) -> None:
        ok, reason = mutating_request_allowed(self.headers)
        if not ok:
            log_event(
                logger,
                "http.reject",
                reason=reason,
                host=repr(self.headers.get("Host")),
                origin=repr(self.headers.get("Origin")),
                path=self.path,
                client=self.address_string(),
                level=logging.WARNING,
            )
            raise Refused(reason, 403)
        raw_length = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_length)
        except ValueError:
            length = -1
        if length < 0:
            raise Refused("invalid_content_length")
        if length > CONTROL_MAX_POST_BYTES:
            log_event(
                logger,
                "http.reject",
                reason="body_too_large",
                bytes=length,
                limit=CONTROL_MAX_POST_BYTES,
                path=self.path,
                client=self.address_string(),
                level=logging.WARNING,
            )
            raise Refused(
                "request_body_too_large", HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                max_bytes=CONTROL_MAX_POST_BYTES,
            )

    def _guard_install_profile_route(self) -> bool:
        profile = _control_install_profile()
        if _control_route_allowed_for_install_profile(
            profile,
            method=self.command,
            path=self.path,
        ):
            return True
        log_event(
            logger,
            "control.route_blocked",
            profile=profile,
            method=self.command,
            path=self.path,
            client=self.address_string(),
            level=logging.WARNING,
        )
        self.send_error(HTTPStatus.NOT_FOUND)
        return False

    # SECURITY ORDERING IS LOAD-BEARING: the management-read / mutating-request
    # guard runs FIRST, then install-profile route scope, and the table lookup
    # LAST. An unknown path under a hostile Host/Origin is then rejected by the
    # guard (403/400/413) before it can 404.

    def do_GET(self) -> None:  # noqa: N802
        answer_json(self, _ControlHandler._get)

    def do_POST(self) -> None:  # noqa: N802
        answer_json(self, _ControlHandler._post)

    def _get(self) -> Any:
        self._guard_management_read()
        if not self._guard_install_profile_route():
            return None
        return self._run_route(_GET_ROUTES)

    def _post(self) -> Any:
        self._guard_mutating_request()
        if not self._guard_install_profile_route():
            return None
        self._guard_household_credential()
        return self._run_route(_POST_ROUTES)

    def _run_route(self, routes: _RouteTable) -> Any:
        route = routes.get(self.path)
        if route is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return None
        body, _requires = route
        return body(self)

    def _guard_household_credential(self) -> None:
        """On a paired speaker, /grouping/set needs the household credential.

        Its callers read the household secret from disk and send it as
        X-JTS-Household. An unpaired speaker has no secret and accepts: the first
        bond distributes the secret over this route. Every other route is open to
        the LAN. See SECURITY.md and ADR-0451.
        """
        if self.path != "/grouping/set" or household_credential.verify(
            self.headers.get("X-JTS-Household")
        ):
            return
        log_event(
            logger,
            "household_credential.denied",
            path=self.path,
            client=self.address_string(),
            level=logging.WARNING,
        )
        raise Refused("household_credential_required", 403)


def _make_handler(
    camilla_host: str,
    camilla_port: int,
    voice_socket_path: str,
    sampler: Any = None,
    audio_health_sampler: Any = None,
    ha_status_cache: Any = None,
) -> type[BaseHTTPRequestHandler]:
    state_response_cache = SingleFlightTTLCache(
        STATE_RESPONSE_CACHE_TTL_SEC, STATE_RESPONSE_WAIT_SEC,
    )
    if ha_status_cache is None:
        ha_status_cache = HomeAssistantStatusCache()

    class Handler(_ControlHandler):
        _audio_health_sampler = audio_health_sampler
        _camilla_host = camilla_host
        _camilla_port = camilla_port
        _ha_status_cache = ha_status_cache
        _sampler = sampler
        _state_response_cache = state_response_cache
        _voice_socket_path = voice_socket_path
        _volume = VolumeOps(camilla_host, camilla_port)

    return Handler


class ControlHTTPServer(RequestFailureAnswer, ThreadingHTTPServer):
    """Bounded ThreadingHTTPServer whose accept loop drives the watchdog.

    `service_actions()` runs on every `serve_forever()` poll (~0.5 s) **in the
    accept-loop thread itself**, so a wedged accept loop stops the heartbeat
    bumps, the `WATCHDOG=1` pats stop, and systemd restarts the process. Request
    handlers run on worker threads and do not gate the heartbeat: a slow probe
    must not look like a dead daemon.

    `heartbeat` stays None in tests/dev so the server runs standalone.
    """

    daemon_threads = True
    heartbeat: Any = None
    request_queue_size = CONTROL_REQUEST_QUEUE_SIZE

    def __init__(
        self,
        *args: Any,
        max_workers: int = CONTROL_MAX_WORKERS,
        request_timeout_sec: float = CONTROL_REQUEST_TIMEOUT_SEC,
        overload_log_interval_sec: float = CONTROL_OVERLOAD_LOG_INTERVAL_SEC,
        clock: Callable[[], float] = time.monotonic,
        **kwargs: Any,
    ) -> None:
        self._max_workers = max(1, int(max_workers))
        self._request_timeout_sec = float(request_timeout_sec)
        self._overload_log_interval_sec = max(0.0, float(overload_log_interval_sec))
        self._clock = clock
        self._overload_log_lock = threading.Lock()
        self._overload_next_log_at = 0.0
        self._overload_suppressed = 0
        self._admission = threading.BoundedSemaphore(self._max_workers)
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="jasper-control-http",
        )
        try:
            super().__init__(*args, **kwargs)
        except OSError:
            self._executor.shutdown(wait=False, cancel_futures=True)
            raise

    def service_actions(self) -> None:
        super().service_actions()
        hb = self.heartbeat
        if hb is not None:
            hb.bump()

    def process_request(self, request: Any, client_address: Any) -> None:
        try:
            request.settimeout(self._request_timeout_sec)
        except OSError:
            pass
        if not self._admission.acquire(blocking=False):
            self._send_overloaded(request, client_address)
            return
        try:
            self._executor.submit(self._handle_in_pool, request, client_address)
        except RuntimeError:
            self._admission.release()
            self.shutdown_request(request)
            raise

    def _handle_in_pool(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._admission.release()

    def _send_overloaded(self, request: Any, client_address: Any) -> None:
        payload = {
            "error": "server_overloaded",
            "retry_after": 1,
        }
        body = json.dumps(payload).encode("utf-8")
        response = (
            b"HTTP/1.1 429 Too Many Requests\r\n"
            b"Content-Type: application/json\r\n"
            b"Cache-Control: no-store\r\n"
            b"Connection: close\r\n"
            b"Retry-After: 1\r\n"
            + f"Content-Length: {len(body)}\r\n".encode("ascii")
            + b"\r\n"
            + body
        )
        try:
            request.sendall(response)
        except OSError:
            pass
        finally:
            self._log_overloaded(client_address)
            self.shutdown_request(request)

    def _log_overloaded(self, client_address: Any) -> None:
        now = self._clock()
        with self._overload_log_lock:
            if now < self._overload_next_log_at:
                self._overload_suppressed += 1
                return
            suppressed = self._overload_suppressed
            self._overload_suppressed = 0
            self._overload_next_log_at = now + self._overload_log_interval_sec
        log_event(
            logger,
            "control.overloaded",
            client=repr(client_address),
            max_workers=self._max_workers,
            suppressed=suppressed,
            level=logging.WARNING,
        )

    def server_close(self) -> None:
        super().server_close()
        if hasattr(self, "_executor"):
            self._executor.shutdown(wait=False, cancel_futures=True)


def build_server(
    host: str,
    port: int,
    camilla_host: str,
    camilla_port: int,
    voice_socket_path: str = VOICE_CONTROL_SOCKET_PATH,
    sampler: Any = None,
    audio_health_sampler: Any = None,
) -> ControlHTTPServer:
    return ControlHTTPServer(
        (host, port),
        _make_handler(
            camilla_host,
            camilla_port,
            voice_socket_path,
            sampler,
            audio_health_sampler,
        ),
    )


def _install_sigterm_shutdown(server: ThreadingHTTPServer) -> Callable[[], None]:
    previous = signal.getsignal(signal.SIGTERM)

    def _handle_sigterm(signum: int, _frame: Any) -> None:
        try:
            sig_name = signal.Signals(signum).name
        except ValueError:
            sig_name = str(signum)
        log_event(logger, "control.shutdown", signal=sig_name)
        threading.Thread(
            target=server.shutdown,
            name="control-sigterm-shutdown",
            daemon=True,
        ).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    def _restore() -> None:
        signal.signal(signal.SIGTERM, previous)

    return _restore


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="jasper-control",
        description="HTTP control surface for the JTS speaker",
    )
    parser.add_argument(
        "--host", default=os.environ.get("JASPER_CONTROL_HOST", "0.0.0.0"),
        help="bind host (default 0.0.0.0 — LAN-reachable)",
    )
    parser.add_argument("--port", type=int, default=CONTROL_PORT)
    parser.add_argument("--camilla-host", default=os.environ.get("JASPER_CAMILLA_HOST", "127.0.0.1"))
    parser.add_argument(
        "--camilla-port", type=int,
        default=int(os.environ.get("JASPER_CAMILLA_PORT", DEFAULT_CAMILLA_PORT)),
    )
    parser.add_argument(
        "--voice-socket",
        default=os.environ.get("JASPER_VOICE_CONTROL_SOCKET", VOICE_CONTROL_SOCKET_PATH),
        help="path to voice_daemon's control UDS",
    )
    return parser.parse_args(argv)


def _start_companion_services() -> Any:
    # The privileged restart broker: other daemons ask it to run an allowlisted,
    # closed-vocabulary systemctl verb over a SO_PEERCRED'd UNIX socket, so they
    # need no privilege of their own. A bind failure is non-fatal (logged).
    restart_broker_server = restart_broker.start_broker()
    reboot_record.take_over()
    # The /sound/pair/ page writes the peering mode and restarts jasper-control
    # to pick it up.
    start_peering_daemon_if_enabled()
    shairport_supervisor.start_supervisor()
    system_supervisor.start_supervisor()
    # Runs only on an active bond member.
    grouping_supervisor.sync_supervisor()
    return restart_broker_server


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    configure_logging()
    # Holds the jasper logger at DEBUG for the in-RAM ring, keeps the journal at
    # INFO, applies the /system Debug card's toggle, wires SIGUSR1 -> dump.
    flight_recorder.install("control")

    # The live pair-balance trim patches the graph from this process, so its
    # swap duck needs a canonical target to release to.
    install_env_canonical_target_provider()

    from .system_metrics import SystemSampler  # lazy: test patch boundary (tests/test_control_server.py)
    sampler = SystemSampler()
    sampler.start()
    # The ONE resident audio-monitor thread; it runs the AirPlay probes too.
    from .audio_health_sampler import AudioHealthSampler  # lazy: test patch boundary (tests/test_control_server.py)
    audio_health_sampler = AudioHealthSampler(
        camilla_host=args.camilla_host,
        camilla_port=args.camilla_port,
        service_probe=sampler.service_states_snapshot,
        system_probe=sampler.pressure_snapshot,
        incident_store=IncidentStore(),
    )
    audio_health_sampler.start()

    server = build_server(
        args.host, args.port,
        args.camilla_host, args.camilla_port,
        args.voice_socket,
        sampler=sampler,
        audio_health_sampler=audio_health_sampler,
    )
    restart_broker_server = _start_companion_services()
    # systemd Type=notify + WatchdogSec; the pats follow
    # ControlHTTPServer.service_actions. No-ops when NOTIFY_SOCKET is unset.
    heartbeat = Heartbeat()
    server.heartbeat = heartbeat
    heartbeat.start()
    log_event(
        logger, "control.ready", host=args.host, port=args.port,
        camilla_host=args.camilla_host, camilla_port=args.camilla_port,
        voice_socket=args.voice_socket,
    )
    restore_sigterm = _install_sigterm_shutdown(server)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        restore_sigterm()
        stop_peering_daemon()
        # None when the broker failed to bind (non-fatal, logged).
        if restart_broker_server is not None:
            restart_broker_server.shutdown()
            restart_broker_server.server_close()
        heartbeat.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
