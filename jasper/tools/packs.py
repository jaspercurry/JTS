# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Capability-pack registry: one typed ``ToolDeps`` bundle, not a DI container.

The ``TOOL_PACKS`` order is load-bearing (models over-rely on tool order);
``tests/_tool_pack_contract.py`` pins it. One broken pack contributes no tools
instead of crashing the daemon. Packs have no ``aclose`` lifecycle because
ordinary tools own no connection pool. See ADR-0338.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .registry import PackOutcome, Tool, build_tool
from jasper.platform.log_event import log_event
from .tool_state import read_tool_state
from .audio import make_audio_tools
from .calendar import make_calendar_tools
from .diagnostic import make_diagnostic_tools
from .gmail import make_gmail_tools
from .home_assistant import make_home_assistant_tools
from .spotify import make_spotify_tools
from .time import make_time_tools
from .timer import make_timer_tools
from .transport import make_transport_tools
from .travel_routes import make_travel_routes_tools
from .weather import make_weather_tools

if TYPE_CHECKING:
    from jasper.tools.google_creds import GoogleClients
    from jasper.tools.google_routes import GoogleRoutesClient
    from jasper.tools.home_assistant_client import HAClient
    from jasper.local_sources.renderer import RendererClient
    from jasper.local_sources.spotify_router import Router
    from jasper.tools.timers import TimerScheduler
    from jasper.volume.volume_coordinator import VolumeCoordinator
    from jasper.voice.wake_events import WakeEventStore
    from jasper.tools.weather_client import WeatherClient
    from .registry import Tool, ToolRegistry
    from .untrusted import UntrustedContentMonitor

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolDeps:
    """Everything a tool pack's build/gate needs.

    Typed, so the daemon's construction is checked against a field-swap. A
    factory touches no dep at build time, so None/sentinel deps build the same
    schema as live ones."""
    volume_coordinator: VolumeCoordinator
    renderer: RendererClient
    router: Router | None  # Spotify Router, already resolved by the daemon
    weather: WeatherClient
    spotify_device_name: str
    spotify_setup_url: str
    google_setup_url: str
    # Pre-built by jasper.tools.transit_pack.active_transit, which owns the
    # aclose lifecycle.
    transit_tools: Iterable[Callable[..., Any]]
    google_routes: GoogleRoutesClient | None
    ha: HAClient | None
    timer_scheduler: TimerScheduler | None
    google_clients: GoogleClients | None
    wake_event_store: WakeEventStore | None
    # gmail/calendar stamp it and home_assistant reads it. None is fail-safe:
    # home_assistant always confirms.
    untrusted_monitor: UntrustedContentMonitor | None = None


@dataclass(frozen=True)
class CatalogPack:
    """Optional user-facing grouping for the /assistant/tools/ catalog.

    Separate from CapabilityPack, the registration/fault-isolation unit: several
    internal packs may share one catalog pack (calendar + gmail -> Google), or
    leave it unset for standalone rows.
    """
    id: str
    title: str
    summary: str
    setup_url: str | None = None
    # True when the pack's tools are withheld until the user configures it.
    setup_required: bool = False


if TYPE_CHECKING:
    ToolBuildItem = Callable[..., Any] | Tool
else:
    ToolBuildItem = Any


@dataclass(frozen=True)
class CapabilityPack:
    """`build(deps)` returns decorated callables or already-built `Tool`
    objects, in registration order. `gate(deps)` decides whether `build` runs
    at all; most factories self-gate on a None dep instead.
    """
    name: str
    build: Callable[[Any], Iterable[ToolBuildItem]]
    gate: Callable[[Any], bool] = lambda _d: True
    category: str = "Utilities"
    catalog_pack: CatalogPack | None = None


def outcomes_to_state(outcomes: Iterable[PackOutcome]) -> list[dict[str, Any]]:
    """The wire shape of /state.voice.tool_packs, shared by the daemon and the
    doctor."""
    return [
        {
            "name": o.name,
            "status": o.status,
            "tool_count": o.tool_count,
            "error": o.error,
        }
        for o in outcomes
    ]


