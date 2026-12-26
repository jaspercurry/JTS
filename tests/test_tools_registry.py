# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Literal, Optional

import pytest

from jasper.tools.registry import (
    PythonExecutor,
    Tool,
    ToolDefinition,
    ToolRegistry,
    _annotation_to_schema,
    build_tool,
    tool,
)
from jasper.tools.spotify import make_spotify_tools
from jasper.tools.weather import make_weather_tools
from tests._log_events import event_fields, event_records


@tool()
async def play(query: str, kind: Literal["track", "album"] = "track", count: int | None = None,
               tags: list[str] | None = None) -> dict:
    """Search and play.

    With a rule."""
    return {}


@tool()
async def bare() -> dict:
    """Bare."""
    return {}


PLAY = {
    "name": "play",
    "description": "Search and play.\n\nWith a rule.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "kind": {"type": "string", "enum": ["track", "album"]},
            "count": {"type": "integer"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["query"],
    },
}
BARE = {"name": "bare", "description": "Bare.", "parameters": {"type": "object", "properties": {}}}


def _registry(*functions, **options) -> ToolRegistry:
    registry = ToolRegistry()
    for function in functions:
        registry.register(function, **options)
    return registry


def test_each_provider_gets_the_signature_and_the_docstring_in_its_own_shape():
    registry = _registry(play, bare)
    assert registry.function_declarations() == [PLAY, BARE]
    # The flat shape of the Realtime API, not the one of Chat Completions.
    assert registry.openai_tools() == [{"type": "function", **PLAY}, {"type": "function", **BARE}]


@pytest.mark.parametrize(("annotation", "schema"), [
    (str, {"type": "string"}), (int, {"type": "integer"}), (float, {"type": "number"}), (bool, {"type": "boolean"}),
    (Literal["a", "b"], {"type": "string", "enum": ["a", "b"]}),
    # No provider accepts an enum of two types.
    (Literal["a", 1], {"type": "string"}),
    (list[int], {"type": "array", "items": {"type": "integer"}}),
    (tuple[str, ...], {"type": "array", "items": {"type": "string"}}),
    (dict, {"type": "string"}),
    # Python 3.13 gives the two spellings of an optional value two origins.
    (int | None, {"type": "integer"}), (float | None, {"type": "number"}), (Optional[int], {"type": "integer"}),
    (list[str] | None, {"type": "array", "items": {"type": "string"}}),
], ids=str)
def test_an_annotation_becomes_a_json_schema(annotation, schema):
    assert _annotation_to_schema(annotation) == schema


FLAGS = ("untrusted_output", "consequential", "log_payload", "log_args")


@pytest.mark.parametrize("options", [
    {},
    {"name": "renamed", "timeout": 90.0, "labels": ("audio",), "providers": {"openai"}, "llm_description": "Short."},
    *({flag: value} for flag in FLAGS for value in (True, False)),
], ids=str)
def test_the_decorator_options_reach_the_tool_that_dispatch_finds(options):
    @tool(**options)
    async def plain() -> dict:
        """Long text."""
        return {}

    built = _registry(plain).get(options.get("name", "plain"))
    expected = {
        "name": "plain", "description": "Long text.", "providers": None, "timeout": 12.0, "log_payload": True,
        "log_args": True, "llm_description": None, "labels": (), "untrusted_output": False, "consequential": False,
        "parameters": {"type": "object", "properties": {}}, **options}
    assert {name: getattr(built, name) for name in expected} == expected
    assert {name: getattr(built.definition, name) for name in expected} == expected
    assert isinstance(built.executor, PythonExecutor) and built.fn is plain
    assert _registry(plain).get("missing") is None


def test_register_tool_accepts_explicit_definition_and_executor():
    built = Tool(definition=ToolDefinition(name="explicit_tool", description="x", parameters={}), executor=object())
    registry = ToolRegistry(tool_packs={"explicit_tool": "old_pack"})
    assert registry.register_tool(built) is built
    assert registry.get("explicit_tool") is built
    assert "explicit_tool" not in registry.tool_packs
    with pytest.raises(AttributeError):
        built.fn


@pytest.mark.parametrize(("declared", "registered", "seen_by"), [
    (None, None, {"gemini", "openai", "grok"}),
    ({"openai"}, None, {"openai"}),
    ({"gemini", "openai"}, None, {"gemini", "openai"}),
    # The place that wires a tool can close it without a change to its source.
    (None, {"openai"}, {"openai"}),
    ({"gemini"}, {"openai"}, {"openai"}),
])
def test_a_tool_is_shown_only_to_its_providers(declared, registered, seen_by):
    @tool(providers=declared)
    async def special() -> dict:
        """."""
        return {}

    registry = _registry(special, providers=registered)
    registry.register(bare)
    for provider in ("gemini", "openai", "grok"):
        names = ["special", "bare"] if provider in seen_by else ["bare"]
        assert [entry["name"] for entry in registry.function_declarations(provider=provider)] == names
        assert [entry["name"] for entry in registry.openai_tools(provider=provider)] == names
    assert registry.openai_tools() == registry.openai_tools(provider="openai")
    assert registry.function_declarations() == registry.function_declarations(provider="gemini")
    # A call that was already made still has to run.
    assert registry.get("special") is not None


@pytest.mark.parametrize("coroutine", [True, False])
def test_a_tool_that_blocks_the_voice_loop_is_named_at_registration(caplog, coroutine):
    """A plain function runs on the event loop, outside the time limit of its
    tool, so it stops wake and audio."""
    @tool()
    def blocking() -> dict:
        """."""
        return {}

    with caplog.at_level("WARNING", logger="jasper.tools.registry"):
        build_tool(bare if coroutine else blocking)
    if coroutine:
        assert not event_records(caplog, "tool.sync_fn")
    else:
        assert event_fields(caplog, "tool.sync_fn")["tool"] == "blocking"


@pytest.mark.parametrize("override", [None, "My own prompt.", "  "])
@pytest.mark.parametrize("short", [None, "Set volume."])
def test_the_model_reads_the_users_prompt_before_the_short_one_before_the_docstring(short, override):
    @tool(llm_description=short)
    async def set_volume() -> dict:
        """The long text for engineers."""
        return {}

    registry = _registry(set_volume)
    if override is not None:
        registry.apply_prompt_overrides({"set_volume": override, "gone": "Stale."})
    built = registry.get("set_volume")
    default = short or "The long text for engineers."
    custom = override == "My own prompt."
    assert built.description == "The long text for engineers."
    assert (built.default_model_facing_description(), built.prompt_customized()) == (default, custom)
    shown = override if custom else default
    assert (built.model_facing_description(), registry.function_declarations()[0]["description"],
            registry.openai_tools()[0]["description"]) == (shown,) * 3


def test_the_shipped_tools_keep_their_enum_and_their_short_text():
    play_music = _registry(*make_spotify_tools(None, None, "JTS")).get("spotify_play")
    assert play_music.parameters["properties"]["kind"]["enum"] == ["auto", "artist", "track", "album", "playlist"]
    weather = _registry(make_weather_tools(None)[0])
    built = weather.get("get_weather")
    assert built.description != built.model_facing_description()
    assert weather.openai_tools()[0]["description"] == built.model_facing_description()
