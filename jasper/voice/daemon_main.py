# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Voice daemon startup and command entry point."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar

from jasper.platform.log_event import log_event

if TYPE_CHECKING:
    from jasper.tools.google_routes import GoogleRoutesClient

from jasper.platform import flight_recorder
from ..tools.transit_pack import active_transit
from jasper.voice.mic_capture import InputDeviceUnavailable, make_mic_capture
from jasper.voice.tts_playout import TtsPlayout
from jasper.voice.assistant_loudness import active_voice_identity, ensure_seed_profile
from jasper.camilla.client import (
    CamillaController,
    set_canonical_target_db_provider,
)
from .config import Config, VoiceConfigError, VoiceProviderNotConfigured
from jasper.voice.conversation_history import (
    ConversationStore,
    read_settings as read_conversation_settings,
)
from .cues.factory import build_cue_tts_backend
from .cues.manager import AudioCueManager
from .cues.park import announce_park
from .cues.registry import (
    VOICE_ASSETS_MISSING_CUE_SLUG,
    VOICE_NOT_SET_UP_CUE_SLUG,
)
from jasper.tools.google_creds import GoogleClients, build_google_clients
from jasper.tools.google_routes import build_google_routes_client
from jasper.tools.home_assistant_client import HAClient, build_ha_client
from jasper.identity.install_profile import (
    install_profile_supports_wake_detection,
    read_install_profile,
)
from jasper.local_sources.renderer import RendererClient
from jasper.local_sources.spotify_router import Router, build_router_or_none
from jasper.tools.timers import Timer, TimerScheduler, announcement_text
from ..tools.registry import ToolRegistry
from ..tools.untrusted import UntrustedContentMonitor
from ..tools.packs import ToolDeps, outcomes_to_state, register_packs
from ..tools.tool_prompt_overrides import read_prompt_overrides
from ..tools.tool_state import read_tool_state
from ..tools.catalog import DEFAULT_CATALOG_PATH, write_catalog
from .catalog import provider_by_id, resolve
from jasper.voice.usage import (
    BillableActivityMeter,
    Pricing,
    SpendCap,
    UsageStore,
    load_pricing_overrides,
    pricing_for_model,
)
from jasper.voice.usage_writer import VoiceUsageStore
from jasper.voice.vad import SpeechVADSetupError
from ..voice import control_socket as control_socket_mod
from ..voice.assistant_output import FanInDucker
from ..voice.input_policy import (
    EffectiveSpeechInputPolicy,
    build_effective_speech_input_policy,
)
from ..voice.prompt import build_system_instruction
from ..voice.session import LiveConnection
from jasper.volume.volume_coordinator import VolumeCoordinator, build_volume_coordinator
from jasper.camilla.volume_owner import install_volume_owner
from jasper.voice.wake import WakeWordDetector
from jasper.voice.wake_events import WakeEventStore
from jasper.platform.watchdog import Heartbeat
from jasper.tools.weather_client import WeatherClient
from .wake_loop import (
    VOICE_MIC_UNAVAILABLE_EXIT,
    VOICE_PROVIDER_NOT_CONFIGURED_EXIT,
    VOICE_STARTUP_CONFIG_ERROR_EXIT,
    WakeLoop,
)
from ._tasks import cancel_tracked_tasks, track_task
from .content_activity import ContentActivityTracker
from .push_to_talk import ManualMicRuntime
from .wake_detect import CAPTURE_RING_FRAMES, LegRuntime, configured_wake_legs
from jasper.platform.logging_setup import configure_logging

logger = logging.getLogger(__name__)

HEARTBEAT_STALE_THRESHOLD_SEC = 5.0

_T = TypeVar("_T")


def _wire_billable_activity_meter(
    *,
    connection: LiveConnection,
    usage_store: UsageStore,
    provider: str,
    flat_per_hour_usd: float,
) -> None:
    """Wire flat-rate realtime billing. A token-billed provider needs none."""
    if flat_per_hour_usd <= 0:
        return

    connection.set_billable_activity_meter(BillableActivityMeter(
        usage_store, provider, flat_per_hour_usd,
    ))
    logger.info(
        "realtime activity meter: enabled for %s at $%.2f/hour",
        provider, flat_per_hour_usd,
    )


def _active_voice(cfg: Config) -> str:
    provider, _model, voice = active_voice_identity(cfg)
    return voice or f"<unknown:{provider}>"


