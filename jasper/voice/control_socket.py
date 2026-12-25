# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unix-domain socket server: one ASCII command line in, one JSON line out
— external IPC (jasper-control, in particular) into the wake loop."""

from __future__ import annotations

import asyncio
import json
import logging
import os

from .wake_loop import WakeLoop

logger = logging.getLogger(__name__)


async def serve(
    wake_loop: WakeLoop, socket_path: str, *, mode: int = 0o660,
) -> asyncio.AbstractServer:
    """Listen for one-line commands from external daemons.

    Wire format: line of ASCII, terminated by `\\n`. Response: a single
    JSON object terminated by `\\n`.

    Commands:
        START [source]      manual turn begins (long-press)
        END                 manual turn ends (release)
        STATUS              diagnostic snapshot
        CUE_PLAY <slug>     play a registered audio cue
        MEASURE_PAUSE       open a measurement window: drops mic frames and
                            pauses the content meter. `result=ok` whenever
                            cleanup is owned, with additive `drained`
                            evidence; BUSY if a session is active.
                            Auto-clears after
                            voice_lease.MEASUREMENT_AUTOCLEAR_SEC.
        MEASURE_RESUME      close that window. Idempotent.
        MUTE                drop mic frames and end any active session.
                            Persisted. Idempotent.
        UNMUTE              resume listening. Idempotent.
    """

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=2.0)
            except asyncio.TimeoutError:
                logger.warning("voice control socket: client read timed out")
                return
            line = raw.decode("ascii", errors="replace").strip()
            parts = line.split(maxsplit=1)
            cmd = parts[0].upper() if parts else ""
            arg = parts[1] if len(parts) > 1 else ""
            result: dict[str, object]
            if cmd == "START":
                result = {
                    "result": await wake_loop.manual_session_start(arg or None),
                }
            elif cmd == "END":
                result = {"result": await wake_loop.manual_session_end()}
            elif cmd == "STATUS":
                result = wake_loop.session_status()
            elif cmd == "CUE_PLAY":
                result = {"result": await wake_loop.play_cue(arg)}
            elif cmd == "MEASURE_PAUSE":
                result = await wake_loop.measurement_hold.pause_response()
            elif cmd == "MEASURE_RESUME":
                result = {"result": await wake_loop.measurement_hold.resume()}
            elif cmd == "MUTE":
                result = {"result": await wake_loop.mute_mic()}
            elif cmd == "UNMUTE":
                result = {"result": await wake_loop.unmute_mic()}
            else:
                result = {"result": "UNKNOWN", "command": cmd}
            writer.write((json.dumps(result) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception as e:  # noqa: BLE001
            logger.exception("voice control socket handler failed: %s", e)
            try:
                writer.write(b'{"result":"ERROR"}\n')
                await writer.drain()
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    # A stale file from a crashed prior run blocks bind().
    try:
        os.unlink(socket_path)
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(socket_path), exist_ok=True)
    server = await asyncio.start_unix_server(handle, socket_path)
    try:
        os.chmod(socket_path, mode)
    except OSError as e:
        logger.warning("voice control socket chmod failed: %s", e)
    logger.info("voice control socket: %s", socket_path)
    return server


# Bound a handler still active at SIGTERM so later teardown can run.
CONTROL_SOCKET_CLOSE_TIMEOUT_SEC = 2.0


async def close(server: asyncio.AbstractServer) -> None:
    """`Server.__aexit__` awaits `wait_closed()` unbounded."""
    server.close()
    await asyncio.wait_for(server.wait_closed(), CONTROL_SOCKET_CLOSE_TIMEOUT_SEC)
