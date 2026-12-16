# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""HTTP routes for the voice control-plane concern."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from ...voice.cues.manager import REASON_BUSY, REASON_UNKNOWN_SLUG
from jasper.platform.log_event import log_event
from ...platform import wire
from ...platform.uds import voice_socket_command
from jasper.platform.service_units import JASPER_VOICE_SERVICE, read_unit_states
from . import peering as _peering
from ._base import ControlHandlerMixin, logger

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
    """Return a first-class /mic payload while jasper-voice is in flight.

    The voice daemon creates its UDS socket late in startup, so during a
    restart/provider switch/unbond a missing socket means "not ready yet",
    not "offline". The distinction is drawn here so the landing page stays a
    dumb renderer of /mic state.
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
    def _get_mic(self) -> None:
        # Read mic mute state from the voice daemon's STATUS
        # response. A bonded follower intentionally parks local
        # voice, and a daemon restart temporarily lacks its UDS socket;
        # report both as first-class states instead of making every
        # client reinterpret a missing UDS as failure.
        leader = _peering.pair_follower_leader_addr()
        if leader:
            self._send_json(_bonded_follower_mic_payload(leader))
            return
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
                self._send_json(starting)
                return
            self._send_json(
                _voice_offline_mic_payload(f"voice_daemon unreachable: {e}"),
                status=503,
            )
            return
        except (RuntimeError, json.JSONDecodeError, UnicodeDecodeError) as e:
            logger.exception("mic STATUS failed")
            self._send_json({"error": str(e)}, status=502)
            return
        muted = bool(st.get("mic_muted", False))
        self._send_json(
            {
                "status": "muted" if muted else "listening",
                "available": True,
                "muted": muted,
            }
        )

    def _post_session(self) -> None:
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
                    self._send_json(
                        {"error": "source must be a non-empty token"},
                        status=400,
                    )
                    return
                try:
                    source.encode("ascii")
                except UnicodeEncodeError:
                    self._send_json(
                        {"error": "source must be ASCII"},
                        status=400,
                    )
                    return
                cmd = wire.voice_start(source.strip())
        result = self._voice_cmd_or_error(
            cmd,
            missing_error="voice_daemon not running (socket not found)",
            log_label=f"session {cmd}",
            refusal_event="session.manual_refused" if is_start else None,
        )
        if result is None:
            return
        # Result codes from voice_daemon's manual_session_*:
        #   OK / BUSY / CAP / PAUSED / MUTED / MEASURING / NOT_READY /
        #   NO_SESSION / ALREADY_ENDED / UNKNOWN_SOURCE / NO_ROOM_MIC / ERROR
        # Map non-OK outcomes to non-2xx so remote and automation
        # callers receive an actionable status.
        http_status = 200
        if result.get("result") not in ("OK", "ALREADY_ENDED", None):
            if result.get("result") in ("CAP", "PAUSED", "MUTED", "MEASURING", "NOT_READY"):
                http_status = 503
            elif result.get("result") in ("BUSY", "NO_SESSION"):
                http_status = 409
            # Both are bad REQUESTS, not transient states: the caller named a
            # source this speaker does not have, or named none on a speaker
            # whose only input is a push-to-talk source. Retrying either
            # unchanged can never succeed, so 400 rather than 503.
            elif result.get("result") in ("UNKNOWN_SOURCE", "NO_ROOM_MIC"):
                http_status = 400
            else:
                http_status = 502
        self._send_json(result, status=http_status)
        return

    def _post_cue_play(self) -> None:
        # POST /cue/play  body: {"slug": "<cue_slug>"}
        # Routes the request through voice_daemon's control
        # socket so the cue plays through the daemon's
        # already-correctly-gained TtsPlayout. A separate
        # standalone client (e.g., `jasper-cues play <slug>`)
        # would have to recreate the daemon's volume math
        # to match levels, and got it wrong (~20 dB too
        # loud). Centralising here keeps levels consistent.
        body = self._read_json()
        slug = (body.get("slug") or "").strip()
        if not slug:
            self._send_json(
                {"error": "missing 'slug' in body"},
                status=400,
            )
            return
        # Cues run ~5-6s of audio plus duck/restore plus drain.
        # 30s gives generous headroom even for the longest reasonable cue.
        result = self._voice_cmd_or_error(
            wire.voice_cue_play(slug),
            timeout=30.0,
            missing_error="voice_daemon not running",
            log_label="cue play",
        )
        if result is None:
            return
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
        self._send_json(result, status=http_status)
        return

    def _post_mic_mute(self) -> None:
        # POST /mic/mute  body: {"muted": bool}
        # Idempotent set. Forwards MUTE or UNMUTE to the voice
        # daemon's control socket, which drops mic frames at
        # the wake-loop gate (mute) or resumes (unmute) and
        # plays a short click on either edge for feedback.
        leader = _peering.pair_follower_leader_addr()
        if leader:
            payload = _bonded_follower_mic_payload(leader)
            self._send_json({**payload, "error": payload["message"]}, status=409)
            return
        body = self._read_json()
        if "muted" not in body:
            self._send_json(
                {"error": "missing 'muted' in body"},
                status=400,
            )
            return
        cmd = wire.voice_mic_mute(bool(body["muted"]))
        result = self._voice_cmd_or_error(
            cmd,
            timeout=3.0,
            missing_error="voice_daemon not running",
            log_label=f"mic {cmd}",
        )
        if result is None:
            return
        log_event(
            logger,
            "mic.set",
            muted=bool(body["muted"]),
            client=self.address_string(),
        )
        # Read back the truth from the daemon. STATUS is cheap
        # and the daemon's flag is authoritative.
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
            # If readback fails, trust the set and move on.
            muted_now = bool(body["muted"])
        self._send_json({"muted": muted_now, "result": result.get("result")})
        return
