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
from ...multiroom import config as grouping_config
from ...multiroom.effective_role import effective_follower_leader_addr
from ...platform.control_client import (
    PEER_RESPONSE_MAX_BYTES,
    ControlError,
    request as control_request,
)
from ._base import ControlHandlerMixin, logger


# Forwarded pair action requests carry this header; its presence stops a
# second hop (see PeeringRoutes._maybe_forward_pair_action_to_leader's loop
# breaker).
_PAIR_FORWARD_HEADER = "X-JTS-Pair-Forwarded"

# Patch seam scoping a test double to the forward's ONE network call;
# patching the shared client module-wide would also intercept the test
# driver's own HTTP client.
_pair_request = control_request
_PAIR_FORWARD_TIMEOUT_SECONDS = 2.5


def pair_follower_leader_addr() -> str | None:
    """The leader's handle when THIS speaker is an active bonded follower,
    else None. One tiny env-file read per call (multiroom.config.load_config
    — never the runtime derive with its systemctl/RPC probes: this gates
    every /volume request). The predicate is the shared effective-role
    reader, so a refused bond that safely landed solo does not forward local
    controls to the requested leader."""
    return effective_follower_leader_addr(grouping_config.load_config())


class PeeringRoutes(ControlHandlerMixin):
    def _maybe_forward_pair_action_to_leader(self) -> bool:
        """Bonded-follower pair-action proxy. Returns True when the request
        was handled (forwarded or rejected) and the caller must stop.

        Used by the four /volume* handlers, /transport/*, and
        /source/select — every surface where a bonded follower's local
        action must target the PAIR. While this speaker is an ACTIVE
        bonded follower its local volume knobs are INERT: bonded content
        bypasses the local CamillaDSP entirely (the leader's one Camilla
        bakes the program). So those requests are forwarded verbatim to
        the leader's control API and its answer relayed, and every
        member's volume surface controls the PAIR volume. Solo and leader
        requests never enter this path; the grouping read is one tiny
        env-file parse (load_config), NOT the heavy runtime derive — this
        sits on every volume call.
        """
        leader = pair_follower_leader_addr()
        if leader is None:
            return False
        # Loop breaker: a forwarded request never re-forwards. Two
        # speakers misconfigured as each other's follower would
        # otherwise ping-pong until a timeout stack built up.
        if self.headers.get(_PAIR_FORWARD_HEADER):
            # Drain any body before responding so connection state stays
            # sane if keep-alive is ever enabled (HTTP/1.0 today).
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
        # Through the shared control client: it never follows a redirect (so
        # the forward marker is not replayed to a host nothing vetted) and
        # its read is bounded, which `resp.read()` was not.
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
            # The leader ANSWERED — relay its status + JSON body verbatim.
            # Collapsing a 400 invalid-body reject into "unreachable"
            # would report a responding speaker as offline.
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
            # Additive marker so UIs can label the slider "pair volume".
            payload.setdefault("pair_leader", leader)
        self._send_json(payload)
        return True
