# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Entry point for the jasper-web systemd unit.

Starts the setup wizards for this install profile in a single process —
one ThreadingHTTPServer per nginx route. They share /var/lib/jasper as
their persistence volume and route restarts through jasper-control's
restart broker when something changes, so colocating them costs nothing
extra and saves a separate systemd unit per wizard. Which wizards a tier
hosts is derived from that tier's ``Capability`` grants, never from its
name — see ``WizardSpec.requires``.

Socket activation:
  When started by `jasper-web.socket` (systemd), the listening sockets
  for all ports are handed to us via LISTEN_FDS at process start.
  We adopt them by matching `getsockname()` port → wizard. After 30 min
  of no incoming requests on any wizard, the process exits cleanly and
  systemd's .socket goes back to listening — saving ~60-90 MB Pss when
  no one's using a setup page. Falls back to direct bind when launched
  directly (e.g. for dev/testing).

If any server fails to bind (port collision, permission), the process
exits non-zero so systemd restarts the unit. We don't try to keep some
servers alive while one is down — the user-visible symptom of a
partial start would be a 502 on the broken page, which is more
confusing than 'the whole settings host is restarting'.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from jasper.playback_state.install_profile import (
    VALID_INSTALL_PROFILES,
    Capability,
    install_profile_has_capability,
    read_install_profile,
)
from jasper.audio_control import volume_process
from jasper.platform.log_event import log_event
from jasper.active_speaker.audition import recover_web_audition
from jasper.audio_control.camilla import primary_controller

from jasper.service_state.accounts import registry_path as spotify_registry_path
from jasper.platform.env_load import SPEAKER_NAME_ENV_PATH, VOICE_PROVIDER_ENV_PATH
from jasper.service_state.google_creds import registry_path as google_registry_path
from ..platform import systemd as _systemd
from . import (
    bluetooth_setup,
    chat_setup,
    google_setup,
    home_assistant_setup,
    rooms_setup,
    sound_setup,
    sources_setup,
    speaker_setup,
    spotify_setup,
    system_setup,
    tools_setup,
    transit_setup,
    voice_setup,
    weather_setup,
    wifi_setup,
)
from jasper.platform.logging_setup import configure_logging

logger = logging.getLogger(__name__)

# Longer than systemd.DEFAULT_IDLE_SHUTDOWN_SEC: /system/ is a monitoring
# surface a user may leave open in a tab.
IDLE_SHUTDOWN_SEC = 1800.0


@dataclass(frozen=True)
class WizardSpec:
    """One socket-activated settings surface hosted by jasper-web."""

    label: str
    port: int
    make_server: Callable[..., ThreadingHTTPServer]
    requires: Capability | None
    # The handler starts work a request never awaits, so it takes the idle
    # tracker's hold (issue #1854).
    idle_hold: bool = False

    def available_for(self, role: str) -> bool:
        """Whether this tier hosts the wizard.

        ``requires`` has no default on purpose: ``None`` — every valid
        tier hosts it — must be chosen, not inherited. The membership
        guard is what fails an unreadable marker closed
        (``_active_install_role`` hands us a non-profile token), and it
        keeps ``install_profile_has_capability`` off its raising paths.
        """
        if role not in VALID_INSTALL_PROFILES:
            return False
        if self.requires is None:
            return True
        return install_profile_has_capability(role, self.requires)


def _serve_forever(server, label: str) -> None:
    try:
        server.serve_forever()
    except Exception:  # noqa: BLE001
        logger.exception("jasper-web %s worker crashed", label)


def _make_spotify_server(target: object) -> ThreadingHTTPServer:
    return spotify_setup.make_server(
        target,
        registry_path=spotify_registry_path(),
    )


def _make_voice_server(target: object) -> ThreadingHTTPServer:
    return voice_setup.make_server(
        target,
        state_path=os.environ.get(
            "JASPER_VOICE_PROVIDER_FILE",
            VOICE_PROVIDER_ENV_PATH,
        ),
    )


def _make_google_server(target: object) -> ThreadingHTTPServer:
    return google_setup.make_server(target, registry_path=google_registry_path())


def _make_speaker_server(target: object) -> ThreadingHTTPServer:
    return speaker_setup.make_server(
        target,
        state_path=os.environ.get(
            "JASPER_SPEAKER_NAME_FILE",
            SPEAKER_NAME_ENV_PATH,
        ),
    )


def _make_system_server(target: object) -> ThreadingHTTPServer:
    return system_setup.make_server(
        target,
        control_base=os.environ.get(
            "JASPER_CONTROL_BASE",
            system_setup.DEFAULT_CONTROL_BASE,
        ),
    )


def _make_bluetooth_server(
    target: object, *, idle_hold=_systemd.no_hold,
) -> ThreadingHTTPServer:
    bluetooth_setup.start_dispatcher()
    return bluetooth_setup.make_server(target, idle_hold=idle_hold)


def _make_wake_server(target: object) -> ThreadingHTTPServer:
    from . import wake_setup  # lazy: only a wake-detection tier builds it

    return wake_setup.make_server(
        target,
        control_base=os.environ.get(
            "JASPER_CONTROL_BASE",
            wake_setup.DEFAULT_CONTROL_BASE,
        ),
    )


