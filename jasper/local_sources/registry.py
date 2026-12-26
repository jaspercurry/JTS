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
    ``runtime_units`` are in start order. A failure of any one of them means the
    source needs attention: Bluetooth pairing is a product capability, so its agent
    is health-critical even though it carries no audio.
    """

    source: Source
    default_enabled: bool
    intent_unit: str | None
    runtime_units: tuple[str, ...]
    park_exempt_units: tuple[str, ...] = ()
    advertise_units: tuple[str, ...] = ()
    audio_refresh_units: tuple[str, ...] = ()

    @property
    def park_units(self) -> tuple[str, ...]:
        """The units stopped while local sources are role-parked."""
        return tuple(u for u in self.runtime_units if u not in self.park_exempt_units)


_LIFECYCLES: tuple[LocalSourceLifecycle, ...] = (
    LocalSourceLifecycle(
        source=Source.AIRPLAY,
        default_enabled=True,
        intent_unit=SHAIRPORT_SYNC_SERVICE,
        # shairport-sync first: its Requires= starts nqptp.
        runtime_units=(SHAIRPORT_SYNC_SERVICE, "nqptp.service"),
        advertise_units=(SHAIRPORT_SYNC_SERVICE,),
        audio_refresh_units=(SHAIRPORT_SYNC_SERVICE,),
    ),
    LocalSourceLifecycle(
        source=Source.SPOTIFY,
        default_enabled=True,
        intent_unit=LIBRESPOT_SERVICE,
        runtime_units=(LIBRESPOT_SERVICE,),
        advertise_units=(LIBRESPOT_SERVICE,),
        audio_refresh_units=(LIBRESPOT_SERVICE,),
    ),
    LocalSourceLifecycle(
        source=Source.BLUETOOTH,
        default_enabled=True,
        intent_unit=None,
        runtime_units=(
            "bluealsa.service",
            "bluealsa-aplay.service",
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
        # Stopping the composite gadget owner would also drop the USB management
        # network. The source coordinator recomposes the gadget to remove UAC2 while
        # preserving NCM.
        park_exempt_units=(USBGADGET_SERVICE,),
        advertise_units=(USBGADGET_SERVICE,),
        audio_refresh_units=("jasper-usbsink.service",),
    ),
)


_SHARED_PARK_UNITS = ("jasper-mux.service",)


def local_source_lifecycles() -> tuple[LocalSourceLifecycle, ...]:
    return _LIFECYCLES


def local_source_lifecycle(source: Source) -> LocalSourceLifecycle:
    for lifecycle in _LIFECYCLES:
        if lifecycle.source == source:
            return lifecycle
    raise KeyError(source)


def local_source_park_units() -> tuple[str, ...]:
    parked = (unit for lifecycle in _LIFECYCLES for unit in lifecycle.park_units)
    return tuple(dict.fromkeys((*parked, *_SHARED_PARK_UNITS)))


def local_source_audio_refresh_units() -> tuple[str, ...]:
    """Local source units safe to refresh with ``systemctl try-restart``.

    Never pass these to plain ``systemctl restart``: a dashboard audio restart must
    not resurrect a disabled optional source.
    """
    return tuple(dict.fromkeys(
        unit for lifecycle in _LIFECYCLES for unit in lifecycle.audio_refresh_units
    ))