def _require_usable_input(
    legs: list[LegRuntime],
    manual_mics: list[ManualMicRuntime],
    declared_manual_devices: Iterable[str],
) -> None:
    """Refuse to run a daemon that can never hear anything.

    A primary leg that fails to open raises in the leg factory. This is the
    backstop for a speaker with no room mic (issue #2205) whose accessory
    sources all failed to open: `_open_manual_mics` skips a bad source, so
    without this the daemon would log "ready", pat its watchdog and be deaf.
    """
    if legs or manual_mics:
        return
    raise InputDeviceUnavailable(
        ",".join(declared_manual_devices) or "<none>",
        RuntimeError("no usable mic source: no wake leg, no manual mic"),
    )


def _wake_detection_supported() -> bool:
    """Whether the install profile grants always-on wake inference.

    Fails OPEN on an unparseable marker: a raised ``ValueError`` would climb
    ``Restart=on-failure`` into a ``failed`` park over a corrupt marker file.
    """
    try:
        profile = read_install_profile()
    except ValueError as e:
        log_event(
            logger,
            "voice.install_profile_unreadable",
            detail=str(e),
            level=logging.WARNING,
        )
        return True
    return install_profile_supports_wake_detection(profile)


def _wake_ready_detail(cfg: Config, planned_wake_legs: list) -> str:
    """The startup line's ``wake=`` field.

    Keyed on the RESOLVED leg plan, never on ``cfg.wake_model`` alone: naming
    the model on a speaker with no wake leg would tell an operator that wake
    detection is live on a box that will never wake.
    """
    return cfg.wake_model if planned_wake_legs else "disabled(no wake leg)"


def _tts_ready_detail(cfg: Config) -> str:
    """The startup line's ``tts_socket=`` field: where assistant audio
    enters (fan-in solo, outputd when a bonded member overrides it)."""
    return f"tts_socket={cfg.tts_outputd_socket}"


def _make_connection(
    cfg: Config,
    *,
    speech_policy: EffectiveSpeechInputPolicy | None = None,
) -> LiveConnection:
    """The catalog entry names the adapter, imported here so the daemon loads
    only the selected provider's SDK (ADR-0226)."""
    if speech_policy is None:
        speech_policy = build_effective_speech_input_policy(cfg)
    entry = provider_by_id(cfg.voice_provider)
    if entry is None:
        raise RuntimeError(f"unsupported voice provider: {cfg.voice_provider}")
    connection: LiveConnection = resolve(entry.connection).from_config(cfg, speech_policy)
    return connection


def _build_cues_manager(
    cfg: Config, tts: TtsPlayout | None = None,
) -> AudioCueManager:
    """`tts` may be None: cue-aware tools (timer pre-render) register before
    the TtsPlayout opens, and `attach_tts` wires it later."""
    import urllib.parse
    hostname = (
        urllib.parse.urlparse(cfg.management_url).hostname or "this speaker"
    )
    backend, voice = build_cue_tts_backend(cfg)
    if backend is not None:
        logger.info(
            "cue tts: provider=%s model=%s voice=%s",
            cfg.voice_provider, getattr(backend, "model", "?"), voice,
        )
    return AudioCueManager(
        sounds_dir=cfg.sounds_dir,
        hostname=hostname,
        voice=voice,
        backend=backend,
        tts_playout=tts,
    )


def _schedule_cue_regen(
    manager: AudioCueManager,
    task_set: set[asyncio.Task],
) -> None:
    """Bake any missing / stale cues in the background. A failure is logged,
    never raised: the daemon must still come up."""
    async def _run() -> None:
        try:
            written = await asyncio.to_thread(manager.regenerate)
        except RuntimeError as e:
            logger.warning("cue regen skipped: %s", e)
            return
        except Exception as e:  # noqa: BLE001
            logger.warning("cue regen failed: %s", e)
            return
        if written:
            logger.info("cue regen wrote %d new cue(s): %s", len(written), written)
        else:
            logger.info("cue regen: all cues already cached")

    track_task(
        asyncio.create_task(_run(), name="jasper-cues-regen"),
        task_set,
        label="jasper-cues-regen",
    )


