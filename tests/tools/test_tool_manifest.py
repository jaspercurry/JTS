# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Slice 3 — the derived manifest is no-loss over every shipped tool.

`Tool.to_manifest_entry()` builds a stable,
provider-neutral record straight from existing Tool fields. This pins:
field-by-field equality with the source Tool, deterministic `providers`
ordering (frozenset has none), and that the manifest is in registration
order. Pure-additive — it must not change dispatch or the provider
serializers.
"""
from __future__ import annotations

from jasper.tools.registry import MANIFEST_SCHEMA_VERSION, ToolRegistry
from tests._tool_pack_contract import full_registry, manifest_by_name

SELECTED_LLM_DESCRIPTION_TOOLS = {
    "get_current_time",
    "get_weather",
    "get_subway_arrivals",
    "get_bus_arrivals",
    "get_citibike_status",
    "get_travel_routes",
    "spotify_play",
    "home_assistant",
    "flag_recent_issue",
}


def _full_registry() -> ToolRegistry:
    return full_registry()


def test_each_registered_tool_has_matching_manifest_name():
    reg = _full_registry()
    manifest = list(manifest_by_name(reg).values())
    assert len(manifest) == len(reg.tools) == 30
    assert [e["name"] for e in manifest] == list(reg.tools.keys())


def test_manifest_entries_are_no_loss():
    reg = _full_registry()
    by_name = manifest_by_name(reg)

    for name, t in reg.tools.items():
        entry = by_name[name]
        assert entry["schema_version"] == MANIFEST_SCHEMA_VERSION
        assert entry["name"] == t.name
        assert entry["description"] == t.model_facing_description()
        assert entry["input_schema"] == t.parameters
        expected_providers = sorted(t.providers) if t.providers else None
        assert entry["compatibility"]["providers"] == expected_providers
        assert entry["timeout"] == t.timeout
        assert entry["labels"] == list(t.definition.labels)
        assert entry["risk_flags"] == {
            "untrusted_output": t.definition.untrusted_output,
            "consequential": t.definition.consequential,
        }


def test_no_tool_enum_declares_empty_string():
    """Gemini's Live API closes the connection (error 1007) if any
    function_declarations[...].parameters.properties[...].enum contains "".
    Optional fields must be expressed by omitting them (not required), never
    by an empty-string enum member."""
    for entry in manifest_by_name(_full_registry()).values():
        for prop_name, prop_schema in entry["input_schema"].get(
            "properties", {},
        ).items():
            enum = prop_schema.get("enum")
            if enum is not None:
                assert "" not in enum, f"{entry['name']}.{prop_name}"


def test_manifest_uses_short_model_descriptions_for_selected_real_tools():
    reg = _full_registry()
    by_name = manifest_by_name(reg)

    for name in SELECTED_LLM_DESCRIPTION_TOOLS:
        t = reg.get(name)
        assert t is not None
        assert t.description != t.model_facing_description()
        assert by_name[name]["description"] == t.model_facing_description()
        assert by_name[name]["description"] != t.description


def test_manifest_providers_are_sorted_deterministically():
    """frozenset has no stable order; the manifest must sort providers so
    two runs produce identical output."""
    from jasper.tools.registry import tool

    @tool(providers={"openai", "grok", "gemini"})
    def restricted() -> dict:
        """A provider-scoped tool."""
        return {}

    reg = ToolRegistry()
    reg.register(restricted)
    entry = next(iter(reg.tools.values())).to_manifest_entry()
    assert entry["compatibility"]["providers"] == ["gemini", "grok", "openai"]


def test_manifest_providers_none_for_universal_tool():
    from jasper.tools.registry import tool

    @tool()
    def universal() -> dict:
        """Visible to every provider."""
        return {}

    reg = ToolRegistry()
    reg.register(universal)
    entry = next(iter(reg.tools.values())).to_manifest_entry()
    assert entry["compatibility"]["providers"] is None


def test_transit_tools_carry_city_and_mode_labels():
    """The transit city is a label on the tool — the catalog will filter/sort on these. Declared order is preserved.
    See docs/extensibility.md."""
    by_name = manifest_by_name(_full_registry())
    assert by_name["get_subway_arrivals"]["labels"] == ["transit", "nyc", "subway"]
    assert by_name["get_bus_arrivals"]["labels"] == ["transit", "nyc", "bus"]
    assert by_name["get_citibike_status"]["labels"] == ["transit", "nyc", "bikeshare"]


def test_travel_routes_tool_carries_travel_labels():
    by_name = manifest_by_name(_full_registry())
    assert by_name["get_travel_routes"]["labels"] == [
        "travel", "directions", "transit", "google-routes",
    ]


def test_unlabeled_tool_emits_empty_labels():
    from jasper.tools.registry import tool

    @tool()
    def plain() -> dict:
        """A tool with no catalog labels."""
        return {}

    reg = ToolRegistry()
    reg.register(plain)
    assert next(iter(reg.tools.values())).to_manifest_entry()["labels"] == []
