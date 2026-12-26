# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from dataclasses import dataclass

import pytest

from jasper.tools.home_assistant_client import (
    DEFAULT_READ_TIMEOUT_SEC,
    HAResponse,
    OUTCOME_NETWORK,
    OUTCOME_OK,
)
from jasper.tools.registry import DEFAULT_TOOL_TIMEOUT_SEC, ToolRegistry, build_tool, dispatch_tool
from jasper.tools.untrusted import UntrustedContentMonitor
from jasper.tools.home_assistant import classify_consequential, make_home_assistant_tools
from tests._log_events import event_fields, event_records, leaked_lines


@dataclass
class _FakeHAClient:
    """Not a subclass of HAClient, so a call outside the documented surface fails."""
    response: HAResponse
    calls: list = None

    def __post_init__(self):
        if self.calls is None:
            self.calls = []

    async def process(self, query: str) -> HAResponse:
        self.calls.append(query)
        return self.response


def _ok_response(speech: str = "Done.") -> HAResponse:
    return HAResponse(
        speech=speech,
        success=True,
        response_type="action_done",
        error_code=None,
        outcome=OUTCOME_OK,
        conversation_id="conv-1",
        continue_conversation=False,
        latency_ms=42,
    )


def _network_error_response() -> HAResponse:
    return HAResponse(
        speech="I can't reach Home Assistant right now.",
        success=False,
        response_type="",
        error_code=None,
        outcome=OUTCOME_NETWORK,
        conversation_id=None,
        continue_conversation=False,
        latency_ms=12,
        error_detail="Connection refused",
    )


def _ha_tool(fake, **kw):
    return make_home_assistant_tools(fake, **kw)[0]


def test_returns_empty_when_ha_is_none():
    assert make_home_assistant_tools(None) == []


def test_returns_home_assistant_and_confirm_tools():
    fake = _FakeHAClient(_ok_response())
    tools = make_home_assistant_tools(fake)
    assert len(tools) == 2
    names = {build_tool(fn).name for fn in tools}
    assert names == {"home_assistant", "home_assistant_confirm"}


def test_tool_description_mentions_smart_home():
    built = build_tool(_ha_tool(_FakeHAClient(_ok_response())))
    desc = built.description.lower()
    assert "home assistant" in desc
    assert "smart-home" in desc or "smart home" in desc


def test_tool_schema_has_query_string_param():
    built = build_tool(_ha_tool(_FakeHAClient(_ok_response())))
    assert built.parameters["type"] == "object"
    assert "query" in built.parameters["properties"]
    assert built.parameters["properties"]["query"]["type"] == "string"
    assert built.parameters.get("required") == ["query"]


def test_both_tools_redact_argument_and_payload_previews():
    fake = _FakeHAClient(_ok_response())
    for fn in make_home_assistant_tools(fake):
        built = build_tool(fn)
        assert built.log_args is False
        assert built.log_payload is False


async def test_tool_dispatches_query_to_process_verbatim():
    fake = _FakeHAClient(_ok_response("Turned on the bedroom lights."))
    fn = _ha_tool(fake)

    result = await fn("turn on the bedroom lights")

    assert fake.calls == ["turn on the bedroom lights"]
    assert result["success"] is True
    # HA replies are not fenced: the consequential-action gate handles the confused-deputy risk.
    assert result["spoken_response"] == "Turned on the bedroom lights."
    assert result["response_type"] == "action_done"
    assert result["error_code"] is None
    assert result["error_detail"] == ""


async def test_dispatch_logs_redact_household_phrase(caplog):
    fake = _FakeHAClient(_ok_response("Turned on the bedroom lights."))
    registry = ToolRegistry()
    for fn in make_home_assistant_tools(fake):
        registry.register(fn)

    with caplog.at_level(logging.INFO, logger="jasper.tools.registry"):
        result = await dispatch_tool(
            registry,
            "home_assistant",
            {"query": "turn on the bedroom lights"},
        )

    assert result["success"] is True
    assert fake.calls == ["turn on the bedroom lights"]
    assert event_fields(caplog, "tool.dispatch_start")["args"].startswith(
        "<redacted keys=query len="
    )
    assert event_fields(caplog, "tool.dispatch_done")["payload"].startswith(
        "<redacted len="
    )
    assert not leaked_lines(caplog, "turn on the bedroom lights")
    assert not leaked_lines(caplog, "Turned on the bedroom lights")


async def test_tool_surfaces_error_detail_on_failure():
    fake = _FakeHAClient(_network_error_response())
    fn = _ha_tool(fake)

    result = await fn("turn on the lights")

    assert result["success"] is False
    assert result["spoken_response"] == "I can't reach Home Assistant right now."
    assert result["error_detail"] == "Connection refused"


async def test_tool_passes_household_specific_phrases_unchanged():
    """HA matches household sentence triggers such as 'bedroom medium' word for word."""
    fake = _FakeHAClient(_ok_response("OK."))
    fn = _ha_tool(fake)

    await fn("bedroom medium")
    await fn("I'm leaving")
    await fn("kids are asleep")

    assert fake.calls == ["bedroom medium", "I'm leaving", "kids are asleep"]


