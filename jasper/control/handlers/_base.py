# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What the control-server route mixins share. A route returns its `JsonAnswer`
or raises `Refused`."""

from __future__ import annotations

import contextlib
import logging
import sys
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

from jasper.platform.env_load import bounded_env_int
from jasper.platform.http_json import JsonAnswer, Refused, read_json_object

if TYPE_CHECKING:
    from ..server import VolumeOps

# Not `__name__`: one journal name for every route body, not one per mixin.
logger = logging.getLogger(__name__)

CONTROL_MAX_POST_BYTES = bounded_env_int(
    "JASPER_CONTROL_MAX_POST_BYTES", 4096, lo=1, hi=sys.maxsize,
)


class ControlHandlerMixin(BaseHTTPRequestHandler):
    """What the route mixins may use. ``server._make_handler`` binds the attributes."""

    _audio_health_sampler: Any
    _camilla_host: str
    _camilla_port: int
    _ha_status_cache: Any
    _sampler: Any
    _state_response_cache: Any
    _voice_socket_path: str
    _volume: VolumeOps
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
