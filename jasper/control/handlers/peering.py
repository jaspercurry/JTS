# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The bonded-follower pair-action forward proxy: a request that routes
toward another speaker in the household rather than being handled locally."""

from __future__ import annotations

import json
import logging
from typing import Any

from jasper.platform.log_event import log_event
from ...grouping import config as grouping_config
from ...grouping.effective_role import effective_follower_leader_addr
from ...platform.control_client import (
    PEER_RESPONSE_MAX_BYTES,
    ControlError,
    request as control_request,
)
from ._base import ControlHandlerMixin, logger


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


class PeeringRoutes(ControlHandlerMixin):
    def _maybe_forward_pair_action_to_leader(self) -> bool:
        """Bonded-follower pair-action proxy. Returns True when the request was
        handled (forwarded or rejected) and the caller must stop.

        Bonded content bypasses the follower's local CamillaDSP (the leader's
        one Camilla bakes the program), so its local volume knobs are INERT.
        These requests go verbatim to the leader and its answer is relayed, so
        every member's controls act on the PAIR.
        """
        leader = pair_follower_leader_addr()
        if leader is None:
            return False
        # Loop breaker: two speakers misconfigured as each other's follower
        # would otherwise ping-pong until a timeout stack built up.
        if self.headers.get(_PAIR_FORWARD_HEADER):
            # Drain any body first so a kept-alive connection would stay sane.
            try:
                stale = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                stale = 0
            if self.command == "POST" and stale > 0:
                self.rfile.read(stale)
            self._send_json(
                {"error": "pair forward loop (both speakers are "
                          "followers?)", "pair_leader": leader},
                status=502,
            )
            return True
        body: bytes | None = None
        if self.command == "POST":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            body = self.rfile.read(length) if length > 0 else b"{}"
        server_port = self.server.server_address[1]
        # The shared control client never follows a redirect, so the forward
        # marker is not replayed to a host nothing vetted, and its read is
        # bounded.
        try:
            resp = _pair_request(
                self.command,
                self.path,
                base_url=f"http://{leader}:{server_port}",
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
                path=self.path,
                error=str(e),
                level=logging.WARNING,
            )
            self._send_json(
                {"error": f"pair leader unreachable: {e}",
                 "pair_leader": leader},
                status=502,
            )
            return True
        if not resp.ok:
            # The leader ANSWERED: relay it verbatim. Collapsing its 400 into
            # "unreachable" would report a responding speaker as offline.
            try:
                relayed = resp.json()
            except (UnicodeDecodeError, json.JSONDecodeError):
                relayed = None
            if not isinstance(relayed, dict):
                relayed = {"error": f"pair leader error: HTTP {resp.status}"}
            relayed.setdefault("pair_leader", leader)
            log_event(
                logger,
                "pair.action_forward_rejected",
                leader=leader,
                path=self.path,
                status=resp.status,
                level=logging.WARNING,
            )
            self._send_json(relayed, status=resp.status)
            return True
        if isinstance(payload, dict):
            # So UIs can label the slider "pair volume".
            payload.setdefault("pair_leader", leader)
        self._send_json(payload)
        return True