# `requires` is the tier gate: WAKE_DETECTION for the always-on wake/mic/AEC
# pages, None for the pages every tier hosts. Nothing here names a profile.
WIZARD_SPECS: tuple[WizardSpec, ...] = (
    WizardSpec("/spotify", 8765, _make_spotify_server, requires=None),
    WizardSpec("/voice", 8767, _make_voice_server, requires=None),
    WizardSpec("/google", 8768, _make_google_server, requires=None),
    WizardSpec("/sources", 8773, sources_setup.make_server, requires=None),
    WizardSpec("/wake", 8774, _make_wake_server, requires=Capability.WAKE_DETECTION),
    WizardSpec("/wifi", 8775, wifi_setup.make_server, requires=None),
    WizardSpec("/transit", 8777, transit_setup.make_server, requires=None),
    WizardSpec("/ha", 8778, home_assistant_setup.make_server, requires=None),
    WizardSpec("/weather", 8779, weather_setup.make_server, requires=None),
    WizardSpec("/speaker", 8783, _make_speaker_server, requires=None),
    WizardSpec(
        "/sound", 8784, sound_setup.make_server, requires=None, idle_hold=True,
    ),
    WizardSpec("/rooms", 8785, rooms_setup.make_server, requires=None),
    WizardSpec("/tools", 8786, tools_setup.make_server, requires=None),
    WizardSpec("/system", 8772, _make_system_server, requires=None),
    WizardSpec("/chat", 8787, chat_setup.make_server, requires=None),
    WizardSpec(
        "/bluetooth", 8769, _make_bluetooth_server, requires=None, idle_hold=True,
    ),
)


def _active_install_role() -> str:
    try:
        return read_install_profile()
    except ValueError as e:
        log_event(
            logger,
            "jasper_web.install_profile_invalid",
            error=repr(str(e)),
            action="fail_closed",
            level=logging.ERROR,
        )
        return "invalid"


def _specs_for_role(role: str) -> tuple[WizardSpec, ...]:
    specs = tuple(spec for spec in WIZARD_SPECS if spec.available_for(role))
    if specs:
        return specs
    log_event(
        logger,
        "jasper_web.no_wizards_for_role",
        role=role,
        action="fail_closed",
        level=logging.ERROR,
    )
    return ()


def main() -> int:
    configure_logging()
    # `/sound/eq/` and `/sound/` apply generated DSP configs from this process, so
    # their graph swaps need a canonical target to release the swap duck to.
    volume_process.install_env_canonical_target_provider()

    # Port assignments mirror deploy/nginx/*.conf and deploy/systemd/jasper-web.socket
    # (no per-wizard CLI). The registry above is the local source of truth
    # for this host: adding a wizard should add one WizardSpec, one
    # factory, and one ListenStream in deploy/systemd/jasper-web.socket.
    #
    # With socket activation, we still bind these *logically* via the
    # .socket unit's ListenStream= directives; the per-port match below
    # maps fds to wizards regardless of the order systemd passed them.
    by_port = {
        sock.getsockname()[1]: sock for sock in _systemd.adopt_systemd_sockets()
    }

    def target_for(port: int) -> object:
        return by_port.get(port, ("127.0.0.1", port))

    host_default = "127.0.0.1"  # only used for logging if no systemd fd

    role = _active_install_role()
    specs = _specs_for_role(role)
    log_event(
        logger,
        "jasper_web.profile",
        role=role,
        wizards=",".join(spec.label for spec in specs),
    )

    # Built before the servers so /sound's handler can hold the process up
    # across audition work a request starts but never awaits (issue #1854).
    tracker = _systemd.IdleShutdownTracker(idle_threshold_sec=IDLE_SHUTDOWN_SEC)
    servers: list[tuple[WizardSpec, int, ThreadingHTTPServer]] = []
    for spec in specs:
        port = spec.port
        hold = {"idle_hold": tracker.hold} if spec.idle_hold else {}
        servers.append((spec, port, spec.make_server(target_for(port), **hold)))

    # The .socket unit is static and binds ports this tier's capabilities may
    # not grant. Left unaccepted they hang nginx and re-trigger the unit
    # forever — see _systemd.drain_unclaimed_listeners.
    claimed_ports = {port for _, port, _ in servers}
    _systemd.drain_unclaimed_listeners(
        [sock for port, sock in by_port.items() if port not in claimed_ports]
    )

    # Idle-exit triggers when NO wizard sees a request for the window.
    # Each wizard's handler class is a `local` subclass produced inside
    # `_make_handler()` for that wizard, so they're distinct types —
    # patch each one's log_request to bump the shared tracker.
    for spec, _, server in servers:
        if spec.label == "/sound":
            with tracker.hold("speaker audition recovery"):
                asyncio.run(recover_web_audition(primary_controller()))
        _systemd.install_request_idle_bump(server.RequestHandlerClass, tracker)
    tracker.start()

    for spec, port, _ in servers:
        if port in by_port:
            logger.info(
                "jasper-web %s adopting systemd fd for port %d",
                spec.label,
                port,
            )
        else:
            logger.info(
                "jasper-web %s listening on http://%s:%d",
                spec.label,
                host_default,
                port,
            )

    # Worker-thread wizards plus one foreground server: the first
    # role-available wizard. Signal handling stays in the main thread
    # either way.
    if not servers:
        logger.error("jasper-web no wizards available for role=%s", role)
        return 1
    main_server = servers[0][2]
    for spec, _, server in servers:
        if server is main_server:
            continue
        threading.Thread(
            target=_serve_forever,
            args=(server, spec.label),
            name=f"jasper-web-{spec.label.strip('/')}",
            daemon=True,
        ).start()

    _systemd.notify_ready()
    try:
        main_server.serve_forever()
    except KeyboardInterrupt:
        pass
    _systemd.notify_stopping()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
