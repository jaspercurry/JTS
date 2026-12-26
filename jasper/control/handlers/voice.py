# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""HTTP routes for the voice control-plane concern."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from ...voice.cues.manager import REASON_BUSY, REASON_UNKNOWN_SLUG
from jasper.platform.http_json import JsonAnswer, Refused
from jasper.platform.log_event import log_event
from ...platform import wire
from ...platform.uds import voice_socket_command
from jasper.platform.service_units import JASPER_VOICE_SERVICE, read_unit_states
from . import peering as _peering
from ._base import ControlHandlerMixin, logger, refusing_failure

_VOICE_TRANSIENT_ACTIVE_STATES = frozenset({
    "activating",
    "deactivating",
    "reloading",
})
# Bounds the /mic request this read sits on; a wedged systemd must not hold it.
_VOICE_UNIT_SHOW_TIMEOUT_SECONDS = 1.0


def _bonded_follower_mic_payload(leader: str) -> dict[str, Any]:
    return {
        "status": "parked",
        "reason": "bonded_follower",
        "available": False,
        "muted": True,
        "pair_leader": leader,
        "message": "Paired — the assistant listens on the pair leader",
    }


def _voice_starting_mic_payload() -> dict[str, Any] | None:
    """A first-class /mic payload while jasper-voice is starting: the daemon
    creates its UDS socket late in startup, so a missing socket then means "not
    ready yet", not "offline".
    """
    states = read_unit_states(
        (JASPER_VOICE_SERVICE,), timeout=_VOICE_UNIT_SHOW_TIMEOUT_SECONDS,
    )
    record = (states or {}).get(JASPER_VOICE_SERVICE) or {}
    active_state = str(record.get("active_state") or "")
    if active_state not in _VOICE_TRANSIENT_ACTIVE_STATES:
        return None
    return {
        "status": "starting",
        "reason": "voice_daemon_starting",
        "available": False,
        "muted": True,
        "message": "Voice control is restarting",
        "unit": {
            "name": JASPER_VOICE_SERVICE,
            "active_state": active_state,
            "sub_state": record.get("sub_state"),
            "result": record.get("result"),
        },
    }


def _voice_offline_mic_payload(error: str) -> dict[str, Any]:
    return {
        "status": "offline",
        "reason": "voice_daemon_unreachable",
        "available": False,
        "muted": True,
        "message": "Voice control offline",
        "error": error,
    }


