# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One-shot mDNS-SD browse primitive: one service type to its live LAN instances.

Returns raw parsed facts; display labels, self-filtering and caching are the
caller's policy. ``browse_once`` never raises and drops instances that do not
resolve to an address, so the speaker-name collision check browses on its own
(a name conflict is real without an A record). ``zeroconf`` is imported lazily.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DiscoveredService:
    """One resolved mDNS-SD instance.

    ``name`` is the full instance name, e.g.
    ``"JTS jasper-control on jts3._jasper-control._tcp.local."``; ``server`` is the SRV
    target host, e.g. ``"jts3.local."``; ``addresses`` is never empty; ``port`` is ``0`` if
    zeroconf reported none.
    """

    name: str
    server: str
    addresses: tuple[str, ...]
    port: int
    txt: dict[str, str]


def browse_once(service_type: str, *, timeout: float = 2.0) -> list[DiscoveredService]:
    """Best-effort one-shot mDNS-SD browse of ``service_type``: every instance that appears
    over ``timeout`` seconds, resolved. IPv4-only. Never raises; a total failure returns
    ``[]``.

    ``service_type`` carries the trailing dot, e.g. ``"_jasper-control._tcp.local."``.
    """

    async def _browse() -> list[DiscoveredService]:
        try:
            from zeroconf import IPVersion, ServiceStateChange
            from zeroconf.asyncio import (
                AsyncServiceBrowser,
                AsyncServiceInfo,
                AsyncZeroconf,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("mdns: zeroconf unavailable: %s", e)
            return []

        aiozc = AsyncZeroconf(ip_version=IPVersion.V4Only)
        loop = asyncio.get_running_loop()
        names: list[str] = []

        def _on_change(zeroconf, service_type, name, state_change):  # noqa: ANN001
            # zeroconf calls us from its own thread; hop onto the loop thread to mutate
            # `names`.
            if state_change in (
                ServiceStateChange.Added,
                ServiceStateChange.Updated,
            ):
                loop.call_soon_threadsafe(names.append, name)

        browser = AsyncServiceBrowser(
            aiozc.zeroconf, [service_type], handlers=[_on_change],
        )
        try:
            await asyncio.sleep(timeout)
            out: list[DiscoveredService] = []
            for name in list(dict.fromkeys(names)):  # de-dupe, keep order
                info = AsyncServiceInfo(service_type, name)
                try:
                    ok = await info.async_request(aiozc.zeroconf, 3000)
                except Exception:  # noqa: BLE001
                    logger.debug("mdns: resolve failed for %s", name, exc_info=True)
                    continue
                if not ok:
                    continue
                try:
                    addresses = (
                        info.parsed_scoped_addresses()
                        if hasattr(info, "parsed_scoped_addresses")
                        else info.parsed_addresses()
                    )
                except Exception:  # noqa: BLE001
                    addresses = []
                if not addresses:
                    continue
                txt: dict[str, str] = {}
                for k, v in (info.properties or {}).items():
                    try:
                        key = (
                            k.decode("utf-8", "replace") if isinstance(k, bytes) else str(k)
                        )
                        val = (
                            v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)
                        ) if v is not None else ""
                        txt[key] = val
                    except Exception:  # noqa: BLE001
                        continue
                out.append(
                    DiscoveredService(
                        name=name,
                        server=getattr(info, "server", "") or "",
                        addresses=tuple(str(a) for a in addresses),
                        port=int(info.port or 0),
                        txt=txt,
                    )
                )
            return out
        finally:
            try:
                await browser.async_cancel()
            finally:
                await aiozc.async_close()

    try:
        return asyncio.run(_browse())
    except Exception:  # noqa: BLE001
        logger.exception("mdns: browse_once(%s) failed", service_type)
        return []


def instance_label(full_name: str, service_type: str) -> str:
    """A full mDNS instance name as a display-safe label: strips the ``service_type`` suffix
    and unescapes avahi's ``\\032`` space encoding."""
    name = full_name.rstrip(".")
    suffix = "." + service_type.rstrip(".")
    if name.endswith(suffix):
        name = name[: -len(suffix)]
    return name.replace("\\032", " ").strip()