def _schedule_assistant_loudness_seed(
    cfg: Config,
    task_set: set[asyncio.Task],
) -> None:
    """Seed the loudness profile with a silent provider TTS request. Opt-in,
    because the request is paid."""
    if not cfg.assistant_loudness_auto_seed:
        return

    async def _run() -> None:
        await asyncio.sleep(2.0)
        try:
            profile = await asyncio.to_thread(
                ensure_seed_profile,
                cfg,
                path=cfg.assistant_loudness_profile_path,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("assistant loudness seed failed: %s", e)
            return
        if profile is not None:
            logger.info(
                "assistant loudness seed ready: provider=%s model=%s "
                "voice=%s source_lufs=%.1f confidence=%.2f",
                profile.provider, profile.model, profile.voice,
                profile.source_lufs, profile.confidence,
            )

    track_task(
        asyncio.create_task(_run(), name="assistant-loudness-seed"),
        task_set,
        label="assistant-loudness-seed",
    )


def _build_router(cfg: Config) -> Router | None:
    """Logs an empty start, so a "Spotify tools are silent" report has a
    trail."""
    router = build_router_or_none(
        client_id=cfg.spotify_client_id,
        redirect_uri=cfg.spotify_redirect_uri,
        accounts_path=cfg.spotify_accounts_path,
    )
    if router is not None and not router.clients:
        log_event(
            logger,
            "spotify.startup_empty",
            statuses=[(s.name, s.state) for s in router.statuses],
            setup_url=cfg.spotify_setup_url,
        )
    return router


def _build_registry(
    cfg: Config,
    renderer: RendererClient,
    weather: WeatherClient,
    transit_tools: list,
    volume_coordinator: "VolumeCoordinator",
    spotify_router: Router | None = None,
    timer_scheduler: TimerScheduler | None = None,
    google_clients: GoogleClients | None = None,
    google_routes=None,
    ha: HAClient | None = None,
    wake_event_store: "WakeEventStore | None" = None,
) -> ToolRegistry:
    registry = ToolRegistry()
    # One shared monitor: the gmail/calendar packs stamp it when they return
    # third-party text, and the home_assistant pack asks to confirm only in
    # the window after that.
    untrusted_monitor = UntrustedContentMonitor()
    deps = ToolDeps(
        volume_coordinator=volume_coordinator,
        renderer=renderer,
        router=spotify_router,
        weather=weather,
        spotify_device_name=cfg.spotify_device_name,
        spotify_setup_url=cfg.spotify_setup_url,
        google_setup_url=cfg.google_setup_url,
        transit_tools=transit_tools,
        google_routes=google_routes,
        ha=ha,
        timer_scheduler=timer_scheduler,
        google_clients=google_clients,
        wake_event_store=wake_event_store,
        untrusted_monitor=untrusted_monitor,
    )
    # For STATUS -> /state.voice.tool_packs and jasper-doctor.
    registry.pack_outcomes = register_packs(registry, deps)
    return registry


async def _serve_while_connecting(
    connect: Callable[[], Coroutine[Any, Any, None]],
    serve: Callable[[], Coroutine[Any, Any, None]],
) -> None:
    """Serve wake while the first provider connect is still dialling.

    Hearing must not wait on the WAN: a boot with the link down answers a wake
    with a cue instead of silence. A connect that raises ends the run; one that
    returns leaves the daemon serving with the supervisor retrying.
    """
    connect_task = asyncio.create_task(connect())
    serve_task = asyncio.create_task(serve())
    try:
        done, _pending = await asyncio.wait(
            (connect_task, serve_task), return_when=asyncio.FIRST_COMPLETED,
        )
        if connect_task in done:
            # Both can land in one tick; the failure must not be left for
            # the suppressed await below to eat.
            connect_task.result()
        await serve_task
    finally:
        for task in (connect_task, serve_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def _log_teardown_failed(name: str, exc: BaseException) -> None:
    log_event(
        logger,
        "voice.teardown_failed",
        resource=name,
        exc_type=type(exc).__name__,
        detail=str(exc),
        level=logging.WARNING,
    )


def _release(
    stack: contextlib.AsyncExitStack,
    name: str,
    fn: Callable[..., object],
    *args: Any,
) -> None:
    """A teardown error must not replace the typed startup error.

    CancelledError is a BaseException, so cancellation still propagates.
    """
    def _tolerant() -> None:
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001
            _log_teardown_failed(name, exc)

    stack.callback(_tolerant)


def _arelease(
    stack: contextlib.AsyncExitStack,
    name: str,
    fn: Callable[..., Awaitable[object]],
    *args: Any,
) -> None:
    """`_release` for an awaitable teardown."""
    async def _tolerant() -> None:
        try:
            await fn(*args)
        except Exception as exc:  # noqa: BLE001
            _log_teardown_failed(name, exc)

    stack.push_async_callback(_tolerant)


async def _aenter(
    stack: contextlib.AsyncExitStack,
    name: str,
    cm: contextlib.AbstractAsyncContextManager[_T],
) -> _T:
    """`stack.enter_async_context`, with `_release`'s tolerant exit."""
    entered = await cm.__aenter__()
    _arelease(stack, name, cm.__aexit__, None, None, None)
    return entered


def _log_speech_input_policy(cfg: Config) -> EffectiveSpeechInputPolicy:
    policy = build_effective_speech_input_policy(cfg)
    log_event(
        logger,
        "voice.input_policy",
        provider=cfg.voice_provider,
        profile=policy.input_contract.profile,
        source=policy.input_contract.source,
        endpointing=policy.endpointing,
        openai_noise_reduction=policy.noise_reduction_label,
        openai_noise_reduction_source=policy.noise_reduction_source,
        contract=policy.input_contract.provenance,
    )
    for warning in policy.warnings:
        log_event(
            logger,
            "voice.input_policy.warning",
            warning=warning,
            level=logging.WARNING,
        )
    return policy


def _resolve_pricing(cfg: Config) -> tuple[Pricing, dict[str, dict]]:
    """The active model's rate card, and the overrides the usage store keeps."""
    overrides = load_pricing_overrides()
    model_name = cfg.active_voice_model
    pricing = pricing_for_model(model_name, overrides=overrides)
    logger.info(
        "spend cap: provider=%s model=%s pricing=%s cap=$%.2f/day (safety x%.2f)",
        cfg.voice_provider, model_name, pricing.label,
        cfg.daily_spend_cap_usd, cfg.daily_spend_cap_safety_multiplier,
    )
    if pricing.label.startswith("unpriced:"):
        log_event(
            logger,
            "pricing.unpriced",
            model=model_name,
            surface="voice",
            note=(
                "no rate available; cost estimates will be $0 and the "
                "spend cap cannot bound this model until you set a rate "
                f"at http://{cfg.hostname}/assistant/voice/"
            ),
            level=logging.WARNING,
        )
    return pricing, overrides


async def _open_usage_store(
    stack: contextlib.AsyncExitStack,
    cfg: Config,
    pricing: Pricing,
    pricing_overrides: dict[str, dict],
) -> tuple[UsageStore, SpendCap]:
    usage_store = await VoiceUsageStore.start(
        cfg.usage_db, pricing=pricing, pricing_overrides=pricing_overrides,
    )
    _arelease(stack, "usage", usage_store.aclose)
    return usage_store, SpendCap(
        usage_store,
        cfg.daily_spend_cap_usd, cfg.daily_spend_cap_safety_multiplier,
    )


@dataclass(frozen=True, slots=True)
class _Integrations:
    """The third-party services the tool registry and system prompt see."""

    weather: WeatherClient
    transit_tools: list[Callable[..., Any]]
    # True when ANY transit tool is live: the prompt nudges toward /assistant/transit/
    # only when every option is absent, because a partial configuration still
    # answers the modes the household did set up.
    transit_configured: bool
    google_routes: GoogleRoutesClient | None
    google_clients: GoogleClients | None
    ha: HAClient | None


async def _open_integrations(
    stack: contextlib.AsyncExitStack, cfg: Config,
) -> _Integrations:
    weather = WeatherClient(
        cfg.weather_units,
        default_lat=cfg.weather_default_lat,
        default_lon=cfg.weather_default_lon,
        default_name=cfg.weather_default_display_name,
        setup_url=f"{cfg.hostname}/assistant/weather/",
    )
    _arelease(stack, "weather", weather.aclose)
    transit_active = active_transit(os.environ)
    _arelease(stack, "transit", transit_active.aclose)
    logger.info(
        "transit: providers=%s tools=%d",
        ",".join(transit_active.provider_ids) or "(none)",
        len(transit_active.tools),
    )
    google_routes = build_google_routes_client(os.environ)
    logger.info(
        "google_routes: %s",
        "enabled" if google_routes is not None else "disabled",
    )
    ha = build_ha_client(cfg)
    if ha is not None:
        _arelease(stack, "ha", ha.aclose)
        logger.info("home_assistant: enabled url=%s agent_id=%s",
                    ha.url, ha.agent_id or "(default)")
    else:
        logger.info(
            "home_assistant: disabled (set JASPER_HA_URL + JASPER_HA_TOKEN, "
            "or visit http://%s/assistant/ha/ to configure)",
            cfg.hostname,
        )
    google_clients = build_google_clients(cfg)
    if google_clients is not None:
        names = google_clients.list_account_names()
        if names:
            logger.info(
                "google: %d account(s) linked: %s (default: %s)",
                len(names), ", ".join(names),
                google_clients.default_account_name() or "(none)",
            )
        else:
            logger.info(
                "google: CLIENT_ID/SECRET configured but no accounts "
                "linked yet — visit %s to add one",
                cfg.google_setup_url,
            )
    return _Integrations(
        weather=weather,
        transit_tools=transit_active.tools,
        transit_configured=transit_active.configured,
        google_routes=google_routes,
        google_clients=google_clients,
        ha=ha,
    )


def _build_volume_coordinator(
    cfg: Config,
    *,
    camilla: CamillaController,
    renderer: RendererClient,
) -> tuple[VolumeCoordinator, Router | None]:
    """The fader coordinator, plus the Spotify router it shares with the tools:
    one router means one OAuth refresh cycle per account."""
    # No release registered: the coordinator owns no async resource. The boot
    # restore and the slider observer run in jasper-mux (ADR-0455).
    spotify_router = _build_router(cfg)
    coordinator = build_volume_coordinator(
        camilla=camilla, backend=renderer, spotify_router=spotify_router,
    )
    return coordinator, spotify_router


def _open_wake_event_store(
    stack: contextlib.AsyncExitStack, cfg: Config,
) -> WakeEventStore | None:
    """Opened synchronously so a first-ever boot cannot race `begin_event`
    against `CREATE TABLE`. A failure withholds only `flag_recent_issue` from
    the model."""
    try:
        store = WakeEventStore(
            cfg.wake_events_dir,
            max_audio_bytes=cfg.wake_events_max_audio_bytes,
        )
        store.open()
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "wake_events: failed to open store at %s: %s "
            "(continuing with telemetry disabled)",
            cfg.wake_events_dir, e,
        )
        return None
    _arelease(stack, "wake_events", store.aclose)
    return store


def _publish_tool_catalog(registry: ToolRegistry) -> None:
    """Must run before any provider serializes the registry. The catalog
    includes EVERY tool (needs_setup ones via sentinel deps), not just the live
    ones.
    """
    tool_state = read_tool_state()
    prompt_overrides = read_prompt_overrides()
    registry.apply_prompt_overrides(prompt_overrides)
    write_catalog(
        registry,
        tool_state.disabled_tools,
        disabled_packs=tool_state.disabled_packs,
        prompt_overrides=prompt_overrides,
        path=DEFAULT_CATALOG_PATH,
    )


async def _prerender_timer(cues: AudioCueManager, timer: Timer) -> None:
    """Bake a timer's fire announcement at set_timer time, so firing it costs
    no 1-8 s gap between the duck and the audio."""
    await cues.prerender_text(announcement_text(timer))


def _install_shutdown_signals(stop_event: asyncio.Event) -> None:
    """Keep handlers through teardown so a second signal cannot interrupt cleanup."""
    def _request_shutdown() -> None:
        logger.info("shutdown requested")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _request_shutdown)