@pytest.mark.parametrize("query", [
    "unlock the front door",
    "unlock the back door please",
    "can you unlock the door",
    "disarm the alarm",
    "turn off the alarm",
    "disable the security system",
    "deactivate the burglar alarm",
    "open the garage",
    "open the garage door",
    "open the gate",
    "open the front door",
])
def test_classify_consequential_flags_high_impact(query):
    assert classify_consequential(query) is not None


@pytest.mark.parametrize("query", [
    "turn on the bedroom lights",
    "turn off the kitchen lights",
    "lock the front door",
    "set the thermostat to 70",
    "good night",
    "movie time",
    "is the front door locked?",
    "is the door unlocked?",       # state query, base-form classifier won't fire
    "open the blinds",
    "open the curtains",
    "close the garage",            # closing grants no access
    "what's the bedroom temperature?",
])
def test_classify_consequential_ignores_safe_actions(query):
    assert classify_consequential(query) is None


async def test_consequential_request_gates_without_calling_ha():
    fake = _FakeHAClient(_ok_response("Unlocked the front door."))
    ha_tool, _confirm = make_home_assistant_tools(fake)

    out = await ha_tool("unlock the front door")

    assert out["needs_confirmation"] is True
    assert out["action"]
    assert "?" in out["spoken_response"]
    assert fake.calls == []


async def test_confirm_executes_pending_and_relays_original_query():
    fake = _FakeHAClient(_ok_response("Unlocked the front door."))
    ha_tool, confirm = make_home_assistant_tools(fake)

    await ha_tool("unlock the front door")
    out = await confirm()

    # The original query, not one derived from the label.
    assert fake.calls == ["unlock the front door"]
    assert out["success"] is True
    assert out["spoken_response"] == "Unlocked the front door."


async def test_confirm_with_nothing_pending_does_not_call_ha():
    fake = _FakeHAClient(_ok_response())
    _ha_tool_, confirm = make_home_assistant_tools(fake)

    out = await confirm()

    assert fake.calls == []
    assert out["success"] is False
    assert "nothing" in out["spoken_response"].lower()


async def test_confirm_is_single_use():
    fake = _FakeHAClient(_ok_response("Unlocked."))
    ha_tool, confirm = make_home_assistant_tools(fake)

    await ha_tool("unlock the door")
    first = await confirm()
    second = await confirm()

    assert fake.calls == ["unlock the door"]
    assert first["success"] is True
    assert second["success"] is False


async def test_pending_expires_after_ttl():
    fake = _FakeHAClient(_ok_response("Unlocked."))
    now = {"t": 1000.0}
    ha_tool, confirm = make_home_assistant_tools(fake, clock=lambda: now["t"])

    await ha_tool("unlock the door")
    now["t"] += 1000.0            # well past the 90s TTL
    out = await confirm()

    assert fake.calls == []
    assert out["success"] is False


async def test_latest_consequential_request_replaces_pending():
    fake = _FakeHAClient(_ok_response("Done."))
    ha_tool, confirm = make_home_assistant_tools(fake)

    await ha_tool("unlock the front door")
    await ha_tool("disarm the alarm")
    await confirm()

    assert fake.calls == ["disarm the alarm"]


async def test_intervening_command_clears_stale_pending():
    """A later "yes" must not fire the abandoned action. The tool has no turn context, so only this
    rule and the TTL bound a stale request."""
    fake = _FakeHAClient(_ok_response("OK."))
    monitor = UntrustedContentMonitor()
    monitor.mark()
    ha_tool, confirm = make_home_assistant_tools(fake, monitor=monitor)

    await ha_tool("unlock the front door")
    await ha_tool("turn on the kitchen lights")
    out = await confirm()

    assert out["success"] is False
    assert "nothing" in out["spoken_response"].lower()
    assert fake.calls == ["turn on the kitchen lights"]


async def test_non_consequential_uses_fast_path():
    fake = _FakeHAClient(_ok_response("Turned on the lights."))
    ha_tool, _confirm = make_home_assistant_tools(fake)

    out = await ha_tool("turn on the living room lights")

    assert "needs_confirmation" not in out
    assert fake.calls == ["turn on the living room lights"]
    assert out["spoken_response"] == "Turned on the lights."


async def test_clean_session_runs_consequential_without_confirmation(caplog):
    """The taint window asks for a confirmation only after untrusted content was read."""
    fake = _FakeHAClient(_ok_response("Unlocked the front door."))
    monitor = UntrustedContentMonitor()
    ha_tool, _confirm = make_home_assistant_tools(fake, monitor=monitor)

    with caplog.at_level(logging.DEBUG, logger="jasper.tools.home_assistant"):
        out = await ha_tool("unlock the front door")

    assert "needs_confirmation" not in out
    assert fake.calls == ["unlock the front door"]
    assert out["success"] is True
    assert event_fields(caplog, "ha.consequential_direct")["action"] == (
        "unlock the door"
    )


