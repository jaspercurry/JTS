# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The bonded-follower pair-action forward proxy: a request that routes
toward another speaker in the household rather than being handled locally."""

from __future__ import annotations

import functools
import json
import logging
from typing import Any, Callable

from jasper.platform.http_json import JsonAnswer, JsonBodyError, Refused
from jasper.platform.log_event import log_event
from ...grouping import config as grouping_config
from ...grouping.effective_role import effective_follower_leader_addr
from ...platform.control_client import (
    PEER_RESPONSE_MAX_BYTES,
    ControlError,
    request as control_request,
)
from ._base import logger


# Its presence on a request stops a second forwarding hop.
_PAIR_FORWARD_HEADER = "X-JTS-Pair-Forwarded"

# Patch seam for the forward's ONE network call; patching the shared client
# would also intercept the test driver's own HTTP client.
_pair_request = control_request
_PAIR_FORWARD_TIMEOUT_SECONDS = 2.5


def pair_follower_leader_addr() -> str | None:
    """The leader's handle when THIS speaker is an active bonded follower, else
    None. Reads the effective role, so a refused bond that landed solo forwards
    nothing. No systemctl or RPC probe: this gates every /volume request."""
    return effective_follower_leader_addr(grouping_config.load_config())


def pair_action(route: Callable[[Any], JsonAnswer]) -> Callable[[Any], JsonAnswer]:
    """Wrap a route that acts on the PAIR: a bonded follower sends it to the leader.

    Bonded content bypasses the follower's local CamillaDSP (the leader's
    one Camilla bakes the program), so its local volume knobs are INERT.
    These requests go verbatim to the leader and its answer is relayed.
    """
    @functools.wraps(route)
    def answer(handler: Any) -> JsonAnswer:
        leader = pair_follower_leader_addr()
        return route(handler) if leader is None else _forward_to_leader(handler, leader)
    return answer


def _forward_to_leader(handler: Any, leader: str) -> JsonAnswer:
    body: bytes | None = None
    if handler.command == "POST":
        length = int(handler.headers.get("Content-Length") or "0")
        body = handler.rfile.read(length)
        # The leader would take the part that arrived for the whole body.
        if len(body) < length:
            raise JsonBodyError("incomplete_body", "incomplete JSON body")
        body = body or b"{}"
    # Loop breaker: two speakers misconfigured as each other's follower
    # would otherwise ping-pong until a timeout stack built up.
    if handler.headers.get(_PAIR_FORWARD_HEADER):
        raise Refused(
            "pair forward loop (both speakers are followers?)", 502, pair_leader=leader,
        )
    # The shared control client never follows a redirect, so the forward
    # marker is not replayed to a host nothing vetted, and its read is
    # bounded.
    try:
        resp = _pair_request(
            handler.command,
            handler.path,
            base_url=f"http://{leader}:{handler.server.server_address[1]}",
            data=body,
            timeout=_PAIR_FORWARD_TIMEOUT_SECONDS,
            headers={_PAIR_FORWARD_HEADER: "1"},
            max_bytes=PEER_RESPONSE_MAX_BYTES,
        )
        payload: Any = resp.json() if resp.ok else None
    except (ControlError, UnicodeDecodeError, json.JSONDecodeError) as e:
        log_event(
            logger,
            "pair.action_forward_failed",
            leader=leader,
            path=handler.path,
            error=str(e),
            level=logging.WARNING,
        )
        raise Refused(f"pair leader unreachable: {e}", 502, pair_leader=leader) from e
    if not resp.ok:
        # The leader ANSWERED: relay it verbatim. Collapsing its 400 into
        # "unreachable" would report a responding speaker as offline.
        try:
            payload = resp.json()
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if not isinstance(payload, dict):
            payload = {"error": f"pair leader error: HTTP {resp.status}"}
        log_event(
            logger,
            "pair.action_forward_rejected",
            leader=leader,
            path=handler.path,
            status=resp.status,
            level=logging.WARNING,
        )
    if isinstance(payload, dict):
        # So UIs can label the slider "pair volume".
        payload.setdefault("pair_leader", leader)
    return payload, 200 if resp.ok else resp.status