def _open_live_session(
    cfg: Config,
    *,
    speech_policy: EffectiveSpeechInputPolicy,
    usage_store: UsageStore,
    pricing: Pricing,
    registry: ToolRegistry,
    integrations: _Integrations,
) -> tuple[LiveConnection, Callable[[], Coroutine[Any, Any, None]]]:
    """The connection is held for the daemon's lifetime. Its release is
    registered later (see `_wire_wake_loop`).

    The prompt is a callable, so the time in it stays accurate on every fresh
    open. The location and the linked Google accounts are snapshotted instead:
    changing either needs a jasper-voice restart, which the wizards trigger.
    """
    connection = _make_connection(cfg, speech_policy=speech_policy)
    record_backend = getattr(connection, "set_background_usage_recorder", None)
    if record_backend is not None:
        record_backend(usage_store.record_background_usage)
    # Wire the meter before start(), so the connection records every active
    # turn interval.
    _wire_billable_activity_meter(
        connection=connection,
        usage_store=usage_store,
        provider=cfg.voice_provider,
        flat_per_hour_usd=pricing.flat_per_hour_usd,
    )
    google = integrations.google_clients
    google_account_names = google.list_account_names() if google else []
    google_default_account = (
        google.default_account_name() or ""
    ) if google else ""
    connect = partial(
        connection.start,
        registry,
        lambda: build_system_instruction(
            cfg.weather_prompt_location,
            google_accounts=google_account_names,
            default_google_account=google_default_account,
            transit_configured=integrations.transit_configured,
            travel_routes_configured=integrations.google_routes is not None,
            ha_configured=integrations.ha is not None,
            hostname=cfg.hostname,
            provider=cfg.voice_provider,
        ),
    )
    return connection, connect


