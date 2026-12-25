# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import math
from dataclasses import dataclass, field
from types import MappingProxyType, ModuleType
from typing import Any, Literal

from jasper.tools import home_assistant_client as _ha_env
from jasper.volume import volume_persistence as _volume_persistence
from jasper.local_sources.spotify_accounts import registry_path
from jasper.camilla.config_contract import DEFAULT_CAMILLA_PORT
from jasper.platform.env_load import VOICE_PROVIDER_ENV_PATH, parse_bool_value
from jasper.voice import wake_models
from jasper.local_sources.librespot_state import DEFAULT_PATH as DEFAULT_LIBRESPOT_STATE
from jasper.tools.location_state import (
    WEATHER_DISPLAY_NAME_ENV,
    WEATHER_LAT_ENV,
    WEATHER_LON_ENV,
    WEATHER_UNITS_ENV,
)
from ..mics.xvf3800 import CHIP_AEC_ENABLED_ENV
from ..chip_aec.health import AlignmentHealth
from ..platform.status_socket import VOICE_CONTROL_SOCKET_PATH
from jasper.voice.assistant_loudness import (
    DEFAULT_PROFILE_PATH as DEFAULT_ASSISTANT_LOUDNESS_PROFILE_PATH,
)
from ..identity.speaker_name import runtime_name as _speaker_runtime_name
from jasper.tools.google_creds import registry_path as google_registry_path
from jasper.tools.google_oauth import resolved_google_redirect_uri
from ..identity.reader import resolve_hostname
from jasper.local_sources.spotify_oauth import resolved_spotify_redirect_uri
from jasper.fanin.tts_routing import FANIN_TTS_SOCKET, VOICE_TTS_SOCKET_ENV
from jasper.voice.usage import (
    DEFAULT_DAILY_SPEND_CAP_SAFETY_MULTIPLIER,
    DEFAULT_DAILY_SPEND_CAP_USD,
    DEFAULT_USAGE_DB,
)
from .catalog import (
    VALID_PROVIDER_IDS,
    default_extra_value,
    default_model_id,
    default_voice_id,
    provider_by_id,
)
from .input_policy import (
    normalize_openai_noise_reduction,
    validate_openai_noise_reduction,
)
from jasper.aec.wake_ports import DEFAULT_AEC_ON_PORT, DEFAULT_AEC_UDP_HOST
from jasper.voice.wake_events import (
    DEFAULT_MAX_AUDIO_BYTES as DEFAULT_WAKE_EVENTS_MAX_AUDIO_BYTES,
)
from jasper.platform.paths import SOUNDS_DIR, WAKE_EVENTS_DIR


class VoiceConfigError(RuntimeError):
    """A config value the daemon cannot start on.

    The type is the routing: `daemon_main.main()` speaks the park cue and exits
    78, which jasper-voice.service holds the unit down on. A bare RuntimeError
    exits 1 instead and climbs Restart=on-failure until the burst is spent
    (AGENTS.md non-negotiable 6). str(exc) stays the bare message, because the
    accessory-mic parser mirrors it verbatim.
    """


class VoiceProviderNotConfigured(VoiceConfigError):
    """First-time setup has not selected a voice provider."""


def _env(name: str, default: str | None = None, *, required: bool = False) -> str:
    val = os.environ.get(name, default)
    if required and not val:
        raise VoiceProviderNotConfigured(f"missing required env var: {name}")
    return val or ""


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as e:
        raise VoiceConfigError(f"{name} must be a number") from e


