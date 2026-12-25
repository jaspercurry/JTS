# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Home Assistant control tool: a relay to HA's conversation API.

Not MCP: sentence triggers and automations are reachable only through the
conversation API (ADR-0116). Within the untrusted-content window after an
email or calendar read, a consequential action is stashed and runs only on
``home_assistant_confirm`` after the user says yes, never in the call that
asks for it (ADR-0117, ADR-0157).
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

from .registry import tool

from jasper.tools.home_assistant_client import DEFAULT_READ_TIMEOUT_SEC, HAClient
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)


# Must outlive HAClient's read timeout: LLM-backed HA agents legitimately take
# 30-60 s, and the generic tool timeout would hide HA's real answer. The +5 s
# margin lets the HTTP layer surface its own error first.
_HA_TOOL_TIMEOUT_SEC = DEFAULT_READ_TIMEOUT_SEC + 5.0

HOME_ASSISTANT_LLM_DESCRIPTION = (
    "Send a natural-language smart-home request to Home Assistant. Call for "
    "device control, area commands, scenes/scripts, custom household sentence "
    "triggers, and device state queries. Pass the user's phrase close to "
    "verbatim. Do NOT call for weather (get_weather), music (Spotify or "
    "transport tools), time/date (get_current_time), transit, timers, "
    "calendar/email, general conversation, or world knowledge. Consequential "
    "actions such as unlocking, disarming, or opening a garage/gate/door may "
    "return needs_confirmation and are NOT done in that call; ask "
    "spoken_response and call home_assistant_confirm only after a clear yes in "
    "a later turn. On success speak spoken_response exactly; on failure briefly "
    "summarize error_detail. Skip the preamble."
)

# Seconds. Short enough that a stale pending can't execute if the household
# wandered off mid-exchange.
_CONFIRM_TTL_SEC = 90.0


# High-impact, security-relevant, hard-to-reverse actions, which need an
# explicit user confirmation.
#
# A best-effort English-keyword safety net, NOT a complete classifier: HA owns
# NLU, so a household sentence-trigger ("good night" wired to unlock a door) can
# bypass it. It deliberately errs toward confirming. Base verb forms ("unlock",
# not "unlocked") keep state queries from over-firing. First match wins; order
# garage/gate before the generic door rule.
# Labels complete the spoken question "Do you want me to {label}?" and never
# echo the raw, possibly-untrusted query.
_CONSEQUENTIAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bunlock(s)?\b"), "unlock the door"),
    (re.compile(r"\bdisarm(s)?\b"), "disarm the alarm"),
    (
        re.compile(
            r"\b(turn off|shut off|switch off|disable|deactivate)\b"
            r"[^.?!]*\b(alarm|security|burglar)\b"
        ),
        "turn off the alarm",
    ),
    (re.compile(r"\bopen(s)?\b[^.?!]*\bgarage\b"), "open the garage"),
    (re.compile(r"\bopen(s)?\b[^.?!]*\bgate\b"), "open the gate"),
    (re.compile(r"\bopen(s)?\b[^.?!]*\bdoor\b"), "open the door"),
)


def classify_consequential(query: str) -> str | None:
    """The human label of the consequential action `query` names, or None."""
    q = (query or "").lower()
    for pat, label in _CONSEQUENTIAL_PATTERNS:
        if pat.search(q):
            return label
    return None


@dataclass
class _Pending:
    query: str          # the original request, executed verbatim on confirm
    label: str          # human category, e.g. "unlock the door" (safe to log)
    deadline: float     # monotonic clock deadline


class _ConfirmationStore:
    """Single-slot store for one action that awaits the user's confirmation:
    `take()` clears the slot, so one "yes" runs one action, and a fresh request
    replaces an unconfirmed older one."""

    def __init__(self, *, ttl_sec: float = _CONFIRM_TTL_SEC, clock=time.monotonic) -> None:
        self._pending: _Pending | None = None
        self._ttl = ttl_sec
        self._clock = clock

    def arm(self, query: str, label: str) -> None:
        self._pending = _Pending(query, label, self._clock() + self._ttl)

    def take(self) -> _Pending | None:
        """Return and clear the pending action, or None if absent/expired."""
        p, self._pending = self._pending, None
        if p is None or self._clock() > p.deadline:
            return None
        return p

    def clear(self) -> None:
        self._pending = None


def _confirmation_gate(query: str, store: _ConfirmationStore, monitor) -> dict | None:
    """Never executes a consequential `query` in the call that requests it while
    untrusted content was read recently: the query is stashed for
    home_assistant_confirm and answered with a question. No monitor counts as
    tainted (fail-safe). None means run it now."""
    label = classify_consequential(query)
    tainted = monitor is None or monitor.is_tainted()
    if label is not None and tainted:
        store.arm(query, label)
        log_event(logger, "ha.confirm_gate", action=label)
        # The needs_confirmation rule in SYSTEM_INSTRUCTION owns the
        # wait/confirm protocol.
        return {"needs_confirmation": True, "action": label,
                "spoken_response": f"Do you want me to {label}?"}
    # A fresh command supersedes any unconfirmed pending, so a later "yes" can't
    # fire an abandoned action. The tool has no turn context, so only this and
    # the TTL bound a stale pending.
    store.clear()
    if label is not None:
        log_event(logger, "ha.consequential_direct", action=label, level=logging.DEBUG)
    return None


