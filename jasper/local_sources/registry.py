# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Lifecycle resources for local music sources, plus the source arbiter.

Keep two concepts apart: persistent household intent (enable this source when
solo or leader) and effective runtime permission (may the current role run or
advertise local sources at all).
"""

from __future__ import annotations

from dataclasses import dataclass

from jasper.local_sources.music_sources import Source
from jasper.platform.service_units import LIBRESPOT_SERVICE, SHAIRPORT_SYNC_SERVICE, USBGADGET_SERVICE


@dataclass(frozen=True)
class LocalSourceLifecycle:
    """Operational resources owned by one local music source.

    ``default_enabled`` is the household intent when the wizard has not written an
    override. ``intent_unit`` is the unit whose enabled state mirrors that intent;
    Bluetooth has none, its radio and units are reconciled together.
    ``health_units`` are the units whose failure means the source needs attention:
    Bluetooth pairing is a product capability, so its agent is health-critical even
    though it carries no audio. ``park_units`` are stopped while local sources are
    role-parked.
    """

    source: Source
    default_enabled: bool
    intent_unit: str | None
    runtime_units: tuple[str, ...]
    health_units: tuple[str, ...]
    park_units: tuple[str, ...]
    advertise_units: tuple[str, ...] = ()
    audio_refresh_units: tuple[str, ...] = ()


_LIFECYCLES: tuple[LocalSourceLifecycle, ...] = (
    LocalSourceLifecycle(
        source=Source.AIRPLAY,
        default_enabled=True,
        intent_unit=SHAIRPORT_SYNC_SERVICE,
        runtime_units=(SHAIRPORT_SYNC_SERVICE, "nqptp.service"),
        health_units=(SHAIRPORT_SYNC_SERVICE, "nqptp.service"),
        park_units=(SHAIRPORT_SYNC_SERVICE, "nqptp.service"),
        advertise_units=(SHAIRPORT_SYNC_SERVICE,),
        audio_refresh_units=(SHAIRPORT_SYNC_SERVICE,),
    ),
    LocalSourceLifecycle(
        source=Source.SPOTIFY,
        default_enabled=True,
        intent_unit=LIBRESPOT_SERVICE,
        runtime_units=(LIBRESPOT_SERVICE,),
        health_units=(LIBRESPOT_SERVICE,),
        park_units=(LIBRESPOT_SERVICE,),
        advertise_units=(LIBRESPOT_SERVICE,),
        audio_refresh_units=(LIBRESPOT_SERVICE,),
    ),
    LocalSourceLifecycle(
        source=Source.BLUETOOTH,
        default_enabled=True,
        intent_unit=None,
        runtime_units=(
            "bluealsa-aplay.service",
            "bluealsa.service",
            "bt-agent.service",
        ),
        health_units=(
            "bluealsa-aplay.service",
            "bluealsa.service",
            "bt-agent.service",
        ),
        park_units=(
            "bluealsa-aplay.service",
            "bluealsa.service",
            "bt-agent.service",
        ),
        advertise_units=("bt-agent.service",),
        audio_refresh_units=("bluealsa-aplay.service",),
    ),
    LocalSourceLifecycle(
        source=Source.USBSINK,
        default_enabled=False,
        intent_unit="jasper-usbsink.service",
        runtime_units=(
            USBGADGET_SERVICE,
            "jasper-usbsink.service",
        ),
        health_units=(
            USBGADGET_SERVICE,
            "jasper-usbsink.service",
        ),
        # Not the composite gadget owner: stopping it would also drop the USB
        # management network. The source coordinator recomposes the gadget to remove
        # UAC2 while preserving NCM.
        park_units=("jasper-usbsink.service",),
        advertise_units=(USBGADGET_SERVICE,),
        audio_refresh_units=("jasper-usbsink.service",),
    ),
)


_SHARED_PARK_UNITS = ("jasper-mux.service",)


def _unique(units: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for unit in units:
        if unit in seen:
            continue
        seen.add(unit)
        out.append(unit)
    return tuple(out)


def local_source_lifecycles() -> tuple[LocalSourceLifecycle, ...]:
    return _LIFECYCLES


def local_source_lifecycle(source: Source) -> LocalSourceLifecycle:
    for lifecycle in _LIFECYCLES:
        if lifecycle.source == source:
            return lifecycle
    raise KeyError(source)


def _flatten(attr: str) -> tuple[str, ...]:
    units: list[str] = []
    for lifecycle in _LIFECYCLES:
        units.extend(getattr(lifecycle, attr))
    return _unique(tuple(units))


def local_source_park_units() -> tuple[str, ...]:
    return _unique((*_flatten("park_units"), *_SHARED_PARK_UNITS))


def local_source_audio_refresh_units() -> tuple[str, ...]:
    """Local source units safe to refresh with ``systemctl try-restart``.

    Never pass these to plain ``systemctl restart``: a dashboard audio restart must
    not resurrect a disabled optional source.
    """
    return _flatten("audio_refresh_units")
