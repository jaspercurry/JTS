# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Home Assistant conversation-API client.

Thin async wrapper around HA's `POST /api/conversation/process` endpoint.
HA owns NLU + entity resolution + automation dispatch; this module is a
relay that hands the user's utterance over and speaks whatever text HA
returns.

Endpoint reference:
  POST {url}/api/conversation/process
  Authorization: Bearer <long-lived-access-token>
  Content-Type: application/json
  Body: {"text": "...", "language": "en", "agent_id"?: "...",
         "conversation_id"?: "..."}

Response shape (exhaustive enums, confirmed against
homeassistant/helpers/intent.py on the dev branch):

  {
    "response": {
      "response_type": "action_done" | "query_answer" | "error",
      "speech": {"plain": {"speech": "<text>"}}  # or "ssml"
      "data": {
        "code"?: "no_intent_match" | "no_valid_targets" |
                 "failed_to_handle" | "unknown",
        "success"?: [{...}],
        "failed"?: [{...}],
      },
      "language": "en",
    },
    "conversation_id": "01JR1HZQS3JVV5CSDMDT7CTX7D",
    "continue_conversation": false,
  }

Footgun: do NOT POST to `/api/services/conversation/process`. That
endpoint returns no response body (HA core issues #93754, #104122 —
still live in 2026). The purpose-built REST endpoint is the one used
here.

`no_valid_targets` is NOT a hard error. In multi-speaker homes,
another device may have answered; speak the returned text regardless
as long as it's non-empty.