def _google_ready(d: ToolDeps) -> bool:
    # Stricter than make_calendar_tools' own `clients is None` self-gate, so the
    # model never sees a tool whose every call fails with "no accounts linked".
    return d.google_clients is not None and bool(d.google_clients.list_account_names())


PLAYBACK_PACK = CatalogPack(
    "playback",
    "Playback",
    "General volume and transport controls for the active source.",
)
SPOTIFY_PACK = CatalogPack(
    "spotify",
    "Spotify",
    "Search, play, and queue music through configured Spotify accounts.",
    setup_url="/spotify/",
)
NYC_TRANSIT_PACK = CatalogPack(
    "nyc-transit",
    "NYC Transit",
    "Subway, bus, and Citi Bike arrivals from the configured NYC stops.",
    setup_url="/assistant/transit/",
    setup_required=True,
)
TRAVEL_ROUTES_PACK = CatalogPack(
    "travel-routes",
    "Travel Time",
    "Destination ETAs and route overviews from the speaker's saved location.",
    setup_url="/assistant/transit/",
    setup_required=True,
)
HOME_ASSISTANT_PACK = CatalogPack(
    "home-assistant",
    "Home Assistant",
    "Relay household device, scene, script, and state requests.",
    setup_url="/assistant/ha/",
    setup_required=True,
)
TIMERS_PACK = CatalogPack(
    "timers",
    "Timers",
    "Set, list, update, and cancel household timers.",
)
GOOGLE_PACK = CatalogPack(
    "google",
    "Google",
    "Read calendar and Gmail data from linked Google accounts.",
    setup_url="/assistant/google/",
    setup_required=True,
)
WEATHER_PACK = CatalogPack(
    "weather",
    "Weather",
    "Current conditions and forecast answers for the configured location.",
    setup_url="/assistant/weather/",
)
TIME_PACK = CatalogPack(
    "time",
    "Time",
    "Local time and date answers for the speaker's configured location.",
)
DIAGNOSTIC_PACK = CatalogPack(
    "diagnostic",
    "Diagnostics",
    "Recent wake-event troubleshooting helpers.",
)


# Order is load-bearing: see the module docstring.
TOOL_PACKS: tuple[CapabilityPack, ...] = (
    CapabilityPack(
        "audio", lambda d: make_audio_tools(d.volume_coordinator),
        category="Music", catalog_pack=PLAYBACK_PACK,
    ),
    CapabilityPack(
        "transport", lambda d: make_transport_tools(d.renderer, d.router),
        category="Music", catalog_pack=PLAYBACK_PACK,
    ),
    CapabilityPack(
        "spotify",
        lambda d: make_spotify_tools(
            d.router,
            d.renderer,
            d.spotify_device_name,
            d.spotify_setup_url,
        ),
        category="Music",
        catalog_pack=SPOTIFY_PACK,
    ),
    CapabilityPack(
        "weather",
        lambda d: make_weather_tools(d.weather),
        category="Utilities",
        catalog_pack=WEATHER_PACK,
    ),
    CapabilityPack(
        "transit", lambda d: d.transit_tools,
        category="Transit", catalog_pack=NYC_TRANSIT_PACK,
    ),
    CapabilityPack(
        "travel_routes",
        lambda d: make_travel_routes_tools(d.google_routes),
        category="Transit",
        catalog_pack=TRAVEL_ROUTES_PACK,
    ),
    CapabilityPack(
        "home_assistant",
        lambda d: make_home_assistant_tools(d.ha, monitor=d.untrusted_monitor),
        category="Smart Home",
        catalog_pack=HOME_ASSISTANT_PACK,
    ),
    CapabilityPack(
        "time",
        lambda _d: make_time_tools(),
        category="Utilities",
        catalog_pack=TIME_PACK,
    ),
    # timer's factory does NOT self-gate on None, so the gate is load-bearing.
    CapabilityPack(
        "timer",
        lambda d: make_timer_tools(d.timer_scheduler),
        gate=lambda d: d.timer_scheduler is not None,
        category="Productivity",
        catalog_pack=TIMERS_PACK,
    ),
    CapabilityPack(
        "calendar",
        lambda d: make_calendar_tools(
            d.google_clients, d.google_setup_url, monitor=d.untrusted_monitor,
        ),
        gate=_google_ready,
        category="Productivity",
        catalog_pack=GOOGLE_PACK,
    ),
    CapabilityPack(
        "gmail",
        lambda d: make_gmail_tools(
            d.google_clients, d.google_setup_url, monitor=d.untrusted_monitor,
        ),
        gate=_google_ready,
        category="Productivity",
        catalog_pack=GOOGLE_PACK,
    ),
    CapabilityPack(
        "diagnostic",
        lambda d: make_diagnostic_tools(d.wake_event_store),
        category="System",
        catalog_pack=DIAGNOSTIC_PACK,
    ),
)


