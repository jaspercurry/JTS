# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unix-socket RPC between jasper-voice (client) and the peering daemon.

Wire: one ASCII command line in, one JSON line out. ``ARBITRATE <json>``
blocks up to ``ARBITRATE_RPC_TIMEOUT_SEC`` and answers WIN (proceed with the
turn) or LOSE (abort); ``SESSION_STARTED`` and ``SESSION_ENDED`` answer ok.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Awaitable, Callable

from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)


# Seconds for one command line to arrive after the connect.
READ_TIMEOUT_SEC = 1.0


ArbitrateFn = Callable[[dict], Awaitable[dict]]
NotifyStartFn = Callable[[str], Awaitable[None]]
NotifyEndFn = Callable[[str, str], Awaitable[None]]


async def serve(
    *,
    path: str,
    arbitrate: ArbitrateFn,
    notify_session_started: NotifyStartFn,
    notify_session_ended: NotifyEndFn,
) -> asyncio.AbstractServer:
    """The caller closes the returned server at shutdown."""
    # A stale socket file from a previous run.
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass

    os.makedirs(os.path.dirname(path), exist_ok=True)

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=READ_TIMEOUT_SEC)
            line = raw.decode("ascii", errors="replace").strip()
            parts = line.split(maxsplit=1)
            cmd = parts[0].upper() if parts else ""
            arg = parts[1] if len(parts) > 1 else ""

            if cmd == "ARBITRATE":
                req = _parse_json_arg(arg)
                if req is None:
                    response = {"result": "ERROR", "error": "bad arbitrate args"}
                else:
                    response = await arbitrate(req)
            elif cmd == "SESSION_STARTED":
                epoch = arg.strip()
                if not epoch:
                    response = {"result": "ERROR", "error": "missing epoch"}
                else:
                    await notify_session_started(epoch)
                    response = {"result": "ok"}
            elif cmd == "SESSION_ENDED":
                pieces = arg.split(maxsplit=1)
                if not pieces:
                    response = {"result": "ERROR", "error": "missing epoch"}
                else:
                    epoch = pieces[0]
                    reason = pieces[1] if len(pieces) > 1 else ""
                    await notify_session_ended(epoch, reason)
                    response = {"result": "ok"}
            else:
                response = {"result": "ERROR", "error": f"unknown command: {cmd}"}

            writer.write((json.dumps(response) + "\n").encode("utf-8"))
            await writer.drain()
        except asyncio.TimeoutError:
            logger.warning("peering UDS: client read timed out")
        except Exception:  # noqa: BLE001
            logger.exception("peering UDS: handler failed")
            try:
                writer.write(b'{"result":"ERROR","error":"handler exception"}\n')
                await writer.drain()
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    server = await asyncio.start_unix_server(handle, path)
    # 0660 lets jasper-voice connect through the shared `jasper` group, and no
    # other local user.
    try:
        os.chmod(path, 0o660)
    except OSError as e:
        logger.warning("peering UDS: chmod %s failed: %s", path, e)
    log_event(logger, "peering.uds.listening", path=path)
    return server


def _parse_json_arg(arg: str) -> dict | None:
    if not arg:
        return None
    try:
        obj = json.loads(arg)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    return obj



async def send_request(
    path: str, cmd: str, *, timeout: float = 1.0,
) -> dict:
    """Send one command, return the parsed JSON response.

    Raises FileNotFoundError when the socket doesn't exist (daemon down), OSError
    or TimeoutError on connect/read failures, and RuntimeError when the server
    returned nothing.
    """
    async with asyncio.timeout(1.0):
        reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write((cmd + "\n").encode("ascii"))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=timeout)
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
    if not line:
        raise RuntimeError("peering daemon returned no response")
    return json.loads(line.decode("utf-8"))