def _home_assistant_tool(ha: HAClient, store: _ConfirmationStore, monitor):
    @tool(
        timeout=_HA_TOOL_TIMEOUT_SEC,
        log_payload=False,
        log_args=False,
        labels=("smart-home", "home-assistant"),
        consequential=True,
        llm_description=HOME_ASSISTANT_LLM_DESCRIPTION,
    )
    async def home_assistant(query: str) -> dict:
        """Send a natural-language smart-home request to Home Assistant.

        Call this for ANY of these:
          - Device control: lights, switches, plugs, locks, blinds,
            covers, fans, thermostats, climate, appliances.
            ('turn on the bedroom lights', 'lock the front door',
             'set the thermostat to 70').
          - Area-scoped commands: 'turn off all the lights in the
            kitchen', 'is anything on upstairs'.
          - Scenes and scripts the household has set up: 'movie time',
            'good night', 'bedtime'.
          - Custom phrases the household has configured as sentence
            triggers, no matter how they sound: 'bedroom medium',
            'I'm leaving', 'kids are asleep'. Pass these through
            verbatim — Home Assistant owns the routing.
          - State queries about devices in the home: 'is the front
            door locked?', 'what's the bedroom temperature?',
            'are any lights on?'.

        Do NOT call home_assistant for:
          - Weather → call get_weather.
          - Music control / playback → call the spotify and transport
            tools.
          - Time / day / date → call get_current_time.
          - Subway or bus arrivals → call get_subway_arrivals /
            get_bus_arrivals.
          - Timers, calendar, email — those have dedicated tools.
          - General conversation, world-knowledge questions, jokes,
            chitchat.

        Pass the user's request close to verbatim. Home Assistant has
        its own language understanding; don't translate spoken phrasing
        into structured form. Pass the literal phrase the user said.

        Response shape (one of two):
          Completed action / answer:
            spoken_response: str  — speak this; HA phrased its own response
            success: bool         — true if HA returned usable text
            response_type: str    — 'action_done' | 'query_answer' | 'error' | ''
            error_code: str|null  — 'no_intent_match' | 'no_valid_targets'
                                    | 'failed_to_handle' | 'unknown' | null
            error_detail: str     — human-readable detail on failure
          Confirmation needed (consequential action, NOT done yet):
            needs_confirmation: true
            action: str           — short label, e.g. 'unlock the door'
            spoken_response: str  — a yes/no question to speak

        Consequential actions (unlocking, disarming an alarm, opening a
        garage/gate/door) are NOT carried out here — the tool returns
        `needs_confirmation: true`. Speak the `spoken_response` question,
        wait for the user, and only call home_assistant_confirm if they
        say yes. This protects the household from a request that didn't
        come from them.

        Voice answer style:
          On a completed success, speak `spoken_response` exactly — Home
          Assistant phrased its own response. Don't add 'OK' or 'Done' on
          top of it. On failure (success=false), speak the `error_detail`
          briefly in your own words ('Home Assistant couldn't find that' /
          'I can't reach Home Assistant right now'). Don't apologize at
          length and don't offer to try again unless the user asks.

        Skip the preamble — Home Assistant typically responds in
        well under a second on the rule-based path, and the user
        gains nothing from a status update.
        """
        confirmation = _confirmation_gate(query, store, monitor)
        if confirmation is not None:
            return confirmation
        result = await ha.process(query)
        return result.as_tool_result()

    return home_assistant


def _home_assistant_confirm_tool(ha: HAClient, store: _ConfirmationStore):
    @tool(
        timeout=_HA_TOOL_TIMEOUT_SEC,
        log_payload=False,
        log_args=False,
        labels=("smart-home", "home-assistant", "confirmation"),
        consequential=True,
    )
    async def home_assistant_confirm() -> dict:
        """Carry out the consequential smart-home action that
        home_assistant just asked the user to confirm.

        Call this ONLY when both are true:
          1. home_assistant returned `needs_confirmation: true`, and
          2. the user then clearly said yes ('yes', 'go ahead', 'do it')
             in a later turn.
        Takes no arguments — it runs the exact action that was pending.
        Do NOT call it in the same turn as the request, and do NOT call
        it if the user declined, changed the subject, or said anything
        other than a clear yes — the action is cancelled. If nothing is
        pending (the request expired or was already confirmed) the tool
        says so; relay that.

        Response shape: the same completed-action shape as home_assistant
        (spoken_response / success / response_type / error_code /
        error_detail). Speak `spoken_response`.
        """
        pending = store.take()
        if pending is None:
            return {"success": False,
                    "spoken_response": "There's nothing waiting to be confirmed."}
        log_event(logger, "ha.confirm_execute", action=pending.label)
        result = await ha.process(pending.query)
        return result.as_tool_result()

    return home_assistant_confirm


def make_home_assistant_tools(ha: HAClient | None, *, monitor=None, clock=time.monotonic):
    """[] when HA is not configured, so the model never sees a tool whose every
    call would fail. `monitor=None` is the fail-safe: always confirm."""
    if ha is None:
        return []
    store = _ConfirmationStore(clock=clock)
    return [_home_assistant_tool(ha, store, monitor), _home_assistant_confirm_tool(ha, store)]
