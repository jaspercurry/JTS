# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""CLI lifecycle for the two socket-activated web processes."""
from __future__ import annotations

import argparse
import logging
from collections.abc import Callable, Mapping, Sequence
from http.server import ThreadingHTTPServer
from typing import Any

from jasper.platform.logging_setup import configure_logging
from ..platform import systemd

logger = logging.getLogger(__name__)


def run_wizard_cli(
    prog: str,
    description: str,
    default_port: int,
    argv: Sequence[str] | None = None,
    *,
    make_server: Callable[..., ThreadingHTTPServer],
    extra: Callable[[argparse.ArgumentParser], Any] | None = None,
    start: Callable[
        [argparse.Namespace, systemd.IdleShutdownTracker], Mapping[str, Any]
    ] | None = None,
    detail: Callable[[argparse.Namespace], str] | None = None,
    configure: Callable[[], None] = configure_logging,
) -> int:
    """Run one web process and release its listener and timer on exit.

    systemd's listener on ``default_port`` wins over ``--port``. It is found by
    port because an install swaps the code before the ``.socket`` unit, which may
    still pass others.

    ``start`` precedes socket adoption so startup recovery runs before any
    request. Callers must keep ``detail`` safe for the journal.
    ``configure`` remains overridable for the correction_setup exception in
    tests/test_logging_setup.py's _ALLOWLIST until that set is empty.
    """

    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=default_port)
    if extra is not None:
        extra(parser)
    args = parser.parse_args(argv)
    configure()

    # Built before the server so ``start`` can hand ``tracker.hold`` to the
    # handler: background work a request never awaits has to take the busy
    # counter, or the process idle-exits out from under it (issue #1854).
    tracker = systemd.IdleShutdownTracker()
    kwargs = start(args, tracker) if start is not None else {}

    adopted = next((
        sock for sock in systemd.adopt_systemd_sockets()
        if sock.getsockname()[1] == default_port
    ), None)
    target = (args.host, args.port) if adopted is None else adopted
    server = make_server(target, **kwargs)
    try:
        systemd.install_request_idle_bump(server.RequestHandlerClass, tracker)
        tracker.start()
        note = f" ({detail(args)})" if detail is not None else ""
        if adopted is not None:
            logger.info("%s adopting systemd fd%s", prog, note)
        else:
            logger.info(
                "%s listening on http://%s:%d%s", prog, args.host, args.port, note,
            )
        systemd.notify_ready()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    finally:
        tracker.stop()
        systemd.notify_stopping()
        server.server_close()
    return 0