Bug-of-the-future: `agent_id` is functional but undocumented in HA's
REST API surface. A future schema-tightening could break us. The
regression test asserts the field is accepted; if HA ever 4xxs on it,
we'll know.
"""
from __future__ import annotations

import io
import json
import logging
import time
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jasper.platform.env_load import parse_bool_value, read_env_file_state, HOME_ASSISTANT_ENV_PATH
from jasper.platform.log_event import log_event

if TYPE_CHECKING:
    import socket

    import httpx

logger = logging.getLogger("jasper.home_assistant")


# Env var names — single source of truth for the JASPER_HA_* keys.
# Imported by jasper.voice.config, jasper.web.home_assistant_setup, and
# jasper.control.server. Anywhere else hardcoding these strings is a
# refactoring footgun.
ENV_URL = "JASPER_HA_URL"
ENV_TOKEN = "JASPER_HA_TOKEN"
ENV_AGENT_ID = "JASPER_HA_AGENT_ID"
ENV_VERIFY_SSL = "JASPER_HA_VERIFY_SSL"
ENV_RECENT_URLS = "JASPER_HA_RECENT_URLS"

# State-file path the wizard writes and the daemons source via systemd
# EnvironmentFile=. Used directly by read_ha_env_file() + the wizard.
HA_ENV_FILE = HOME_ASSISTANT_ENV_PATH

# Endpoint paths. Joined with the configured base URL.
CONVERSATION_PATH = "/api/conversation/process"
HEALTH_PATH = "/api/"
CONFIG_PATH = "/api/config"
STATES_PATH = "/api/states"

# What `GET /api/` answers on Home Assistant and on nothing else.
_API_SIGIL = "API running."

# httpx is imported lazily (inside the timeout helpers below and the
# methods that actually perform I/O), never at module level: this module
# is on `jasper.voice.config`'s import chain for the JASPER_HA_* env-var names
# alone, so a top-level `import httpx` made every process that loads
# config — socket-activated wizards, jasper-doctor, tests in minimal
# envs — pay httpx's import cost (and hard-require it) without ever
# talking to HA. Mirrors the lazy-import pattern in
# jasper/transit/providers/.

# Split timeouts. Connect failures should fail FAST (HA down → model
# speaks "I can't reach Home Assistant"); read failures should be
# patient because LLM-backed HA agents (OpenAI Conversation, Anthropic,
# Google Generative AI inside HA) legitimately take 30-60s for a
# tool-using turn. 90s total is generous but not unbounded. The raw
# seconds are plain floats (not httpx.Timeout objects) so consumers
# like jasper.tools.home_assistant can derive their own budgets from
# the same numbers without importing httpx.
DEFAULT_READ_TIMEOUT_SEC = 90.0
DEFAULT_CONNECT_TIMEOUT_SEC = 3.0

# Cheap health-check timeout — used by the wizard validation cascade.
# Short because GET /api/ should return in <100ms on a healthy HA.
HEALTH_READ_TIMEOUT_SEC = 5.0

# One budget for all of `probe_status`, both requests together.
STATUS_PROBE_TIMEOUT_SEC = 9.0
_STATUS_PROBE_MAX_BYTES = 1024 * 1024


def _default_timeout() -> "httpx.Timeout":
    import httpx
    return httpx.Timeout(
        timeout=DEFAULT_READ_TIMEOUT_SEC, connect=DEFAULT_CONNECT_TIMEOUT_SEC,
    )


def _health_timeout() -> "httpx.Timeout":
    import httpx
    return httpx.Timeout(
        timeout=HEALTH_READ_TIMEOUT_SEC, connect=DEFAULT_CONNECT_TIMEOUT_SEC,
    )

# Conversation-ID idle reuse window. HA's empirical TTL is ~5 minutes;
# we use 4 minutes with a safety margin. After this window, drop the
# cached ID and let HA mint a fresh one on the next call.
CONVERSATION_ID_TTL_SEC = 240.0

# Outcome buckets — used in structured log lines so dashboards can
# slice ha.call by category. Eight in total, mirroring dubot's split:
#   network       — connection refused, DNS failure, connector error
#   timeout       — explicit asyncio/httpx timeout
#   auth          — 401/403 from HA (token revoked / invalid)
#   agent_error   — 5xx from HA (broken conversation entity, etc.)
#   intent_miss   — 200 with response_type=error
#   parse_error   — 200 but unexpected body shape
#   not_ha        — health probe only: the URL is not Home Assistant
#   ok            — everything else
OUTCOME_OK = "ok"
OUTCOME_NETWORK = "network"
OUTCOME_TIMEOUT = "timeout"
OUTCOME_AUTH = "auth"
OUTCOME_AGENT_ERROR = "agent_error"
OUTCOME_INTENT_MISS = "intent_miss"
OUTCOME_PARSE_ERROR = "parse_error"
OUTCOME_NOT_HA = "not_ha"


@dataclass(frozen=True)
class HealthProbe:
    """Result of `HAClient.probe_health()`. `outcome` is an OUTCOME_*
    constant; `status` is the HTTP status when HA answered, else None."""
    outcome: str
    status: int | None = None

    @property
    def ok(self) -> bool:
        return self.outcome == OUTCOME_OK


@dataclass(frozen=True)
class HAResponse:
    """The parsed result of one `process()` call.

    `success` is true when HA gave us non-empty text to speak, regardless
    of `response_type`. An `action_done` with no speech is still a
    semantic failure; an `error/no_valid_targets` with text ("Sorry, I
    couldn't find that") is still speakable. The voice model speaks
    `speech` verbatim either way.
    """
    speech: str
    success: bool
    response_type: str                  # "action_done" | "query_answer" | "error" | ""
    error_code: str | None              # "no_intent_match" etc., None when not an error
    outcome: str                        # one of OUTCOME_* above
    conversation_id: str | None         # what HA returned (may differ from what we sent)
    continue_conversation: bool         # hint only; HA's heuristic is known-flaky
    targets_success: list[dict[str, Any]] = field(default_factory=list)
    targets_failed: list[dict[str, Any]] = field(default_factory=list)
    latency_ms: int = 0
    error_detail: str = ""              # short human-readable detail for logging

    def as_tool_result(self) -> dict[str, Any]:
        """Shape returned to the voice model. Keep keys minimal — the
        model speaks `spoken_response` or `error_detail` and uses
        `success` to decide tone."""
        return {
            "spoken_response": self.speech,
            "success": self.success,
            "response_type": self.response_type,
            "error_code": self.error_code,
            "error_detail": self.error_detail if not self.success else "",
        }


def _base_url(url: str) -> str:
    """The bare base URL every endpoint path is joined to: a pasted URL may
    end in ``/``, ``/api`` or ``/api/``."""
    return url.rstrip("/").removesuffix("/api").rstrip("/")


class HAClient:
    """Persistent async client for one HA instance.

    Owns a long-lived `httpx.AsyncClient` (don't instantiate a fresh
    one per call — TCP+TLS rebuild per turn is the dominant prior-art
    anti-pattern in surveyed Python HA integrations). Reuses HTTP
    keep-alive across calls.

    `conversation_id` lifecycle is opaque to callers: the client
    decides when to send one based on the prior response's
    `continue_conversation` field + a 4-minute idle TTL. Reset
    happens automatically on `continue_conversation=False` or after
    `CONVERSATION_ID_TTL_SEC` of no calls. HA may rotate the ID
    silently; we treat the returned ID as canonical.
    """

    def __init__(
        self,
        url: str,
        token: str,
        *,
        agent_id: str | None = None,
        language: str = "en",
        verify_ssl: bool = True,
        timeout: httpx.Timeout | None = None,
        http: httpx.AsyncClient | None = None,
        clock=None,
    ) -> None:
        self._url = _base_url(url)
        self._token = token
        self._agent_id = agent_id.strip() if agent_id else ""
        self._language = language.strip() or "en"
        self._verify_ssl = verify_ssl
        self._timeout = timeout or _default_timeout()
        self._http: httpx.AsyncClient | None = http
        self._owns_http = http is None
        self._clock = clock or time.monotonic

        # conversation_id state. _conv_id_until is a monotonic deadline;
        # when now > deadline, drop the cached ID.
        self._conv_id: str | None = None
        self._conv_id_until: float = 0.0

    @property
    def url(self) -> str:
        return self._url

    @property
    def agent_id(self) -> str | None:
        return self._agent_id or None

    @property
    def conversation_id(self) -> str | None:
        """Current cached conversation_id — useful for the `/state`
        aggregator and `/system/` dashboard card. May be None if no
        call has happened yet, or if the TTL has expired."""
        if self._conv_id and self._clock() < self._conv_id_until:
            return self._conv_id
        return None

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            import httpx  # lazy — see module-level comment
            self._http = httpx.AsyncClient(
                timeout=self._timeout,
                verify=self._verify_ssl,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        return self._http

    async def aclose(self) -> None:
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    def _headers(self) -> dict[str, str]:
        # Used when a caller passed in its own AsyncClient (tests). The
        # owned client carries the auth header on the session.
        return {"Authorization": f"Bearer {self._token}"}

    def _build_body(self, query: str) -> dict[str, Any]:
        body: dict[str, Any] = {"text": query, "language": self._language}
        if self._agent_id:
            body["agent_id"] = self._agent_id
        # Reuse conversation_id only within the idle TTL window. HA mints
        # a fresh one if we omit, which is what we want after expiry.
        if self._conv_id and self._clock() < self._conv_id_until:
            body["conversation_id"] = self._conv_id
        return body

    async def process(self, query: str) -> HAResponse:
        """Send a natural-language query to HA and return the parsed
        response. Single try; no retry — `/api/conversation/process` is
        not idempotent (a retried 'turn off the lights' could double-fire
        a script). Six-bucket error categorization via `HAResponse.outcome`.
        """
        import httpx  # lazy — see module-level comment

        query = (query or "").strip()
        if not query:
            return self._error(OUTCOME_PARSE_ERROR, "empty query", started=0.0)

        body = self._build_body(query)
        started = self._clock()
        try:
            client = await self._client()
            resp = await client.post(
                self._url + CONVERSATION_PATH,
                json=body,
                headers=self._headers(),
            )
        except httpx.TimeoutException as e:
            log_event(
                logger, "ha.call", outcome=OUTCOME_TIMEOUT,
                query_len=len(query),
                error_type=type(e).__name__,
                level=logging.WARNING,
            )
            return self._error(OUTCOME_TIMEOUT, "HA did not respond in time", started)
        except (httpx.HTTPError, ValueError) as e:
            log_event(
                logger, "ha.call", outcome=OUTCOME_NETWORK,
                query_len=len(query),
                error_type=type(e).__name__,
                level=logging.WARNING,
            )
            return self._error(OUTCOME_NETWORK, "Could not reach Home Assistant", started)

        latency_ms = int((self._clock() - started) * 1000)

        if resp.status_code == 401:
            log_event(
                logger,
                "ha.call",
                outcome="auth",
                status=401,
                latency_ms=latency_ms,
                level=logging.WARNING,
            )
            return self._error(
                OUTCOME_AUTH,
                "Home Assistant token rejected — reconnect at the speaker's setup page",
                started, latency_ms,
            )
        if resp.status_code >= 500:
            log_event(
                logger,
                "ha.call",
                outcome="agent_error",
                status=resp.status_code,
                latency_ms=latency_ms,
                level=logging.WARNING,
            )
            return self._error(
                OUTCOME_AGENT_ERROR,
                f"Home Assistant returned an internal error ({resp.status_code})",
                started, latency_ms,
            )
        if resp.status_code != 200:
            log_event(
                logger,
                "ha.call",
                outcome="parse_error",
                status=resp.status_code,
                latency_ms=latency_ms,
                level=logging.WARNING,
            )
            return self._error(
                OUTCOME_PARSE_ERROR,
                f"unexpected status {resp.status_code}",
                started, latency_ms,
            )

        try:
            data = resp.json()
        except ValueError as e:
            log_event(
                logger,
                "ha.call",
                outcome="parse_error",
                detail="json_decode",
                error_type=type(e).__name__,
                level=logging.WARNING,
            )
            return self._error(OUTCOME_PARSE_ERROR, "could not decode HA response", started, latency_ms)

        return self._parse(data, latency_ms)

    def _parse(self, data: dict[str, Any], latency_ms: int) -> HAResponse:
        response = data.get("response") or {}
        rtype = str(response.get("response_type") or "")
        speech_obj = response.get("speech") or {}
        # Prefer plain over ssml; both have the same {"speech": "..."} shape.
        plain = speech_obj.get("plain") or {}
        ssml = speech_obj.get("ssml") or {}
        speech_text = str(plain.get("speech") or ssml.get("speech") or "").strip()

        data_block = response.get("data") or {}
        error_code = data_block.get("code")
        targets_success = list(data_block.get("success") or [])
        targets_failed = list(data_block.get("failed") or [])

        conv_id = data.get("conversation_id")
        continue_conv = bool(data.get("continue_conversation"))

        # Update the cached conversation_id from HA's response. HA may
        # rotate it silently; treat what comes back as canonical. Reset
        # the cache when HA signals the conversation is done.
        if continue_conv and conv_id:
            self._conv_id = conv_id
            self._conv_id_until = self._clock() + CONVERSATION_ID_TTL_SEC
        else:
            self._conv_id = None
            self._conv_id_until = 0.0

        # Outcome bucket (for log slicing) is orthogonal to `success`
        # (for the model's behaviour). HA may return response_type=error
        # WITH a useful speech string ("I couldn't find a device called
        # 'living room TV' in the bedroom") — that text is worth speaking
        # verbatim, and `success` reflects "did HA give us text to
        # speak". The outcome bucket still flags intent_miss vs ok so
        # `jasper-trace.sh | grep ha\\.call` can slice for forensics.
        if rtype == "error":
            outcome = OUTCOME_INTENT_MISS
        elif speech_text:
            outcome = OUTCOME_OK
        else:
            outcome = OUTCOME_PARSE_ERROR
        success = bool(speech_text)

        log_event(
            logger,
            "ha.call",
            fields={
                "outcome": outcome,
                "response_type": rtype or "-",
                "error_code": error_code or "-",
                "speech_len": len(speech_text),
                "latency_ms": latency_ms,
                "conv_id": (conv_id or "-")[:12],
                "continue": continue_conv,
                "targets_success": len(targets_success),
                "targets_failed": len(targets_failed),
            },
        )

        return HAResponse(
            speech=speech_text,
            success=success,
            response_type=rtype,
            error_code=error_code,
            outcome=outcome,
            conversation_id=conv_id,
            continue_conversation=continue_conv,
            targets_success=targets_success,
            targets_failed=targets_failed,
            latency_ms=latency_ms,
            error_detail="" if success else (
                "Home Assistant said it couldn't find anything matching that"
                if error_code == "no_intent_match" else
                "Home Assistant couldn't handle that request"
                if error_code in ("failed_to_handle", "unknown") else
                "Home Assistant returned no response"
            ),
        )

    def _error(
        self,
        outcome: str,
        detail: str,
        started: float,
        latency_ms: int | None = None,
    ) -> HAResponse:
        if latency_ms is None:
            latency_ms = int((self._clock() - started) * 1000) if started else 0
        # User-facing text for each outcome. Provider-agnostic per
        # CLAUDE.md — no mention of Gemini/OpenAI/Grok.
        speech_text = {
            OUTCOME_NETWORK: "I can't reach Home Assistant right now.",
            OUTCOME_TIMEOUT: "Home Assistant didn't respond in time.",
            OUTCOME_AUTH: "I'm not authorized to control Home Assistant. "
                          "Please reconnect at the speaker's setup page.",
            OUTCOME_AGENT_ERROR: "Home Assistant had an internal error.",
            OUTCOME_PARSE_ERROR: "Home Assistant returned a response I couldn't understand.",
        }.get(outcome, "Something went wrong with Home Assistant.")
        return HAResponse(
            speech=speech_text,
            success=False,
            response_type="",
            error_code=None,
            outcome=outcome,
            conversation_id=None,
            continue_conversation=False,
            latency_ms=latency_ms,
            error_detail=detail,
        )

    # ---- Helpers used by the wizard and the doctor -------------------------

    async def probe_health(self) -> HealthProbe:
        """`GET /api/`, with the failure mode named. Never raises. Buckets:
        401/403 auth, 5xx agent_error, a 200 whose body is not a JSON object
        parse_error, not_ha for both a 200 lacking HA's `API running.` sigil
        and any other status — an `/api/` that answers 404 is not HA. Never
        touches the conversation endpoint — costly on LLM-backed HA agents."""
        import httpx  # lazy — see module-level comment

        try:
            client = await self._client()
            resp = await client.get(
                self._url + HEALTH_PATH,
                headers=self._headers(),
                timeout=_health_timeout(),
            )
        except (httpx.HTTPError, ValueError) as e:
            outcome = OUTCOME_TIMEOUT if isinstance(e, httpx.TimeoutException) else OUTCOME_NETWORK
            log_event(logger, "ha.probe_health", outcome=outcome,
                      error_type=type(e).__name__, level=logging.DEBUG)
            return HealthProbe(outcome)
        status = resp.status_code
        if status in (401, 403):
            return HealthProbe(OUTCOME_AUTH, status)
        if status >= 500:
            return HealthProbe(OUTCOME_AGENT_ERROR, status)
        if status != 200:
            return HealthProbe(OUTCOME_NOT_HA, status)
        try:
            body = resp.json()
        except ValueError as e:
            log_event(logger, "ha.probe_health", outcome=OUTCOME_PARSE_ERROR,
                      error_type=type(e).__name__, level=logging.DEBUG)
            body = None
        if not isinstance(body, dict):
            return HealthProbe(OUTCOME_PARSE_ERROR, status)
        if body.get("message") != _API_SIGIL:
            return HealthProbe(OUTCOME_NOT_HA, status)
        return HealthProbe(OUTCOME_OK, status)

    async def probe(
        self,
    ) -> tuple[HealthProbe, dict[str, Any], list[dict[str, str]]]:
        """`probe_health()`, then — only when it passed — the extras the wizard
        displays: `config()` and `list_agents()`. The two are independent, so
        run concurrently; either failing leaves {} / []."""
        import asyncio  # lazy — import cost, same reason as httpx above

        health = await self.probe_health()
        if not health.ok:
            return health, {}, []
        cfg, agents = await asyncio.gather(self.config(), self.list_agents())
        return health, cfg or {}, agents

    async def config(self) -> dict[str, Any] | None:
        """GET /api/config — used by the wizard to display location_name +
        version after a successful connect. Returns None on any error."""
        import httpx  # lazy — see module-level comment

        try:
            client = await self._client()
            resp = await client.get(
                self._url + CONFIG_PATH,
                headers=self._headers(),
                timeout=_health_timeout(),
            )
            if resp.status_code != 200:
                return None
            return resp.json()
        except (httpx.HTTPError, ValueError) as e:
            log_event(logger, "ha.config", outcome="error",
                      error_type=type(e).__name__, level=logging.DEBUG)
            return None

    async def list_agents(self) -> list[dict[str, str]]:
        """Enumerate HA conversation agents via `GET /api/states` filtered
        to entity_id starting with `conversation.`. REST-only (avoids the
        WebSocket auth dance that `conversation/agent/list` would
        require). Returns a list of {"entity_id", "name"} dicts."""
        import httpx  # lazy — see module-level comment

        try:
            client = await self._client()
            resp = await client.get(
                self._url + STATES_PATH,
                headers=self._headers(),
                timeout=_health_timeout(),
            )
            if resp.status_code != 200:
                return []
            states = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            log_event(logger, "ha.list_agents", outcome="error",
                      error_type=type(e).__name__, level=logging.DEBUG)
            return []

        agents: list[dict[str, str]] = []
        for s in states or []:
            entity_id = str(s.get("entity_id") or "")
            if not entity_id.startswith("conversation."):
                continue
            attrs = s.get("attributes") or {}
            name = str(attrs.get("friendly_name") or entity_id.split(".", 1)[-1])
            agents.append({"entity_id": entity_id, "name": name})
        return agents


def build_ha_client(cfg) -> HAClient | None:
    """Construct an HAClient from a `Config` instance, or return None when
    HA is not configured. Mirrors the gating pattern of the bus/subway
    factories — None means the model never sees the tool."""
    if not cfg.ha_enabled:
        return None
    return HAClient(
        url=cfg.ha_url,
        token=cfg.ha_token,
        agent_id=cfg.ha_agent_id or None,
        verify_ssl=cfg.ha_verify_ssl,
    )


def read_ha_env_file(path: str = HA_ENV_FILE) -> dict[str, str]:
    """Parse the wizard-written env file into a dict. Returns {} if the
    file is missing or unreadable.

    The wizard writes this file (mode 0640 group jasper-intsecrets) on
    every save/disconnect.
    Systemd-managed daemons that source it via `EnvironmentFile=` only
    see updates across process restarts — so any consumer that needs
    to reflect wizard changes immediately (jasper-control's /state
    aggregator and /system/snapshot endpoints) must read this file
    directly rather than `os.environ`.
    """
    state = read_env_file_state(path)
    if state.status == "unreadable":
        logger.debug("ha: read_ha_env_file(%s): %s", path, state.error)
    return state.values


def verify_ssl_from_state(state: Mapping[str, str]) -> bool:
    """``JASPER_HA_VERIFY_SSL`` from the wizard-owned env state; default on."""
    return parse_bool_value(state.get(ENV_VERIFY_SSL)) is not False


def unconfigured_status(url: str, token: str) -> dict[str, Any] | None:
    """The status card for credentials that cannot be probed, or None
    when both a URL and a token are present.

    Sole definition of `configured`: the probe and jasper-control's
    no-credentials path must never disagree.
    """
    if url and token:
        return None
    return {
        "configured": False, "connected": False, "url": url,
        "instance_name": None, "version": None,
        "error": None,
    }


def failed_status(error: str) -> dict[str, Any]:
    """The status card for a probe that could not be made at all, as opposed
    to one that ran and could not reach HA. Same field set as
    :func:`unconfigured_status` so every consumer of the card reads one shape.
    """
    return {
        "configured": False, "connected": False, "url": "",
        "instance_name": None, "version": None,
        "error": error,
    }


def _remaining_sec(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("probe deadline passed")
    return left


class _DeadlineReader(io.RawIOBase):
    """A socket whose reads share one deadline. A plain socket timeout starts
    again at every recv, so a peer that sends a byte at a time never meets it."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def makefile(self, *_args: Any) -> io.BufferedReader:
        return io.BufferedReader(self)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        self._sock.settimeout(_remaining_sec(self._deadline))
        return self._sock.recv_into(buffer)


def _get_json(
    url: str, token: str, *, verify_ssl: bool, deadline: float,
) -> dict[str, Any] | None:
    """The JSON object a 200 to one authorized GET carries, else None.

    ``http.client`` follows no redirect, so the bearer token goes only to the
    configured host. A failure is None and never its text: http.client quotes a
    header it refuses, and that header is the token.
    """
    # Lazy like httpx above: `jasper.voice.config` imports this module.
    import http.client
    import ssl

    conn: http.client.HTTPConnection | None = None
    try:
        parts = urllib.parse.urlsplit(url)
        connect_timeout = min(DEFAULT_CONNECT_TIMEOUT_SEC, _remaining_sec(deadline))
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        if parts.scheme == "http":
            conn = http.client.HTTPConnection(
                parts.hostname, parts.port, timeout=connect_timeout,
            )
        else:
            if verify_ssl:
                import certifi

                # httpx's trust store: the card and the voice tool must agree.
                context = ssl.create_default_context(cafile=certifi.where())
            else:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection(
                parts.hostname, parts.port, timeout=connect_timeout,
                context=context,
            )
        conn.request("GET", parts.path, headers={"Authorization": f"Bearer {token}"})
        resp = http.client.HTTPResponse(
            _DeadlineReader(conn.sock, deadline), method="GET",  # type: ignore[arg-type]
        )
        resp.begin()
        if resp.status != 200:
            return None
        body = json.loads(resp.read(_STATUS_PROBE_MAX_BYTES))
    except (OSError, http.client.HTTPException, ValueError) as e:
        log_event(logger, "ha.status_probe", outcome="error",
                  error_type=type(e).__name__, level=logging.DEBUG)
        return None
    finally:
        if conn is not None:
            conn.close()
    return body if isinstance(body, dict) else None


def probe_status(
    url: str,
    token: str,
    *,
    verify_ssl: bool = True,
    timeout_sec: float = STATUS_PROBE_TIMEOUT_SEC,
) -> dict[str, Any]:
    """One-shot reachability + version probe of an HA instance.

    Blocking, and on ``http.client``, because the resident jasper-control runs
    it on a worker thread. See ADR-0515. ``timeout_sec`` is one budget for the
    reads of both requests, and no connect starts after it; the name lookup has
    the resolver's own bound, and each address DEFAULT_CONNECT_TIMEOUT_SEC.

    Result shape:
      {
        "configured":   bool,           # url AND token both present
        "connected":    bool,           # GET /api/ returned 200 + sigil
        "url":          str,            # what we probed (normalized)
        "instance_name": str | None,    # from /api/config.location_name
        "version":      str | None,     # from /api/config.version
        "error":        str | None,     # short human-readable detail
      }
    """
    unconfigured = unconfigured_status(url, token)
    if unconfigured is not None:
        return unconfigured
    base = _base_url(url)
    deadline = time.monotonic() + timeout_sec
    health = _get_json(
        base + HEALTH_PATH, token, verify_ssl=verify_ssl, deadline=deadline,
    )
    if (health or {}).get("message") != _API_SIGIL:
        return {
            "configured": True, "connected": False, "url": base,
            "instance_name": None, "version": None,
            "error": "Couldn't reach Home Assistant — check the URL and token.",
        }
    cfg = _get_json(
        base + CONFIG_PATH, token, verify_ssl=verify_ssl, deadline=deadline,
    ) or {}
    return {
        "configured": True, "connected": True, "url": base,
        "instance_name": cfg.get("location_name") or "Home Assistant",
        "version": cfg.get("version"),
        "error": None,
    }