class VoiceRoutes(ControlHandlerMixin):
    def _voice_command(
        self,
        cmd: str,
        *,
        label: str,
        missing_error: str = "voice_daemon not running",
        refusal_event: str | None = None,
        **options: Any,
    ) -> dict[str, Any]:
        with refusing_failure(label):
            try:
                return asyncio.run(
                    voice_socket_command(self._voice_socket_path, cmd, **options),
                )
            except (OSError, asyncio.TimeoutError) as e:
                # The daemon could not be reached right now.
                if refusal_event:
                    log_event(
                        logger, refusal_event,
                        reason="voice_daemon_unreachable", cmd=cmd,
                    )
                raise Refused(
                    missing_error if isinstance(e, FileNotFoundError)
                    else f"voice_daemon unreachable: {e}",
                    503, reason="voice_daemon_unreachable",
                ) from e

    def _get_mic(self) -> JsonAnswer:
        # A bonded follower parks local voice on purpose, and a restarting daemon
        # has no UDS socket yet: both are first-class states, not failures.
        leader = _peering.pair_follower_leader_addr()
        if leader:
            return _bonded_follower_mic_payload(leader)
        try:
            st = asyncio.run(
                voice_socket_command(
                    self._voice_socket_path,
                    wire.STATUS,
                    timeout=2.0,
                ),
            )
        except (FileNotFoundError, OSError, asyncio.TimeoutError) as e:
            starting = _voice_starting_mic_payload()
            if starting is not None:
                return starting
            return _voice_offline_mic_payload(f"voice_daemon unreachable: {e}"), 503
        except (RuntimeError, json.JSONDecodeError, UnicodeDecodeError) as e:
            logger.exception("mic STATUS failed")
            raise Refused(str(e), 502) from e
        muted = bool(st.get("mic_muted", False))
        return {
            "status": "muted" if muted else "listening",
            "available": True,
            "muted": muted,
        }

    def _post_session(self) -> JsonAnswer:
        is_start = self.path.endswith("start")
        cmd = wire.voice_start() if is_start else wire.VOICE_END
        if is_start:
            payload = self._read_json()
            source = payload.get("source")
            if source is not None:
                if (
                    not isinstance(source, str)
                    or not source.strip()
                    or any(ch.isspace() for ch in source)
                ):
                    raise Refused("source must be a non-empty token")
                try:
                    source.encode("ascii")
                except UnicodeEncodeError:
                    raise Refused("source must be ASCII")
                cmd = wire.voice_start(source.strip())
        result = self._voice_command(
            cmd,
            missing_error="voice_daemon not running (socket not found)",
            label=f"session {cmd}",
            refusal_event="session.manual_refused" if is_start else None,
        )
        # Non-OK outcomes map to non-2xx so remote and automation callers get an
        # actionable status.
        http_status = 200
        if result.get("result") not in ("OK", None):
            if result.get("result") in ("CAP", "PAUSED", "MUTED", "MEASURING", "NOT_READY"):
                http_status = 503
            elif result.get("result") in ("BUSY", "NO_SESSION"):
                http_status = 409
            # Bad REQUESTS, not transient states: the caller named a source this
            # speaker does not have, or named none on a speaker whose only input
            # is push-to-talk. A retry can never succeed, so 400 and not 503.
            elif result.get("result") in ("UNKNOWN_SOURCE", "NO_ROOM_MIC"):
                http_status = 400
            else:
                http_status = 502
        return result, http_status

    def _post_cue_play(self) -> JsonAnswer:
        # POST /cue/play  body: {"slug": "<cue_slug>"}
        # Through the voice daemon, so the cue plays at its TtsPlayout's gain; a
        # standalone client would have to recreate that volume math.
        body = self._read_json()
        slug = (body.get("slug") or "").strip()
        if not slug:
            raise Refused("missing 'slug' in body")
        # A cue runs ~5-6 s of audio plus duck, restore and drain.
        result = self._voice_command(
            wire.voice_cue_play(slug), timeout=30.0, label="cue play",
        )
        http_status = 200
        if result.get("result") == "missing_slug":
            http_status = 400
        elif result.get("result") == REASON_UNKNOWN_SLUG:
            http_status = 404
        elif result.get("result") == "cues_not_configured":
            http_status = 503
        elif result.get("result") == REASON_BUSY:
            http_status = 409
        elif result.get("result") != "ok":
            http_status = 502
        return result, http_status

    def _post_mic_mute(self) -> JsonAnswer:
        # POST /mic/mute  body: {"muted": bool}. Idempotent set. The voice daemon
        # drops mic frames at the wake-loop gate and plays a click on either edge.
        leader = _peering.pair_follower_leader_addr()
        if leader:
            payload = _bonded_follower_mic_payload(leader)
            return {**payload, "error": payload["message"]}, 409
        body = self._read_json()
        if "muted" not in body:
            raise Refused("missing 'muted' in body")
        cmd = wire.voice_mic_mute(bool(body["muted"]))
        result = self._voice_command(cmd, timeout=3.0, label=f"mic {cmd}")
        log_event(
            logger,
            "mic.set",
            muted=bool(body["muted"]),
            client=self.address_string(),
        )
        # Read back the truth: the daemon's flag is authoritative.
        try:
            st = asyncio.run(
                voice_socket_command(
                    self._voice_socket_path,
                    wire.STATUS,
                    timeout=2.0,
                )
            )
            muted_now = bool(st.get("mic_muted", False))
        except Exception:  # noqa: BLE001
            muted_now = bool(body["muted"])
        return {"muted": muted_now, "result": result.get("result")}
