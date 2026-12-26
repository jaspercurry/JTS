# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What the control-server route mixins share. A route returns its `JsonAnswer`
or raises `Refused`."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from jasper.platform.http_json import JsonAnswer, Refused, read_json_object

# Not `__name__`: one journal name for every route body, not one per mixin.
logger = logging.getLogger(__name__)

CONTROL_MAX_POST_BYTES = 4096


class ControlHandlerMixin(BaseHTTPRequestHandler):
    """What the route mixins may use. ``server._make_handler`` binds the attributes."""

    _audio_health_sampler: Any
    _ha_status_cache: Any
    _sampler: Any
    _state_response_cache: Any
    _voice_socket_path: str
    server: ThreadingHTTPServer

    def _read_json(self) -> dict[str, Any]:
        return read_json_object(self, max_bytes=CONTROL_MAX_POST_BYTES)


def accepted(**fields: Any) -> JsonAnswer:
    """202 for work handed to systemd but not yet confirmed done."""
    return {**fields, "ok": True, "status": "accepted"}, 202


@contextlib.contextmanager
def refusing_failure(label: str) -> Iterator[None]:
    """Log an unexpected exception as `<label> failed` and refuse with 502."""
    try:
        yield
    except Refused:
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("%s failed", label)
        raise Refused(str(e), 502) from e
