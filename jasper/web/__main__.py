# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Entry point for the jasper-web systemd unit: one server for every settings page.

nginx passes a request on with its public path. The host picks the page with the
longest matching prefix, takes the prefix off and hands the request to that
page's handler. `PAGES` is the only list of pages, and a page this install
profile lacks the ``Capability`` for answers 404. See ADR-0520.

`jasper-web.socket` holds the listener. After 10 min without a request the
process exits and the .socket resumes listening (~60-90 MB Pss saved).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from typing import Any

from jasper.active_speaker.rear.audition import recover_web_audition
from jasper.camilla.client import primary_controller
from jasper.identity.install_profile import (
    VALID_INSTALL_PROFILES,
    Capability,
    install_profile_has_capability,
    read_install_profile,
)
from jasper.platform.log_event import log_event
from jasper.volume import volume_process

from ..platform import systemd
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
from ._common import WizardHandler
from ._wizard_cli import run_wizard_cli

logger = logging.getLogger(__name__)

PORT = 8772


@dataclass(frozen=True)
class Page:
    """One handler and the public paths it answers."""

    paths: tuple[str, ...]
    make_handler: Callable[..., type[WizardHandler]]
    requires: Capability | None
    # The handler starts work a request never awaits, so it takes the idle
    # tracker's hold (issue #1854).
    idle_hold: bool = False

    def available_for(self, role: str) -> bool:
        """``requires`` has no default on purpose: ``None`` (every valid tier hosts it)
        must be chosen. The membership guard fails an unreadable marker closed, and
        ``install_profile_has_capability`` raises on one."""
        if role not in VALID_INSTALL_PROFILES:
            return False
        if self.requires is None:
            return True
        return install_profile_has_capability(role, self.requires)


def _make_wake_handler() -> type[WizardHandler]:
    from . import wake_setup  # lazy: only a wake-detection tier builds it

    return wake_setup._make_handler()


PAGES: tuple[Page, ...] = (
    Page(("/spotify/",), spotify_setup._make_handler, requires=None),
    Page(("/sources/",), sources_setup._make_handler, requires=None),
    Page(("/bluetooth/",), bluetooth_setup._make_handler, requires=None, idle_hold=True),
    Page(("/wifi/",), wifi_setup._make_handler, requires=None),
    Page(("/speaker/",), speaker_setup._make_handler, requires=None),
    Page(("/system/",), system_setup._make_handler, requires=None),
    Page(
        ("/sound/", "/sound/eq/", "/sound/speaker/", "/sound/output/"),
        sound_setup._make_handler, requires=None, idle_hold=True,
    ),
    Page(("/sound/pair/",), rooms_setup._make_handler, requires=None),
    Page(("/assistant/voice/",), voice_setup._make_handler, requires=None),
    Page(
        ("/assistant/wake/",), _make_wake_handler,
        requires=Capability.WAKE_DETECTION,
    ),
    Page(("/assistant/tools/",), tools_setup._make_handler, requires=None),
    Page(("/assistant/chat/",), chat_setup._make_handler, requires=None),
    Page(("/assistant/google/",), google_setup._make_handler, requires=None),
    Page(("/assistant/ha/",), home_assistant_setup._make_handler, requires=None),
    Page(("/assistant/transit/",), transit_setup._make_handler, requires=None),
    Page(("/assistant/weather/",), weather_setup._make_handler, requires=None),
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


def _handlers_for(
    role: str, tracker: systemd.IdleShutdownTracker,
) -> dict[str, type[WizardHandler]]:
    """Public path to handler, for each page this tier hosts."""
    handlers = {}
    for page in PAGES:
        if page.available_for(role):
            hold = {"idle_hold": tracker.hold} if page.idle_hold else {}
            handlers.update(dict.fromkeys(page.paths, page.make_handler(**hold)))
    return handlers


class CheckoutAssets(SimpleHTTPRequestHandler):
    """`/assets/` for a server started in a checkout. An install has no such folder,
    and nginx serves the assets there."""

    directory = str(Path(__file__).resolve().parents[2] / "deploy" / "assets")

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()


def _make_host(pages: Mapping[str, type[WizardHandler]]) -> type[WizardHandler]:
    class Host(WizardHandler):
        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            path, mark, query = self.path.partition("?")
            if path.startswith("/assets/"):
                self.path = path.removeprefix("/assets")
                self.__class__ = CheckoutAssets  # type: ignore[assignment]
                return True
            if f"{path}/" in pages:
                self.send_response(HTTPStatus.MOVED_PERMANENTLY)
                self.send_header("Location", f"{path}/{mark}{query}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
            mount = max(filter(path.startswith, pages), key=len, default="")
            if not mount:
                self.send_error(HTTPStatus.NOT_FOUND)
                return False
            self.mount = mount
            self.path = self.path[len(mount) - 1:]
            # The rest of this request is the page's own: its methods, logger,
            # body reader and socket timeout.
            self.__class__ = pages[mount]  # type: ignore[assignment]
            self.connection.settimeout(self.timeout)
            return True

    return Host


def _start(
    _args: argparse.Namespace, tracker: systemd.IdleShutdownTracker,
) -> dict[str, Any]:
    role = _active_install_role()
    pages = _handlers_for(role, tracker)
    log_event(logger, "jasper_web.profile", role=role, pages=",".join(pages))
    if not pages:
        log_event(
            logger,
            "jasper_web.no_wizards_for_role",
            role=role,
            action="fail_closed",
            level=logging.ERROR,
        )
        raise SystemExit(1)
    with tracker.hold("speaker audition recovery"):
        asyncio.run(recover_web_audition(primary_controller()))
    return {"handler_cls": _make_host(pages)}


def main(argv: Sequence[str] | None = None) -> int:
    # `/sound/eq/` and `/sound/` apply generated DSP configs from this process, so
    # their graph swaps need a canonical target to release the swap duck to.
    volume_process.install_env_canonical_target_provider()
    return run_wizard_cli(
        "jasper-web", "JTS settings pages", PORT, argv,
        make_server=systemd.make_http_server, start=_start,
    )


if __name__ == "__main__":
    raise SystemExit(main())
