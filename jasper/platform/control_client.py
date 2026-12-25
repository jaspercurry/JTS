# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Typed client for the jasper-control daemon (``http://127.0.0.1:8780``).

Owns the base URL, timeout policy, transport and error model. The route table is
in ``jasper/control/server.py``; ``tests/test_platform_control_client.py``
asserts that the paths here exist there.

Stdlib transport on purpose: jasper-control is localhost with no TLS, so httpx's
pool/TLS/HTTP2 machinery is pure RAM tax on a 1 GB Pi, and each request closes its
connection so the FD count stays flat. No logger here: ControlError carries method,
path and cause, and callers log it with their own context.
"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
from urllib.parse import urlsplit

from jasper.platform.secret_redaction import redact_secrets

def _connect_host(bind_host: str) -> str:
    """Map ``JASPER_CONTROL_HOST``, the server's BIND address, to a host a client
    can connect to. Connecting to ``0.0.0.0`` lands on loopback on Linux, but the
    request then carries ``Host: 0.0.0.0:8780``, which jasper-control's
    management-host guard rejects (``host_not_allowed``)."""
    host = (bind_host or "").strip()
    if host in ("", "0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    return host


#: The same for this box and every peer, and not configurable: the Avahi advert,
#: nginx's proxy_pass blocks and the peer URL builders carry the same literal.
CONTROL_PORT = 8780

DEFAULT_HOST = _connect_host(os.environ.get("JASPER_CONTROL_HOST", "127.0.0.1"))
DEFAULT_BASE_URL = f"http://{DEFAULT_HOST}:{CONTROL_PORT}"
DEFAULT_TIMEOUT = 2.0

# Cap on a body read from a PEER, which may not be a trusted JTS box, so it cannot
# make a 415 MB box do unbounded work. Also bounds the text `peer_detail()` slices.
PEER_RESPONSE_MAX_BYTES = 64 * 1024

# Cap on a body read from THIS box's jasper-control, whose aggregates are large
# and grow: on a Pi 5 /system/snapshot measured 62,850 B, /state 46,858 B and
# /system/diagnostics 32,557 B.
LOCAL_RESPONSE_MAX_BYTES = 1024 * 1024

PEER_DETAIL_MAX_CHARS = 160


def peer_detail(raw: bytes | str, *literals: str) -> str:
    """Redact, then cap, peer-derived text (a response body, or a failed call's
    exception) for `/state`, a journal line or a flash. Capping first can crop a
    credential that straddles the boundary and leave its head exposed (ADR-0243).
    """
    text = raw[:PEER_RESPONSE_MAX_BYTES]
    if isinstance(text, bytes):
        text = text.decode(errors="replace")
    return redact_secrets(text, literals=literals)[:PEER_DETAIL_MAX_CHARS]


class ControlError(RuntimeError):
    """jasper-control was unreachable or the request failed at the transport level.
    A non-2xx HTTP response is NOT a ControlError: see :attr:`ControlResponse.ok`.

    :attr:`status` is None when nothing was answered, and the HTTP status when the
    request failed after an answer (a read error, or a body over the cap).
    """

    def __init__(self, *args: object, status: int | None = None) -> None:
        super().__init__(*args)
        self.status = status


class ControlResponseTooLarge(ControlError):
    """The response body exceeded the caller's cap. The target ANSWERED, so a
    caller must not report this as unreachable."""


class ControlResponse:
    __slots__ = ("status", "body")

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> object:
        return json.loads(self.body) if self.body else None


def _request(
    method: str,
    path: str,
    *,
    base_url: str = DEFAULT_BASE_URL,
    body: dict | None = None,
    data: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    headers: dict[str, str] | None = None,
    max_bytes: int = LOCAL_RESPONSE_MAX_BYTES,
) -> ControlResponse:
    """One blocking stdlib round-trip; raises :class:`ControlError` or
    :class:`ControlResponseTooLarge`. ``http.client`` never follows a redirect, so
    no request header is replayed to a target the caller did not vet.

    Pass :data:`PEER_RESPONSE_MAX_BYTES` as ``max_bytes`` for a PEER. Pass at most
    one of ``body`` (serialized to JSON) and ``data`` (pre-encoded JSON, sent
    verbatim). ``headers`` never overrides ``Content-Type``.
    """
    parts = urlsplit(base_url)
    conn = http.client.HTTPConnection(
        parts.hostname or DEFAULT_HOST,
        parts.port or CONTROL_PORT,
        timeout=timeout,
    )
    try:
        if data is not None:
            payload = data
        elif body is not None:
            payload = json.dumps(body).encode()
        else:
            payload = None
        req_headers = (
            {"Content-Type": "application/json"} if payload is not None else {}
        )
        if headers:
            for k, v in headers.items():
                if k.lower() != "content-type":
                    req_headers[k] = v
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        # A truncated body would fail `json()` downstream with no hint why, so an
        # over-cap response is an error. Both failures carry the answered status,
        # so a caller cannot render them as "the speaker never replied".
        try:
            raw = resp.read(max_bytes + 1)
        except (OSError, TimeoutError, http.client.HTTPException) as e:
            raise ControlError(
                f"jasper-control {method} {path}: HTTP {resp.status}: {e}",
                status=resp.status,
            ) from e
        if len(raw) > max_bytes:
            raise ControlResponseTooLarge(
                f"jasper-control {method} {path}: HTTP {resp.status}: "
                f"response exceeds {max_bytes} bytes",
                status=resp.status,
            )
        return ControlResponse(resp.status, raw)
    except (OSError, TimeoutError, http.client.HTTPException) as e:
        raise ControlError(f"jasper-control {method} {path}: {e}") from e
    finally:
        conn.close()


def request(
    method: str,
    path: str,
    *,
    body: dict | None = None,
    data: bytes | None = None,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = DEFAULT_TIMEOUT,
    headers: dict[str, str] | None = None,
    max_bytes: int = LOCAL_RESPONSE_MAX_BYTES,
) -> ControlResponse:
    return _request(
        method, path, base_url=base_url, body=body, data=data,
        timeout=timeout, headers=headers, max_bytes=max_bytes,
    )


def get(
    path: str,
    *,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = DEFAULT_TIMEOUT,
    headers: dict[str, str] | None = None,
    max_bytes: int = LOCAL_RESPONSE_MAX_BYTES,
) -> ControlResponse:
    return _request(
        "GET", path, base_url=base_url, timeout=timeout, headers=headers,
        max_bytes=max_bytes,
    )


def post(
    path: str,
    body: dict | None = None,
    *,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = DEFAULT_TIMEOUT,
    headers: dict[str, str] | None = None,
    max_bytes: int = LOCAL_RESPONSE_MAX_BYTES,
) -> ControlResponse:
    return _request(
        "POST", path, base_url=base_url, body=body,
        timeout=timeout, headers=headers, max_bytes=max_bytes,
    )


def get_volume(
    *, base_url: str = DEFAULT_BASE_URL, timeout: float = DEFAULT_TIMEOUT
) -> ControlResponse:
    return get("/volume", base_url=base_url, timeout=timeout)


def read_output_volume() -> dict[str, float | bool]:
    """``muted``, and ``household_percent`` when reported, as measurement evidence;
    ``{}`` when jasper-control cannot say."""
    try:
        response = get_volume()
        state = response.json() if response.ok else None
    except (ControlError, ValueError):
        return {}
    if not isinstance(state, dict) or not isinstance(state.get("muted"), bool):
        return {}
    evidence: dict[str, float | bool] = {"muted": state["muted"]}
    if isinstance(state.get("percent"), (int, float)):
        evidence["household_percent"] = state["percent"]
    return evidence


def get_state(
    *, base_url: str = DEFAULT_BASE_URL, timeout: float = DEFAULT_TIMEOUT
) -> dict:
    """The ``/state`` aggregate; ``{}`` for a non-dict body."""
    data = get("/state", base_url=base_url, timeout=timeout).json()
    return data if isinstance(data, dict) else {}


def get_system_snapshot(
    *, base_url: str = DEFAULT_BASE_URL, timeout: float = DEFAULT_TIMEOUT
) -> dict:
    """The ``/system/snapshot`` payload; ``{}`` for a non-dict body."""
    data = get("/system/snapshot", base_url=base_url, timeout=timeout).json()
    return data if isinstance(data, dict) else {}


def get_measurement(
    *, base_url: str = DEFAULT_BASE_URL, timeout: float = DEFAULT_TIMEOUT
) -> dict:
    """The ``/measurement`` hold snapshot; ``{}`` for a non-dict body.

    Not ``get_state()["measurement"]``: that would pay for the whole aggregate
    (a 20 s budget) to read one in-memory dict."""
    data = get("/measurement", base_url=base_url, timeout=timeout).json()
    if not isinstance(data, dict):
        return {}
    hold = data.get("measurement")
    return hold if isinstance(hold, dict) else {}


class AsyncControlClient:
    """Async control client for long-lived daemons: the blocking transport in
    ``asyncio.to_thread``.

    ``to_thread`` cannot be cancelled mid-flight, so a cancelled caller leaves the
    worker thread running until the per-request ``timeout`` expires. A cancellable
    transport means httpx, the RAM cost this module avoids.
    """

    def __init__(
        self, base_url: str = DEFAULT_BASE_URL, *, timeout: float = DEFAULT_TIMEOUT,
        max_bytes: int = LOCAL_RESPONSE_MAX_BYTES,
    ) -> None:
        self._base_url = base_url
        self._timeout = timeout
        self._max_bytes = max_bytes

    async def request(
        self, method: str, path: str, body: dict | None = None,
        *, headers: dict[str, str] | None = None,
    ) -> ControlResponse:
        return await asyncio.to_thread(
            _request,
            method,
            path,
            base_url=self._base_url,
            body=body,
            timeout=self._timeout,
            headers=headers,
            max_bytes=self._max_bytes,
        )

    async def get(self, path: str) -> ControlResponse:
        return await self.request("GET", path)

    async def post(
        self, path: str, body: dict | None = None,
        *, headers: dict[str, str] | None = None,
    ) -> ControlResponse:
        return await self.request("POST", path, body, headers=headers)

    async def adjust_volume(self, delta_percent: int) -> ControlResponse:
        return await self.post("/volume/adjust", {"delta_percent": delta_percent})

    async def set_volume(
        self,
        percent: int,
        *,
        source: str | None = None,
        observation_initial: bool | None = None,
    ) -> ControlResponse:
        body: dict = {"percent": percent}
        if source is not None:
            body["source"] = source
        if observation_initial is not None:
            body["observation_initial"] = observation_initial
        return await self.post("/volume/set", body)