async def test_tainted_session_confirms_consequential():
    fake = _FakeHAClient(_ok_response("Unlocked."))
    monitor = UntrustedContentMonitor()
    monitor.mark()
    ha_tool, _confirm = make_home_assistant_tools(fake, monitor=monitor)

    out = await ha_tool("unlock the front door")

    assert out["needs_confirmation"] is True
    assert fake.calls == []


async def test_taint_expires_then_runs_directly():
    fake = _FakeHAClient(_ok_response("Unlocked."))
    now = {"t": 1000.0}
    monitor = UntrustedContentMonitor(window_sec=600.0, clock=lambda: now["t"])
    monitor.mark()
    now["t"] += 601.0                                        # just past 10 min
    ha_tool, _confirm = make_home_assistant_tools(
        fake, monitor=monitor, clock=lambda: now["t"],
    )

    out = await ha_tool("unlock the front door")

    assert "needs_confirmation" not in out
    assert fake.calls == ["unlock the front door"]


async def test_no_monitor_is_failsafe_always_confirms():
    """A wiring miss must fail to the cautious side."""
    fake = _FakeHAClient(_ok_response("Unlocked."))
    ha_tool, _confirm = make_home_assistant_tools(fake)

    out = await ha_tool("unlock the front door")

    assert out["needs_confirmation"] is True
    assert fake.calls == []


async def test_taint_only_gates_consequential_not_normal_commands():
    fake = _FakeHAClient(_ok_response("Turned on the lights."))
    monitor = UntrustedContentMonitor()
    monitor.mark()
    ha_tool, _confirm = make_home_assistant_tools(fake, monitor=monitor)

    out = await ha_tool("turn on the living room lights")

    assert "needs_confirmation" not in out
    assert fake.calls == ["turn on the living room lights"]


def test_system_instruction_teaches_needs_confirmation_flow():
    """The model must speak the question, wait, and confirm only on a yes."""
    from jasper.voice.prompt import SYSTEM_INSTRUCTION as S

    assert "needs_confirmation" in S
    low = S.lower()
    assert "not acted yet" in low
    assert "confirmation tool" in low
    assert "same turn" in low


async def test_gate_and_execute_emit_structured_logs_without_utterance(caplog):
    fake = _FakeHAClient(_ok_response("Done."))
    ha_tool, confirm = make_home_assistant_tools(fake)

    with caplog.at_level(logging.INFO, logger="jasper.tools.home_assistant"):
        await ha_tool("open the garage door for my buddy Reginald")
        await confirm()

    assert len(event_records(caplog, "ha.confirm_gate")) == 1
    assert len(event_records(caplog, "ha.confirm_execute")) == 1
    # The log carries the category label, never the raw utterance.
    assert event_fields(caplog, "ha.confirm_gate")["action"] == "open the garage"
    assert not leaked_lines(caplog, "Reginald")


def _names(decls):
    return {d["name"] for d in decls}


def test_schema_serializes_for_gemini():
    fake = _FakeHAClient(_ok_response())
    registry = ToolRegistry()
    for fn in make_home_assistant_tools(fake):
        registry.register(fn)

    decls = registry.function_declarations(provider="gemini")
    assert _names(decls) == {"home_assistant", "home_assistant_confirm"}
    ha = next(d for d in decls if d["name"] == "home_assistant")
    assert ha["parameters"]["properties"]["query"]["type"] == "string"


def test_schema_serializes_for_openai():
    fake = _FakeHAClient(_ok_response())
    registry = ToolRegistry()
    for fn in make_home_assistant_tools(fake):
        registry.register(fn)

    decls = registry.openai_tools(provider="openai")
    assert all(d["type"] == "function" for d in decls)
    assert _names(decls) == {"home_assistant", "home_assistant_confirm"}


def test_schema_serializes_for_grok():
    """Grok shares OpenAI's wire format."""
    fake = _FakeHAClient(_ok_response())
    registry = ToolRegistry()
    for fn in make_home_assistant_tools(fake):
        registry.register(fn)

    decls = registry.openai_tools(provider="grok")
    assert _names(decls) == {"home_assistant", "home_assistant_confirm"}


def test_tools_are_visible_to_all_providers():
    fake = _FakeHAClient(_ok_response())
    for fn in make_home_assistant_tools(fake):
        assert build_tool(fn).providers is None


def test_both_tools_declare_consequential_risk_flag():
    """The tool store's policy layer reads this flag."""
    fake = _FakeHAClient(_ok_response())
    for fn in make_home_assistant_tools(fake):
        declared = build_tool(fn).definition
        assert declared.consequential is True
        assert declared.untrusted_output is False


def test_both_tools_declare_timeout_longer_than_read_timeout():
    """An LLM-backed HA agent takes 30-60 s and the client's read timeout is 90 s, so the default
    12 s tool budget would cut off a slow turn."""
    fake = _FakeHAClient(_ok_response())
    for fn in make_home_assistant_tools(fake):
        built = build_tool(fn)
        assert built.timeout > DEFAULT_TOOL_TIMEOUT_SEC
        assert built.timeout > DEFAULT_READ_TIMEOUT_SEC