def _env_optional_float(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError as e:
        raise VoiceConfigError(f"{name} must be a number") from e


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise VoiceConfigError(f"{name} must be a number") from e


def env_bool(name: str, default: bool = False) -> bool:
    """``default`` when the variable gives no answer."""
    value = parse_bool_value(os.environ.get(name))
    return default if value is None else value


def local_mic_present_from_env() -> bool | None:
    """``jasper-aec-reconcile``'s published local-microphone verdict, shared
    with ``jasper-doctor``'s wake-leg check.

    ``None`` means the writer published no answer (unset, or the literal
    ``unknown`` it writes for a custom ``JASPER_MIC_DEVICE``), never "absent".
    Only an explicit ``False`` may change behaviour anywhere.
    """
    return parse_bool_value(os.environ.get("JASPER_LOCAL_MIC_PRESENT"))


def _env_mapping(name: str, default: str) -> MappingProxyType[str, str]:
    raw = os.environ.get(name, default)
    result: dict[str, str] = {}
    if not raw or not raw.strip():
        return MappingProxyType(result)
    for part in raw.replace("\n", ",").split(","):
        item = part.strip()
        if not item:
            continue
        key, sep, value = item.partition("=")
        key = key.strip()
        value = value.strip()
        if not sep or not key or not value:
            raise VoiceConfigError(
                f"{name} entries must be source_id=device, separated by commas"
            )
        if any(ch.isspace() for ch in key):
            raise VoiceConfigError(f"{name} source ids must not contain whitespace")
        if key in result:
            raise VoiceConfigError(f"{name} contains duplicate source id {key!r}")
        result[key] = value
    return MappingProxyType(result)


def _weather_defaults() -> tuple[float | None, float | None, str]:
    """``(lat, lon, display_name)`` for a weather question that names no place."""
    lat = _env_optional_float(WEATHER_LAT_ENV)
    lon = _env_optional_float(WEATHER_LON_ENV)
    return lat, lon, _env(WEATHER_DISPLAY_NAME_ENV, "").strip()


def _parse_provider_env(
    gemini_key: str, openai_key: str, grok_key: str,
) -> dict[str, Any]:
    return dict(
        gemini_api_key=gemini_key,
        gemini_model=_env("JASPER_GEMINI_MODEL", default_model_id("gemini")),
        # Without a pinned voice, Gemini picks one per session.
        gemini_voice=_env("JASPER_GEMINI_VOICE", default_voice_id("gemini")),
        openai_api_key=openai_key,
        openai_live_model=_env("JASPER_OPENAI_LIVE_MODEL", default_model_id("openai_live")),
        openai_live_voice=_env("JASPER_OPENAI_LIVE_VOICE", default_voice_id("openai_live")),
        openai_live_backend_model=_env("JASPER_OPENAI_LIVE_BACKEND_MODEL", default_extra_value("openai_live", "backend_model")),
        openai_model=_env("JASPER_OPENAI_MODEL", default_model_id("openai")),
        openai_voice=_env("JASPER_OPENAI_VOICE", default_voice_id("openai")),
        # The adapter sends this only for `-2` models. `minimal` reduces
        # first-audio latency at the cost of multi-step answer coherence.
        openai_reasoning_effort=_env(
            "JASPER_OPENAI_REASONING_EFFORT",
            default_extra_value("openai", "reasoning_effort"),
        ),
        # Resolve "auto" from the active mic/AEC profile later to avoid
        # double-denoising streams already processed upstream.
        openai_noise_reduction=normalize_openai_noise_reduction(
            _env("JASPER_OPENAI_NOISE_REDUCTION", "auto"),
        ),
        grok_api_key=grok_key,
        grok_model=_env("JASPER_GROK_MODEL", default_model_id("grok")),
        grok_voice=_env("JASPER_GROK_VOICE", default_voice_id("grok")),
    )


def _parse_wake_input_env() -> dict[str, Any]:
    return dict(
        wake_model=_env("JASPER_WAKE_MODEL", wake_models.default().model),
        wake_threshold=_env_float("JASPER_WAKE_THRESHOLD", 0.3),
        # PortAudio accepts an index or device-name substring; it rejects
        # ALSA "plughw:" syntax. Empty selects its default device.
        mic_device=_env("JASPER_MIC_DEVICE", "Array"),
        # Trust the reconciler verdict, not mic_device: a guessed False
        # could hide a broken room mic and silently disable wake response.
        local_mic_present=local_mic_present_from_env(),
        # Accessory reconcilers publish paired push-to-talk sources here.
        # Keys are /session/start source ids; values are make_mic_capture devices.
        manual_mic_sources=_env_mapping(
            "JASPER_MANUAL_MIC_SOURCES",
            "",
        ),
        aec_udp_port=_env_int("JASPER_AEC_UDP_PORT", DEFAULT_AEC_ON_PORT),
        aec_udp_host=_env("JASPER_AEC_UDP_HOST", DEFAULT_AEC_UDP_HOST),
        aec_chip_aec_enabled=env_bool(
            CHIP_AEC_ENABLED_ENV, False,
        ),
        aec_echo_cancelling=AlignmentHealth.from_env(os.environ).echo_cancelling,
        # XVF3800 supports 16 kHz mono. UMIK-2 and other 44.1/48 kHz
        # devices need 48000/2; MicCapture downsamples to 16 kHz mono.
        mic_capture_rate=_env_int("JASPER_MIC_CAPTURE_RATE", 16000),
        mic_capture_channels=_env_int("JASPER_MIC_CAPTURE_CHANNELS", 1),
        # Per-leg WAVs cover 6 s; the audio ring evicts oldest first.
        wake_events_dir=_env(
            "JASPER_WAKE_EVENTS_DIR",
            WAKE_EVENTS_DIR,
        ),
        # See jasper/voice/wake_events.py for retention-cap sizing.
        wake_events_max_audio_bytes=_env_int(
            "JASPER_WAKE_EVENTS_MAX_AUDIO_BYTES",
            DEFAULT_WAKE_EVENTS_MAX_AUDIO_BYTES,
        ),
    )


def _parse_tts_env() -> dict[str, Any]:
    return dict(
        # Fan-in inserts TTS before Camilla crossover/protection; the
        # grouping reconciler routes bonded members to outputd instead.
        tts_outputd_socket=_env(
            VOICE_TTS_SOCKET_ENV, FANIN_TTS_SOCKET,
        ),
        # Python learns these profiles; the TTS IPC owner uses them for gain.
        assistant_loudness_profile_path=_env(
            "JASPER_ASSISTANT_LOUDNESS_PROFILE_PATH",
            DEFAULT_ASSISTANT_LOUDNESS_PROFILE_PATH,
        ),
        # Paid calibration requires explicit operator opt-in. Passive
        # measurement still learns from replies without making paid seed calls.
        assistant_loudness_auto_seed=env_bool(
            "JASPER_ASSISTANT_LOUDNESS_AUTO_SEED",
            False,
        ),
        # Apple dongle drain measured ~60–85 ms; leave a small margin.
        tts_drain_tail_sec=_env_float(
            "JASPER_TTS_DRAIN_TAIL_SEC", 0.085,
        ),
        # Silero default is 0.5; raise toward 0.7 for bleed false-triggers,
        # lower for missed interrupts. Used only when provider barge-in is
        # enabled; see jasper.voice.provider_state.read_barge_in_enabled.
        vad_barge_in_threshold=_env_float(
            "JASPER_VAD_BARGE_IN_THRESHOLD", 0.5,
        ),
    )


def _parse_camilla_env() -> dict[str, Any]:
    return dict(
        camilla_host=_env("JASPER_CAMILLA_HOST", "127.0.0.1"),
        camilla_port=_env_int("JASPER_CAMILLA_PORT", DEFAULT_CAMILLA_PORT),
    )


def _parse_session_env() -> dict[str, Any]:
    return dict(
        # Pre-response timeout measures progress, not socket activity:
        # audio, transcript deltas, tool calls, or turn_complete reset it.
        # Session bookkeeping/errors do not. Observed first audio took ~7.7 s.
        idle_timeout_sec=_env_int("JASPER_IDLE_TIMEOUT_SEC", 20),
        followup_timeout_sec=_env_float("JASPER_FOLLOWUP_TIMEOUT_SEC", 2.0),
        # Bounds stalled speech and turns that keep progressing without audio
        # (measured from end-of-input), so a wedged turn cannot keep music ducked.
        response_stall_timeout_sec=_env_int(
            "JASPER_RESPONSE_STALL_TIMEOUT_SEC",
            120,
        ),
        # Idle reset reopens the session, blocking wake for 1–6 s and losing
        # prompt-cache savings. OpenAI/Grok fully reconnect; Gemini drops its
        # resumption handle. Enable only for observed stale-context glitches.
        openai_context_reset_sec=_env_int(
            "JASPER_OPENAI_CONTEXT_RESET_SEC", 0,
        ),
        gemini_context_reset_sec=_env_int(
            "JASPER_GEMINI_CONTEXT_RESET_SEC", 0,
        ),
        grok_context_reset_sec=_env_int(
            "JASPER_GROK_CONTEXT_RESET_SEC", 0,
        ),
    )


def _parse_usage_env() -> dict[str, Any]:
    return dict(
        daily_spend_cap_usd=_env_float(
            "JASPER_DAILY_SPEND_CAP_USD",
            DEFAULT_DAILY_SPEND_CAP_USD,
        ),
        daily_spend_cap_safety_multiplier=_env_float(
            "JASPER_DAILY_SPEND_CAP_SAFETY_MULTIPLIER",
            DEFAULT_DAILY_SPEND_CAP_SAFETY_MULTIPLIER,
        ),
        usage_db=_env("JASPER_USAGE_DB", DEFAULT_USAGE_DB),
    )


def _parse_spotify_env(hostname: str) -> dict[str, Any]:
    return dict(
        spotify_client_id=_env("SPOTIFY_CLIENT_ID"),
        # Manual mode uses http://127.0.0.1:8888/callback, Spotify's loopback exception.
        spotify_redirect_uri=resolved_spotify_redirect_uri(),
        # The speaker wizard name also sets librespot's name; device matching
        # uses a case-insensitive substring of sp.devices()[].name.
        spotify_device_name=_speaker_runtime_name(),
        # See jasper.local_sources.spotify_accounts for the household-account registry shape.
        spotify_accounts_path=registry_path(),
        # Override for a reverse proxy with a different hostname or path.
        spotify_setup_url=_env(
            "JASPER_SPOTIFY_SETUP_URL", f"http://{hostname}/spotify"
        ),
    )


def _parse_google_env(hostname: str) -> dict[str, Any]:
    return dict(
        # One OAuth client serves all household members; tokens stay per account.
        google_client_id=_env("GOOGLE_CLIENT_ID"),
        google_client_secret=_env("GOOGLE_CLIENT_SECRET"),
        google_redirect_uri=resolved_google_redirect_uri(),
        google_accounts_path=google_registry_path(),
        google_setup_url=_env(
            "JASPER_GOOGLE_SETUP_URL", f"http://{hostname}/assistant/google/",
        ),
    )


def _parse_local_services_env(hostname: str) -> dict[str, Any]:
    return dict(
        # Cues use this hostname when directing users to a wake-blocking failure.
        management_url=_env(
            "JASPER_MANAGEMENT_URL", f"http://{hostname}",
        ),
        sounds_dir=_env(
            "JASPER_SOUNDS_DIR", SOUNDS_DIR,
        ),
    )


def _parse_home_assistant_env() -> dict[str, Any]:
    return dict(
        # The HA wizard owns home_assistant.env; an empty URL or token disables
        # the tool. An empty agent id selects HA's configured default.
        ha_url=_env(_ha_env.ENV_URL, "").strip().rstrip("/"),
        ha_token=_env(_ha_env.ENV_TOKEN, "").strip(),
        ha_agent_id=_env(_ha_env.ENV_AGENT_ID, "").strip(),
        ha_verify_ssl=_ha_env.verify_ssl_from_state(os.environ),
    )


def _parse_volume_env() -> dict[str, Any]:
    return dict(
        volume_state_path=_volume_persistence.configured_path(),
    )


def _parse_control_env(
    mic_mute_persistence: ModuleType, peering_config: ModuleType,
) -> dict[str, Any]:
    return dict(
        # Restore at WakeLoop init so a restart cannot silently unmute.
        mic_mute_state_path=mic_mute_persistence.DEFAULT_PATH,
        # Systemd creates /run/jasper as RuntimeDirectory with mode 0750.
        voice_control_socket=_env(
            "JASPER_VOICE_CONTROL_SOCKET", VOICE_CONTROL_SOCKET_PATH,
        ),
        peering_enabled=env_bool("JASPER_PEERING", False),
        # jasper-control owns the server and its RuntimeDirectory.
        peering_uds_socket=_env(
            "JASPER_PEERING_UDS", peering_config.PEERING_UDS_PATH,
        ),
    )


def _validate(cfg: "Config") -> "Config":
    if not 0.0 <= cfg.wake_threshold <= 1.0:
        raise VoiceConfigError("JASPER_WAKE_THRESHOLD must be between 0.0 and 1.0")
    if not math.isfinite(cfg.followup_timeout_sec) or cfg.followup_timeout_sec < 0:
        raise VoiceConfigError("JASPER_FOLLOWUP_TIMEOUT_SEC must be finite and >= 0")
    if cfg.idle_timeout_sec <= 0:
        raise VoiceConfigError("JASPER_IDLE_TIMEOUT_SEC must be > 0")
    if cfg.response_stall_timeout_sec <= 0:
        raise VoiceConfigError("JASPER_RESPONSE_STALL_TIMEOUT_SEC must be > 0")
    try:
        validate_openai_noise_reduction(cfg.openai_noise_reduction)
    except RuntimeError as e:
        # jasper.voice.input_policy is imported by this module, so it cannot
        # name VoiceConfigError without a cycle; retyped so the park is cued.
        raise VoiceConfigError(str(e)) from e
    for name, value in [
        ("JASPER_OPENAI_CONTEXT_RESET_SEC", cfg.openai_context_reset_sec),
        ("JASPER_GEMINI_CONTEXT_RESET_SEC", cfg.gemini_context_reset_sec),
        ("JASPER_GROK_CONTEXT_RESET_SEC", cfg.grok_context_reset_sec),
    ]:
        if value < 0:
            raise VoiceConfigError(f"{name} must be >= 0 (0 = disabled)")
    if cfg.daily_spend_cap_usd < 0:
        raise VoiceConfigError("JASPER_DAILY_SPEND_CAP_USD must be >= 0")
    if cfg.daily_spend_cap_safety_multiplier < 1.0:
        raise VoiceConfigError(
            "JASPER_DAILY_SPEND_CAP_SAFETY_MULTIPLIER must be >= 1.0 "
            "(1.0 = no padding; >1.0 = more conservative). A value below "
            "1.0 would weaken the cap; disable the cap with "
            "JASPER_DAILY_SPEND_CAP_USD=0 instead."
        )
    if (cfg.weather_default_lat is None) != (cfg.weather_default_lon is None):
        raise VoiceConfigError(
            "JASPER_WEATHER_LAT and JASPER_WEATHER_LON must be set together"
        )
    if cfg.weather_default_lat is not None and not -90 <= cfg.weather_default_lat <= 90:
        raise VoiceConfigError("JASPER_WEATHER_LAT must be between -90 and 90")
    if cfg.weather_default_lon is not None and not -180 <= cfg.weather_default_lon <= 180:
        raise VoiceConfigError("JASPER_WEATHER_LON must be between -180 and 180")
    return cfg


@dataclass(frozen=True)
class Config:
    # Only the active provider's API key is required.
    voice_provider: str

    gemini_api_key: str = field(repr=False)
    gemini_model: str
    gemini_voice: str

    openai_api_key: str = field(repr=False)
    openai_model: str
    openai_live_model: str
    openai_live_voice: str
    openai_live_backend_model: str
    openai_voice: str
    openai_reasoning_effort: str
    openai_noise_reduction: str

    grok_api_key: str = field(repr=False)
    grok_model: str
    grok_voice: str

    wake_model: str
    wake_threshold: float
    mic_device: str
    # None means "no answer", never "absent": see `local_mic_present_from_env`.
    local_mic_present: bool | None
    manual_mic_sources: MappingProxyType[str, str]
    aec_chip_aec_enabled: bool
    aec_echo_cancelling: bool
    aec_udp_port: int
    aec_udp_host: str
    mic_capture_rate: int
    mic_capture_channels: int
    wake_events_dir: str
    wake_events_max_audio_bytes: int
    tts_outputd_socket: str
    assistant_loudness_profile_path: str
    assistant_loudness_auto_seed: bool
    tts_drain_tail_sec: float
    vad_barge_in_threshold: float

    camilla_host: str
    camilla_port: int
    idle_timeout_sec: int
    followup_timeout_sec: float
    response_stall_timeout_sec: int
    # 0 = disabled (default). OpenAI Realtime auto-truncates past 128K tokens
    # and caps sessions at 60 min, so unbounded growth is impossible anyway.
    openai_context_reset_sec: int
    gemini_context_reset_sec: int
    grok_context_reset_sec: int

    daily_spend_cap_usd: float
    # See usage.SpendCap.
    daily_spend_cap_safety_multiplier: float
    usage_db: str

    librespot_state_path: str

    hostname: str

    spotify_client_id: str
    spotify_redirect_uri: str
    spotify_device_name: str
    spotify_accounts_path: str
    spotify_setup_url: str

    google_client_id: str
    google_client_secret: str = field(repr=False)
    google_redirect_uri: str
    google_accounts_path: str
    google_setup_url: str

    # Cue templates take the hostname from this URL.
    management_url: str

    sounds_dir: str

    weather_default_lat: float | None
    weather_default_lon: float | None
    weather_default_display_name: str
    weather_units: str

    # Transit is NOT a Config field: each provider under
    # jasper.transit.providers parses its OWN env keys in build_client(env).

    ha_url: str
    ha_token: str = field(repr=False)
    ha_agent_id: str
    # False for an HA install that runs HTTPS with a self-signed cert.
    ha_verify_ssl: bool

    volume_state_path: str

    mic_mute_state_path: str

    voice_control_socket: str

    # See jasper.peering. A change needs a jasper-voice restart, which the
    # wizard performs.
    peering_enabled: bool
    peering_uds_socket: str

    # `gemini-2.5-flash-preview-tts` returned `FinishReason.OTHER` with empty
    # content for ~60 % of calls in production, so it must not be the default.
    gemini_tts_model: str

    @classmethod
    def from_env(cls) -> "Config":
        from jasper.mics import mute_persistence  # lazy: keep config imports light
        from ..peering import config as peering_config  # lazy: keep config imports light

        # No default: an empty value means first-time setup hasn't happened
        # yet, not a silent "use gemini" fallback.
        provider = _env("JASPER_VOICE_PROVIDER", "")
        if not provider:
            raise VoiceProviderNotConfigured(
                "JASPER_VOICE_PROVIDER is not set — visit "
                "http://jts.local/assistant/voice/ (or your speaker's "
                "hostname) and pick a provider. The wizard writes "
                f"{VOICE_PROVIDER_ENV_PATH} for you.",
            )
        entry = provider_by_id(provider)
        if entry is None:
            raise VoiceProviderNotConfigured(
                f"unsupported JASPER_VOICE_PROVIDER={provider!r}; expected "
                f"one of: {', '.join(sorted(VALID_PROVIDER_IDS))}"
            )
        _env(entry.key_env, required=True)
        gemini_key = _env("GEMINI_API_KEY")
        openai_key = _env("OPENAI_API_KEY")
        grok_key = _env("XAI_API_KEY")
        hostname = resolve_hostname()
        weather_lat, weather_lon, weather_name = _weather_defaults()
        return _validate(cls(
            voice_provider=provider,
            hostname=hostname,
            **_parse_provider_env(gemini_key, openai_key, grok_key),
            **_parse_wake_input_env(),
            **_parse_tts_env(),
            **_parse_camilla_env(),
            **_parse_session_env(),
            **_parse_usage_env(),
            librespot_state_path=_env(
                "JASPER_LIBRESPOT_STATE", DEFAULT_LIBRESPOT_STATE,
            ),
            **_parse_spotify_env(hostname),
            **_parse_google_env(hostname),
            **_parse_local_services_env(hostname),
            gemini_tts_model=_env(
                "JASPER_GEMINI_TTS_MODEL", "gemini-3.1-flash-tts-preview",
            ),
            weather_default_lat=weather_lat,
            weather_default_lon=weather_lon,
            weather_default_display_name=weather_name,
            weather_units=_env(WEATHER_UNITS_ENV, "celsius"),
            **_parse_home_assistant_env(),
            **_parse_volume_env(),
            **_parse_control_env(mute_persistence, peering_config),
        ))

    @property
    def openai_live_api_key(self) -> str:
        return self.openai_api_key

    def provider_setting(
        self, provider: str, field: Literal["api_key", "model", "voice"],
    ) -> str:
        """Empty for an unknown id.

        Reads THIS process's own environment, where a calling-shell export
        outranks the env files. A reader that describes another process
        (jasper-doctor's pricing check) must call
        ``jasper.voice.provider_state.read_active_model_from_env_files``
        instead (issue #3133)."""
        if provider not in VALID_PROVIDER_IDS:
            return ""
        return str(getattr(self, f"{provider}_{field}"))

    @property
    def active_voice_model(self) -> str:
        """Empty for an unset/unknown provider."""
        return self.provider_setting(self.voice_provider, "model")

    @property
    def weather_prompt_location(self) -> str:
        if self.weather_default_display_name:
            return self.weather_default_display_name
        if self.weather_default_lat is not None and self.weather_default_lon is not None:
            return f"{self.weather_default_lat:.3f}, {self.weather_default_lon:.3f}"
        return ""

    @property
    def spotify_enabled(self) -> bool:
        # PKCE: only the client_id is needed; no secret.
        return bool(self.spotify_client_id)

    @property
    def google_enabled(self) -> bool:
        """The voice tools also require at least one OAuthed account."""
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def ha_enabled(self) -> bool:
        """When false, the model never sees the home_assistant tool."""
        return bool(self.ha_url and self.ha_token)
