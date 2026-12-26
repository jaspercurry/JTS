# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-voice's client for jasper-control's multi-device peering UDS.

Fail-open on every path: no peering issue can silence the speaker (ADR-0128).
"""

from __future__ import annotations

import asyncio
import logging

from ..peering.config import ARBITRATE_RPC_TIMEOUT_SEC, PEERING_UDS_PATH

logger = logging.getLogger(__name__)

# Must outlast the daemon's fail-open timeout, so a reply is never mistaken for
# silence.
DEFAULT_RPC_TIMEOUT_SEC = ARBITRATE_RPC_TIMEOUT_SEC + 0.1


class PeeringClient:
    def __init__(
        self, *, enabled: bool, socket_path: str = PEERING_UDS_PATH,
    ) -> None:
        self._enabled = enabled
        self._socket_path = socket_path
        # Empty means "no peer-tracked session".
        self._epoch: str = ""
        self._start_notice: asyncio.Task[dict | None] | None = None

    async def _send(
        self, cmd: str, *, timeout: float = DEFAULT_RPC_TIMEOUT_SEC,
    ) -> dict | None:
        """The parsed JSON response, or None when peering is disabled, the
        daemon is unreachable or any error occurs. No exception escapes."""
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
            # Peering daemon isn't running: solo behavior, not an error.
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
        """Return "WIN" when this Pi should take the turn, else "LOSE". On WIN,
        `self._epoch` is the round that `session_*` reports.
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
            return "LOSE"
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
        Sends nothing when no round is ours."""
        epoch = self._epoch
        self._epoch = ""
        start_notice, self._start_notice = self._start_notice, None
        if start_notice is not None:
            await start_notice
        if epoch:
            await self._send(f"SESSION_ENDED {epoch} {reason}")
