# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-voice's client for jasper-control's multi-device peering UDS.

Asks whether this Pi should take a wake (`arbitrate`), and tells the
peering daemon when a session opens/closes so peers stay suppressed for
its duration. Fail-open on every path — see ADR-0128.
"""

from __future__ import annotations

import asyncio
import logging

from ..peering.config import ARBITRATE_RPC_TIMEOUT_SEC

logger = logging.getLogger(__name__)

# Past the daemon's fail-open timeout, its only remaining work is one
# JSON write + drain(), no further await (uds.py:87-101, daemon.py:
# 276-282) — 0.1s covers scheduling jitter, not real work, but still
# outlasts the fail-open so a reply is never mistaken for silence.
DEFAULT_RPC_TIMEOUT_SEC = ARBITRATE_RPC_TIMEOUT_SEC + 0.1


class PeeringClient:
    def __init__(self, *, enabled: bool, socket_path: str) -> None:
        self._enabled = enabled
        self._socket_path = socket_path
        # Empty string means "no peer-tracked session": peering
        # disabled, or a remote-driven session that skipped arbitration.
        self._epoch: str = ""
        self._start_notice: asyncio.Task[dict | None] | None = None

    async def _send(
        self, cmd: str, *, timeout: float = DEFAULT_RPC_TIMEOUT_SEC,
    ) -> dict | None:
        """Send one command to jasper-control's peering UDS.

        Returns the parsed JSON response, or None if peering is
        disabled / the daemon is unreachable / any error occurs.

        This is the only place that touches the peering UDS — every
        caller is fail-open by construction (no exception escapes,
        no peering issue can silence the speaker). Callers
        differentiate "WIN-by-default" semantics by treating None
        as the no-op response."""
        if not self._enabled:
            return None
        try:
            from ..peering.uds import send_request  # lazy: optional transport stays fail-open (ADR-0128)
        except ImportError:
            return None
        try:
            return await send_request(
                self._socket_path, cmd, timeout=timeout,
            )
        except FileNotFoundError:
            # Peering daemon isn't running (mode=on in voice config
            # but mode=off / failed in jasper-control). Fall back to
            # solo behavior silently — this isn't an error condition.
            return None
        except (OSError, asyncio.TimeoutError) as e:
            logger.warning("peering %s failed: %s; treating as solo",
                           cmd.split(maxsplit=1)[0], e)
            return None
        except Exception:  # noqa: BLE001
            logger.exception(
                "peering %s raised; treating as solo",
                cmd.split(maxsplit=1)[0],
            )
            return None

    async def arbitrate(
        self,
        *,
        score: float,
        snr_db: float | None,
        rms_dbfs: float | None,
        can_serve: bool,
    ) -> str:
        """Ask jasper-control's peering daemon whether this Pi should
        take the turn. Returns "WIN" or "LOSE".

        Side effect: on WIN, sets `self._epoch` from the daemon's
        response so `session_*` can reference the same arbitration
        round. A LOSE reply carries the winner's epoch, so `_epoch`
        stays empty there.

        Fast-path: when peering is disabled OR no peering daemon is
        running OR the UDS errors, returns "WIN" immediately, and
        `_send` short-circuits before any I/O.
        """
        self._epoch = ""
        import json as _json  # noqa: PLC0415
        payload = _json.dumps({
            "score": float(score),
            "snr_db": snr_db,
            "rms_dbfs": rms_dbfs,
            "can_serve": bool(can_serve),
        })
        resp = await self._send(f"ARBITRATE {payload}")
        if resp is None:
            return "WIN"  # peering disabled or daemon unreachable
        result = (resp.get("result") or "").upper()
        if result == "LOSE":
            return "LOSE"  # reply epoch is the winner's session, not ours
        if result != "WIN":
            logger.warning(
                "peer arbitrate returned %r; defaulting to WIN", result,
            )
        self._epoch = str(resp.get("epoch") or "")
        return "WIN"

    async def session_started(self, has_turn: bool) -> None:
        """Start peer heartbeats without delaying buffered speech delivery."""
        if not has_turn or not self._enabled:
            return
        self._start_notice = asyncio.create_task(
            self._send(f"SESSION_STARTED {self._epoch}"),
            name="peering-session-started",
        )

    async def session_ended(self, reason: str) -> None:
        """Finish START before END so a slow reply cannot leave peers active.

        Sends nothing when no round is ours: a lost wake, or a session that
        skipped arbitration."""
        epoch = self._epoch
        self._epoch = ""
        start_notice, self._start_notice = self._start_notice, None
        if start_notice is not None:
            await start_notice
        if epoch:
            await self._send(f"SESSION_ENDED {epoch} {reason}")