def _register_pack(
    registry: "ToolRegistry", deps: Any, pack: CapabilityPack,
    disabled: frozenset[str], disabled_packs: frozenset[str], claimed_names: set[str],
) -> PackOutcome:
    originals: dict[str, tuple[bool, Any, str | None]] = {}
    pack_claimed_names: list[str] = []

    def remember_original(name: str) -> None:
        if name not in originals:
            originals[name] = (
                name in registry.tools,
                registry.tools.get(name),
                registry.tool_packs.get(name),
            )

    try:
        if not pack.gate(deps):
            return PackOutcome(pack.name, "skipped")
        # Materialize inside the guard: a lazy generator may raise mid-iteration.
        fns = list(pack.build(deps))

        pack_disabled = (
            pack.catalog_pack is not None
            and pack.catalog_pack.id in disabled_packs
        )
        registered = 0
        seen_in_pack: set[str] = set()
        for item in fns:
            t = item if isinstance(item, Tool) else build_tool(item)
            declared_name = t.name
            if declared_name in claimed_names or declared_name in seen_in_pack:
                raise ValueError(
                    "duplicate tool name "
                    f"{declared_name!r} in pack {pack.name!r}",
                )
            seen_in_pack.add(declared_name)
            claimed_names.add(declared_name)
            pack_claimed_names.append(declared_name)
            remember_original(declared_name)
            registry.register_tool(t)
            registry.tool_packs[t.name] = pack.name
            if pack_disabled or t.name in disabled:
                # Registered, then removed by user choice: works regardless of
                # the declared @tool name vs fn.__name__.
                del registry.tools[t.name]
                registry.tool_packs.pop(t.name, None)
                log_event(
                    logger, "tool.disabled", name=t.name, pack=pack.name,
                    disabled_by_pack=pack_disabled,
                )
                continue
            registered += 1
    except Exception as e:  # noqa: BLE001
        # One transaction: a bad contributor must not stop sibling packs or
        # leave a half-registered pack behind.
        for name, (had_tool, old_tool, old_pack) in reversed(
            list(originals.items()),
        ):
            if had_tool:
                registry.tools[name] = old_tool
            else:
                registry.tools.pop(name, None)
            if old_pack is not None:
                registry.tool_packs[name] = old_pack
            else:
                registry.tool_packs.pop(name, None)
        for name in pack_claimed_names:
            claimed_names.discard(name)
        log_event(
            logger,
            "tool_pack.build_failed",
            pack=pack.name,
            level=logging.ERROR,
            exc_info=True,
        )
        return PackOutcome(pack.name, "failed", error=repr(e))
    return PackOutcome(pack.name, "registered", tool_count=registered)


def register_packs(
    registry: "ToolRegistry",
    deps: Any,
    *,
    disabled: "frozenset[str] | None" = None,
    disabled_packs: "frozenset[str] | None" = None,
    packs: Iterable[CapabilityPack] | None = None,
) -> list[PackOutcome]:
    if disabled is None or disabled_packs is None:
        state = read_tool_state()
        if disabled is None:
            disabled = state.disabled_tools
        if disabled_packs is None:
            disabled_packs = state.disabled_packs
    selected_packs = TOOL_PACKS if packs is None else tuple(packs)
    claimed_names = set(registry.tools)
    return [
        _register_pack(registry, deps, pack, disabled, disabled_packs, claimed_names)
        for pack in selected_packs
    ]
