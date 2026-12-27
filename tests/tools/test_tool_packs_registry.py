# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The TOOL_PACKS walk: `register_packs` gives the declared tools in the
declared order, with gating, user choices and one bad pack kept apart."""
from __future__ import annotations

import asyncio
import contextlib
import types

import pytest

from jasper.tools import packs as packs_module
from jasper.tools.catalog import build_catalog
from jasper.tools.packs import (
    TOOL_PACKS,
    CapabilityPack,
    CatalogPack,
    PackOutcome,
    outcomes_to_state,
    register_packs,
)
from jasper.tools.registry import PythonExecutor, Tool, ToolDefinition, ToolRegistry, dispatch_tool
from jasper.tools.time import make_time_tools
from jasper.tools.tool_state import ToolState
from jasper.tools.weather import make_weather_tools
from tests._tool_pack_contract import (
    ALWAYS_ON_TOOL_NAMES,
    EXPECTED_TOOL_NAMES,
    PACK_ORDER,
    assert_duplicate_pack_fails_without_partial_registration,
    assert_duplicate_second_pack_fails_without_rolling_back_first,
    full_registry,
    full_tool_deps,
    minimal_registry,
    minimal_tool_deps,
    transit_tool_stubs,
)

TIME_PACK = CapabilityPack("time_pack", lambda _d: make_time_tools())
WEATHER_PACK = CapabilityPack("weather_pack", lambda _d: make_weather_tools(None))


def _register(*packs, deps=None, disabled=(), registry=None) -> tuple[ToolRegistry, dict[str, PackOutcome]]:
    """Walk these packs, or the shipped ones, with no stored user choice."""
    registry = registry or ToolRegistry()
    outcomes = register_packs(registry, deps or full_tool_deps(), disabled=frozenset(disabled),
                              disabled_packs=frozenset(), packs=packs or None)
    return registry, {outcome.name: outcome for outcome in outcomes}


class _ExplicitOnlyRegistry(ToolRegistry):
    def register(self, *_args, **_kwargs):  # pragma: no cover - failure path
        raise AssertionError("migrated pack must register explicit Tool objects")


class _FakeWeather:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get_weather(self, location: str = "") -> dict:
        self.calls.append(location)
        return {"location": location, "ok": True}


@pytest.mark.parametrize(("pack_name", "tool_name", "properties"), [
    ("time", "get_current_time", {}),
    ("weather", "get_weather", {"location": {"type": "string"}}),
])
def test_a_shipped_pack_crosses_the_explicit_tool_boundary(pack_name, tool_name, properties):
    """The two copyable production examples of explicit ToolDefinition +
    PythonExecutor authoring, from the pack to the model and the catalog."""
    weather = _FakeWeather()
    (pack,) = [pack for pack in TOOL_PACKS if pack.name == pack_name]
    reg, outcomes = _register(pack, deps=full_tool_deps(weather=weather), registry=_ExplicitOnlyRegistry())

    assert outcomes == {pack_name: PackOutcome(pack_name, "registered", tool_count=1)}
    assert reg.tool_packs == {tool_name: pack_name}
    tool = reg.get(tool_name)
    assert isinstance(tool.definition, ToolDefinition) and isinstance(tool.executor, PythonExecutor)
    parameters = {"type": "object", "properties": properties}
    assert (tool.parameters, tool.definition.labels, tool.providers, tool.timeout) == (
        parameters, (pack_name, "utility"), None, 12.0)

    declared = {"name": tool_name, "description": tool.model_facing_description(), "parameters": parameters}
    assert reg.function_declarations() == [declared]
    assert reg.openai_tools() == [{"type": "function", **declared}]
    assert tool.to_manifest_entry()["input_schema"] == parameters
    row = build_catalog(reg, frozenset(), packs=(pack,))["tools"][0]
    assert (row["name"], row["status"], row["pack"]["id"], row["labels"], row["parameters"]) == (
        tool_name, "active", pack_name, [pack_name, "utility"], parameters)

    if properties:
        answer = {"location": "Tampa, Florida", "ok": True}
        assert asyncio.run(dispatch_tool(reg, tool_name, {"location": "Tampa, Florida"})) == answer
        assert weather.calls == ["Tampa, Florida"]
    else:
        answer = asyncio.run(dispatch_tool(reg, tool_name, {}))
        assert set(answer) == {"local_time", "timezone", "day_of_week"}
        assert len(answer["local_time"]) == len("2026-05-21T15:47")


def _echo_tool(name: str) -> Tool:
    class Echo:
        async def execute(self, args):
            return {"tool": name, **args}

    return Tool(executor=Echo(), definition=ToolDefinition(
        name=name, description="Echo contributor input.", labels=("contrib", "example"),
        parameters={"type": "object", "properties": {"text": {"type": "string"}}}))


def test_custom_capability_pack_registers_explicit_tool_boundary():
    """A contributor hands the registry a built definition and executor
    instead of a decorated Python function."""
    pack = CapabilityPack("contrib_echo", lambda _d: [_echo_tool("contrib_echo")], category="Utilities",
                          catalog_pack=CatalogPack("contrib-echo", "Contributor Echo", "Example capability."))
    reg, outcomes = _register(pack)

    assert outcomes == {"contrib_echo": PackOutcome("contrib_echo", "registered", tool_count=1)}
    assert reg.tool_packs == {"contrib_echo": "contrib_echo"}
    assert reg.tools["contrib_echo"].to_manifest_entry()["labels"] == ["contrib", "example"]
    assert asyncio.run(dispatch_tool(reg, "contrib_echo", {"text": "hi"})) == {"tool": "contrib_echo", "text": "hi"}


def test_the_shipped_packs_register_every_tool_in_order():
    """Registration order is load-bearing: models over-rely on it."""
    assert [pack.name for pack in TOOL_PACKS] == PACK_ORDER
    reg, outcomes = _register()

    assert list(reg.tools) == EXPECTED_TOOL_NAMES
    assert list(outcomes) == PACK_ORDER
    assert {(outcome.status, outcome.error) for outcome in outcomes.values()} == {("registered", None)}
    assert sum(outcome.tool_count for outcome in outcomes.values()) == len(EXPECTED_TOOL_NAMES)
    # The live registry keeps a tool -> pack index for the catalog.
    assert set(reg.tool_packs) == set(reg.tools)
    assert [reg.tool_packs[name] for name in (
        "spotify_play", "get_volume", "calendar_today_summary", "gmail_unread_summary")] == [
        "spotify", "audio", "calendar", "gmail"]


def test_real_build_registry_wrapper_produces_full_set(monkeypatch):
    """Pin the PRODUCTION entry point, not just the pack walk."""
    from jasper.voice.daemon_main import _build_registry  # lazy: import cost

    monkeypatch.setenv("JASPER_HOSTNAME", "jts3.local")
    reg = _build_registry(
        types.SimpleNamespace(spotify_device_name="JTS"),
        None,                     # renderer
        None,                     # weather
        transit_tool_stubs(),     # transit_tools
        None,                     # volume_coordinator
        spotify_router=object(),
        timer_scheduler=object(),
        # An account whose stored access no longer works: the session has no client.
        google_clients=types.SimpleNamespace(
            list_account_names=lambda: ["jasper"], resolve_account=lambda _name: "jasper",
            session=lambda _name: contextlib.nullcontext()),
        google_routes=object(),
        ha=object(),
        wake_event_store=object(),
    )
    assert list(reg.tools) == EXPECTED_TOOL_NAMES
    answer = asyncio.run(dispatch_tool(reg, "calendar_today_summary", {}))
    assert answer["setup_url"] == "http://jts3.local/assistant/google/"


def test_unsatisfied_gates_drop_their_tools():
    assert set(minimal_registry().tools) == ALWAYS_ON_TOOL_NAMES
    _reg, outcomes = _register(deps=minimal_tool_deps())
    assert {name: (outcome.status, outcome.tool_count) for name, outcome in outcomes.items()
            if not outcome.tool_count} == {
        # The gate said no: expected, not a fault.
        "timer": ("skipped", 0), "calendar": ("skipped", 0), "gmail": ("skipped", 0),
        # The factory built, and had nothing to offer.
        "transit": ("registered", 0), "travel_routes": ("registered", 0), "home_assistant": ("registered", 0),
        "diagnostic": ("registered", 0),
    }


def test_a_user_choice_drops_the_named_tools_only():
    """It is no build failure: the pack stays "registered" with fewer tools."""
    dropped = {"get_weather", "spotify_play"}
    reg, outcomes = _register(disabled=dropped)
    survivors = [name for name in EXPECTED_TOOL_NAMES if name not in dropped]
    assert list(reg.tools) == list(reg.tool_packs) == survivors
    assert outcomes["weather"] == PackOutcome("weather", "registered", tool_count=0)
    assert sum(outcome.tool_count for outcome in outcomes.values()) == len(survivors)

    google = {"calendar_today_summary", "calendar_upcoming", "gmail_unread_summary", "gmail_read_thread"}
    assert set(full_registry(disabled_packs=frozenset({"google"})).tools) == set(EXPECTED_TOOL_NAMES) - google


def test_the_stored_choice_is_read_only_when_none_is_passed(monkeypatch):
    def unexpected():
        raise AssertionError("read_tool_state must not be called with explicit state")

    monkeypatch.setattr(packs_module, "read_tool_state", unexpected)
    assert list(full_registry().tools) == EXPECTED_TOOL_NAMES

    for stored, missing in ((ToolState(), set()), (ToolState(disabled_tools=frozenset({"get_weather"})), {"get_weather"})):
        monkeypatch.setattr(packs_module, "read_tool_state", lambda stored=stored: stored)
        reg = ToolRegistry()
        register_packs(reg, full_tool_deps())
        assert set(reg.tools) == set(EXPECTED_TOOL_NAMES) - missing


def _boom(_deps):
    raise RuntimeError("simulated failure")


@pytest.mark.parametrize("broken", [
    CapabilityPack("broken", _boom),
    CapabilityPack("broken", lambda _d: (), gate=_boom),
    # Registration fails on the second item, which is neither callable nor a Tool.
    CapabilityPack("broken", lambda _d: [_echo_tool("broken_tool"), object()]),
], ids=["build", "gate", "registration"])
def test_a_broken_pack_fails_alone(monkeypatch, broken):
    """Its error is the alarm that check_tool_packs fails on."""
    monkeypatch.setattr(packs_module, "TOOL_PACKS", (TIME_PACK, broken, WEATHER_PACK))
    reg, outcomes = _register()

    assert {name: outcome.status for name, outcome in outcomes.items()} == {
        "time_pack": "registered", "broken": "failed", "weather_pack": "registered"}
    assert (outcomes["broken"].tool_count, bool(outcomes["broken"].error)) == (0, True)
    assert reg.tool_packs == {"get_current_time": "time_pack", "get_weather": "weather_pack"}
    assert set(reg.tools) == set(reg.tool_packs)


def test_duplicate_tool_name_fails_its_own_pack_and_rolls_it_back():
    """A pack-contract failure, never last-writer-wins, and an earlier pack
    keeps its tools."""
    assert_duplicate_pack_fails_without_partial_registration(
        pack=CapabilityPack("duplicate", lambda _d: [*make_time_tools(), *make_time_tools()]),
        deps=object(), expected_rolled_back_names={"get_current_time"})
    assert_duplicate_second_pack_fails_without_rolling_back_first(
        first_pack=TIME_PACK,
        duplicate_pack=CapabilityPack("duplicate", lambda _d: [*make_weather_tools(None), *make_time_tools()]),
        deps=object(), expected_remaining_names={"get_current_time"}, expected_rolled_back_names={"get_weather"})


def test_outcomes_to_state_is_json_shaped():
    """The one wire shape of /state.voice.tool_packs and the doctor."""
    assert outcomes_to_state([
        PackOutcome("audio", "registered", tool_count=5),
        PackOutcome("timer", "skipped"),
        PackOutcome("broken", "failed", error="RuntimeError('x')"),
    ]) == [
        {"name": "audio", "status": "registered", "tool_count": 5, "error": None},
        {"name": "timer", "status": "skipped", "tool_count": 0, "error": None},
        {"name": "broken", "status": "failed", "tool_count": 0, "error": "RuntimeError('x')"},
    ]


def test_content_bearing_tools_pin_log_redaction():
    """An email body, or a close-to-verbatim "unlock the front door", never
    reaches an INFO log. The manifest carries neither flag."""
    tools = full_registry().tools
    private_args = {"home_assistant", "home_assistant_confirm", "get_travel_routes"}
    assert {name for name, tool in tools.items() if not tool.log_args} == private_args
    assert {name for name, tool in tools.items() if not tool.log_payload} == private_args | {
        "calendar_today_summary", "calendar_upcoming", "gmail_unread_summary", "gmail_read_thread"}