async def _open_wake_legs(
    stack: contextlib.AsyncExitStack,
    cfg: Config,
    planned_wake_legs: list,
) -> list[LegRuntime]:
    """Open one mic + detector per planned wake leg.

    A mic-open failure is fatal-but-CLEAN: re-raised as
    `InputDeviceUnavailable` so `main()` parks the unit rather than crash-loop
    into `failed`. It is the backstop for what the AEC reconciler's marker gate
    cannot pre-empt (custom mic, present-but-unopenable, first boot); recovery
    is udev -> jasper-aec-reconcile -> restart_voice.
    """
    legs: list[LegRuntime] = []
    for spec, device in planned_wake_legs:
        try:
            leg_mic = await _aenter(
                stack,
                f"wake_mic.{spec.token}",
                make_mic_capture(
                    device,
                    capture_rate=cfg.mic_capture_rate,
                    capture_channels=cfg.mic_capture_channels,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            raise InputDeviceUnavailable(str(device), exc) from exc
        legs.append(LegRuntime(
            spec,
            leg_mic,
            WakeWordDetector(
                cfg.wake_model, threshold=cfg.wake_threshold,
            ),
            deque(maxlen=CAPTURE_RING_FRAMES),
        ))
    return legs


async def _open_manual_mics(
    stack: contextlib.AsyncExitStack, cfg: Config,
) -> list[ManualMicRuntime]:
    """Skips a source that fails: `_require_usable_input` refuses a daemon that
    this loop has left with no input at all."""
    manual_mics: list[ManualMicRuntime] = []
    for source_id, device in cfg.manual_mic_sources.items():
        try:
            manual_mic = await _aenter(
                stack,
                f"manual_mic.{source_id}",
                make_mic_capture(
                    device,
                    capture_rate=cfg.mic_capture_rate,
                    capture_channels=cfg.mic_capture_channels,
                ),
            )
        except (
            InputDeviceUnavailable, OSError, RuntimeError,
            TimeoutError, TypeError, ValueError,
        ) as exc:
            log_event(
                logger,
                "manual_mic.source_skipped",
                source=source_id,
                device=device,
                reason="mic_open_failed",
                err=str(exc),
                level=logging.WARNING,
            )
            continue
        manual_mics.append(ManualMicRuntime(
            source_id,
            manual_mic,
        ))
    return manual_mics


async def _open_assistant_output(
    stack: contextlib.AsyncExitStack,
    cfg: Config,
    *,
    camilla: CamillaController,
    cues_manager: AudioCueManager,
    startup_tasks: set[asyncio.Task],
) -> tuple[TtsPlayout, FanInDucker, ContentActivityTracker]:
    tts = await _aenter(stack, "tts", TtsPlayout(
        socket_path=cfg.tts_outputd_socket,
        drain_tail_sec=cfg.tts_drain_tail_sec,
        provider=cfg.voice_provider,
        model=cfg.active_voice_model,
        voice=_active_voice(cfg),
        profile_path=cfg.assistant_loudness_profile_path,
    ))
    content_activity = ContentActivityTracker(camilla)
    # Registered BEFORE start(): stop() is a no-op on a tracker with no
    # task yet, so a start() that raises still gets torn down.
    _arelease(stack, "content_activity", content_activity.stop)
    await content_activity.start()

    # After the playout: the duck verb rides that connection.
    ducker = FanInDucker(tts)
    cues_manager.attach_tts(tts)
    _schedule_assistant_loudness_seed(cfg, startup_tasks)
    # Registered after the playout: the loudness seed in this set writes
    # through it, so the set must be cancelled before it closes.
    _arelease(stack, "startup_tasks", cancel_tracked_tasks, startup_tasks)
    return tts, ducker, content_activity


def _wire_wake_loop(
    stack: contextlib.AsyncExitStack,
    registry: ToolRegistry,
    connection: LiveConnection,
    wake_loop: WakeLoop,
) -> None:
    _release(stack, "wake_loop", wake_loop.close_conversation_store)
    registry.set_dispatch_observer(
        wake_loop.bind_tool_dispatch,
    )
    _release(
        stack, "dispatch_observer", registry.set_dispatch_observer, None,
    )
    connection.set_failure_escalation_cb(
        wake_loop.play_supervisor_cue,
    )
    # Registered here rather than at construction: the escalation cue
    # above speaks through the wake loop's TtsPlayout, so the connection
    # must stop before that playout and the mics unwind.
    _arelease(stack, "connection", connection.stop)


async def _serve_until_stopped(
    stack: contextlib.AsyncExitStack,
    cfg: Config,
    *,
    wake_loop: WakeLoop,
    timer_scheduler: TimerScheduler,
    connect_live_session: Callable[[], Coroutine[Any, Any, None]],
) -> None:
    # Before every source of assistant audio (restored timers, the control
    # socket's CUE_PLAY/START/MUTE) and the first mic frame: a restart inside
    # a run must not speak through the fader the run holds, nor listen until
    # the coordinator's next renewal. See ADR-0305.
    await wake_loop.measurement_hold.adopt_live_window()
    # set_on_fire BEFORE start(): start() restores persisted timers and one
    # whose fire_at is < 1 s away could fire mid-restore.
    timer_scheduler.set_on_fire(wake_loop.announce_timer)
    await timer_scheduler.start()
    # Registered after the TtsPlayout so the unwind cancels in-flight
    # announcements before the playout they speak through closes.
    _arelease(stack, "timer_scheduler", timer_scheduler.stop)
    control_socket = await control_socket_mod.serve(
        wake_loop, cfg.voice_control_socket,
    )
    # Registered last, so it unwinds first: the socket dispatches into the
    # wake loop and must not take a command after that teardown began.
    _arelease(
        stack, "control_socket", control_socket_mod.close, control_socket,
    )
    await _serve_while_connecting(
        connect_live_session, wake_loop.run,
    )


async def run() -> None:
    cfg = Config.from_env()
    configure_logging()
    # See jasper/platform/flight_recorder.py.
    flight_recorder.install("voice")
    speech_policy = _log_speech_input_policy(cfg)
    pricing, pricing_overrides = _resolve_pricing(cfg)
    conversation_settings = read_conversation_settings()
    conversation_store: ConversationStore | None = None
    if conversation_settings.capture_enabled:
        conversation_store = ConversationStore(conversation_settings.db_path)

    async with contextlib.AsyncExitStack() as stack:
        usage_store, spend_cap = await _open_usage_store(
            stack, cfg, pricing, pricing_overrides,
        )
        # No release registered: the controller caches its websocket for the
        # process lifetime by design, and close() can spend
        # CAMILLA_ATTEMPT_BUDGET_S on a wedged socket during shutdown.
        camilla = CamillaController(cfg.camilla_host, cfg.camilla_port)
        renderer = RendererClient(
            librespot_state_path=cfg.librespot_state_path,
        )
        integrations = await _open_integrations(stack, cfg)
        volume_coordinator, spotify_router = _build_volume_coordinator(
            cfg, camilla=camilla, renderer=renderer,
        )
        # A graph swap's duck releases against the coordinator's canonical
        # target, so a volume change made during the swap survives it
        # (ADR-0004).
        set_canonical_target_db_provider(
            volume_coordinator.get_camilla_target_db,
        )
        # This daemon injects its owner. It registers the SAME instance anyway,
        # so a later `volume_owner()` caller does not mint a second.
        install_volume_owner(volume_coordinator.volume_owner)

        # Started once the wake loop it announces through exists.
        timer_scheduler = TimerScheduler()
        # Before the playout, so timer tools can pre-render; `attach_tts` wires
        # playback later.
        cues_manager = _build_cues_manager(cfg, tts=None)
        # Opened BEFORE `_build_registry`: make_diagnostic_tools gates on the
        # store, and `session.update` is sent once at WS handshake — a tool
        # added later is invisible until the next reconnect.
        wake_event_store = _open_wake_event_store(stack, cfg)
        registry = _build_registry(
            cfg, renderer, integrations.weather, integrations.transit_tools,
            volume_coordinator=volume_coordinator,
            spotify_router=spotify_router,
            timer_scheduler=timer_scheduler,
            google_clients=integrations.google_clients,
            google_routes=integrations.google_routes,
            ha=integrations.ha,
            wake_event_store=wake_event_store,
        )
        _publish_tool_catalog(registry)
        timer_scheduler.set_pre_render(partial(_prerender_timer, cues_manager))

        startup_fire_and_forget: set[asyncio.Task] = set()
        # Above the mic open and the SpeechVAD construction: a configuration
        # failure there parks with a cue, and `announce_park` can only play a
        # baked WAV. `regenerate` writes each WAV atomically.
        _schedule_cue_regen(cues_manager, startup_fire_and_forget)
        stop_event = asyncio.Event()
        _install_shutdown_signals(stop_event)

        # `wake=` must report what the daemon DOES rather than what the config
        # names (see `_wake_ready_detail`). See ADR-0217.
        planned_wake_legs = configured_wake_legs(
            cfg,
            wake_detection_supported=_wake_detection_supported(),
        )
        logger.info(
            "jasper-voice ready: provider=%s model=%s wake=%s mic=%s %s",
            cfg.voice_provider, cfg.active_voice_model,
            _wake_ready_detail(cfg, planned_wake_legs),
            cfg.mic_device or "(none)", _tts_ready_detail(cfg),
        )
        connection, connect_live_session = _open_live_session(
            cfg,
            speech_policy=speech_policy,
            usage_store=usage_store,
            pricing=pricing,
            registry=registry,
            integrations=integrations,
        )

        legs = await _open_wake_legs(stack, cfg, planned_wake_legs)
        manual_mics = await _open_manual_mics(stack, cfg)
        _require_usable_input(
            legs, manual_mics, cfg.manual_mic_sources.values(),
        )
        tts, ducker, content_activity = await _open_assistant_output(
            stack, cfg,
            camilla=camilla,
            cues_manager=cues_manager,
            startup_tasks=startup_fire_and_forget,
        )

        # Paired with `WatchdogSec=30s` in jasper-voice.service (ADR-0487). See
        # jasper/platform/watchdog.py.
        heartbeat = Heartbeat(stale_threshold_sec=HEARTBEAT_STALE_THRESHOLD_SEC, interval_sec=10.0)
        heartbeat.start()
        _release(stack, "heartbeat", heartbeat.stop)
        wake_loop = WakeLoop(
            cfg, tts, connection, ducker,
            content_activity, usage_store, spend_cap, stop_event,
            volume_coordinator=volume_coordinator,
            legs=legs,
            cues=cues_manager,
            heartbeat=heartbeat,
            wake_event_store=wake_event_store,
            tool_packs=outcomes_to_state(registry.pack_outcomes),
            conversation_store=conversation_store,
            manual_mics=manual_mics,
        )
        _wire_wake_loop(stack, registry, connection, wake_loop)
        await _serve_until_stopped(
            stack, cfg,
            wake_loop=wake_loop,
            timer_scheduler=timer_scheduler,
            connect_live_session=connect_live_session,
        )


@dataclass(frozen=True, slots=True)
class _BootParkArm:
    """Matched by isinstance, first entry wins; see ADR-0340 for silent input loss."""

    exc_type: type[Exception]
    event: str
    exit_code: int
    cue_slug: str | None
    level: int
    # Structured, so a log-shipper can act on it without parsing English.
    # Nothing restarts a parked unit on its own.
    remedy: str | None = None


_BOOT_PARK_ARMS: tuple[_BootParkArm, ...] = (
    _BootParkArm(
        InputDeviceUnavailable, "voice.mic_unavailable",
        VOICE_MIC_UNAVAILABLE_EXIT, None, logging.WARNING,
    ),
    _BootParkArm(
        VoiceProviderNotConfigured, "voice.unconfigured",
        VOICE_PROVIDER_NOT_CONFIGURED_EXIT, VOICE_NOT_SET_UP_CUE_SLUG,
        logging.WARNING,
    ),
    _BootParkArm(
        VoiceConfigError, "voice.config_invalid",
        VOICE_STARTUP_CONFIG_ERROR_EXIT, VOICE_ASSETS_MISSING_CUE_SLUG,
        logging.ERROR, remedy="restart_unit",
    ),
    _BootParkArm(
        SpeechVADSetupError, "voice.vad_setup_failed",
        VOICE_STARTUP_CONFIG_ERROR_EXIT, VOICE_ASSETS_MISSING_CUE_SLUG,
        logging.ERROR,
    ),
)

_BOOT_PARK_EXCEPTIONS: tuple[type[Exception], ...] = tuple(
    arm.exc_type for arm in _BOOT_PARK_ARMS
)


def main() -> None:
    try:
        asyncio.run(run())
    except _BOOT_PARK_EXCEPTIONS as exc:
        configure_logging()
        arm = next(a for a in _BOOT_PARK_ARMS if isinstance(exc, a.exc_type))
        fields: dict[str, object] = (
            {"device": exc.device, "detail": str(exc)}
            if isinstance(exc, InputDeviceUnavailable)
            else {"reason": str(exc)}
        )
        if arm.remedy is not None:
            fields["remedy"] = arm.remedy
        log_event(logger, arm.event, level=arm.level, fields=fields)
        print(str(exc), file=sys.stderr)
        if arm.cue_slug is not None:
            announce_park(arm.cue_slug, event="voice.park_cue", logger=logger)
        sys.exit(arm.exit_code)
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
