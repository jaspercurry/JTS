# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A section's prescription contract, short: what ``jts-tune schema <section>`` answers (ADR-0460 §3)."""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from typing import Any

from jasper.active_speaker.crossover_v2.driver_prescription import GAIN_BELOW_PROTECTION_FLOOR
from jasper.active_speaker.crossover_v2.prescription_contract import ADVISORY_CODES_KEY, ADVISORY_THRESHOLDS_KEY
from jasper.active_speaker.measurement_programs import PRESCRIPTION_SECTIONS

#: What the judge adds to an authored section, so a document leaves it out.
_ENVELOPE = {section.name: section.envelope for section in PRESCRIPTION_SECTIONS}

#: The keys of a section's contract its short form keeps, beside its fields and example.
_SHORT_KEYS = ("status", "reason", "missing_evidence", "filters_are_a_total", "bounds", ADVISORY_THRESHOLDS_KEY, ADVISORY_CODES_KEY)

_LIMITS = (("exclusiveMinimum", ">"), ("minimum", ">="), ("exclusiveMaximum", "<"), ("maximum", "<="), ("multipleOf", "x"))


class _Missing(Exception):
    """A required part of the example the contract does not give; its text says which."""


def is_available(contract: Mapping[str, Any]) -> bool:
    return contract.get("status", "available") == "available"


def section_line(contract: Mapping[str, Any]) -> str:
    """``available``, else ``unavailable (<reason>)``."""
    status = str(contract.get("status", "available"))
    return status + (f" ({contract['reason']})" if contract.get("reason") else "")


def _rounded(value: Any) -> Any:
    """``value`` with each float to 4 significant digits; the full contract keeps them whole."""
    if isinstance(value, float):
        return float(f"{value:.4g}")
    if isinstance(value, Mapping):
        return {key: _rounded(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_rounded(item) for item in value]
    return value


def _field(schema: Any) -> Any:
    """One JSON-schema node, short: an object as its fields (an optional one ends in ``?``), a list as
    ``[item]``, ``=value`` for a constant, ``a|b`` for a choice, else its type and limits."""
    if not isinstance(schema, Mapping):
        return schema
    if "const" in schema:
        return f"={schema['const']}"
    if "enum" in schema:
        return "|".join(map(str, schema["enum"]))
    if "oneOf" in schema:
        return {"oneOf": [_field(one) for one in schema["oneOf"]]}
    extra = schema.get("additionalProperties")
    if "properties" in schema or isinstance(extra, Mapping):
        required = set(schema.get("required", ()))
        fields = {name + ("" if name in required else "?"): _field(one) for name, one in schema.get("properties", {}).items()}
        return {**fields, **({"*": _field(extra)} if isinstance(extra, Mapping) else {}),
                **({"allOf": schema["allOf"]} if "allOf" in schema else {})}
    if "items" in schema:
        limits = "".join(f" {op}{schema[key]}" for key, op in (("minItems", ">="), ("maxItems", "<=")) if key in schema)
        return [_field(schema["items"]), *([f"items{limits}"] if limits else [])]
    kind = schema.get("type", "any")
    text = ("|".join(kind) if isinstance(kind, list) else kind) + "".join(
        f" {op}{schema[key]:g}" for key, op in _LIMITS if key in schema)
    if "default" in schema:
        text += f" default {schema['default']}"
    return text + (f": {schema['description']}" if "description" in schema else "")


def _hoisted(tree: Any) -> tuple[Any, dict[str, Any]]:
    """``tree`` with each repeated part written once, under ``#n`` in the second value."""
    def key(value: Any) -> str:
        return json.dumps(value, sort_keys=True)

    seen: Counter[str] = Counter()

    def count(value: Any) -> None:
        if isinstance(value, (dict, list)):
            seen[key(value)] += 1
            for item in value.values() if isinstance(value, dict) else value:
                count(item)

    count(tree)
    parts: dict[str, Any] = {}

    def put(value: Any, around: int = 1, top: bool = False) -> Any:
        if not isinstance(value, (dict, list)):
            return value
        text = key(value)
        # A part repeats only where it appears more often than what holds it.
        if not top and seen[text] > around and len(text) > 40:
            if text not in parts:
                parts[text] = None
                parts[text] = put(value, seen[text], top=True)
            return f"#{list(parts).index(text) + 1}"
        if isinstance(value, dict):
            return {name: put(item, around) for name, item in value.items()}
        return [put(item, around) for item in value]

    return put(tree, top=True), {f"#{index}": part for index, part in enumerate(parts.values(), 1)}


def _range(limits: Mapping[str, Any], name: str) -> tuple[Any, Any] | None:
    """The ``[low, high]`` the contract names for number ``name``: a pair under its own name (``null``: no end), else
    ``max_<stem>_magnitude_<unit>`` either side of zero, else ``<stem>_floor_<unit>`` to ``<stem>_ceiling_<unit>``
    (``fc_hz`` reads ``fc_floor_hz`` and ``fc_ceiling_hz``)."""
    pair = limits.get(name)
    if isinstance(pair, list) and len(pair) == 2:
        return pair[0], pair[1]
    stem, _, unit = name.rpartition("_")
    if not stem:
        return None
    if (magnitude := limits.get(f"max_{stem}_magnitude_{unit}")) is not None:
        return -magnitude, magnitude
    lo, hi = limits.get(f"{stem}_floor_{unit}"), limits.get(f"{stem}_ceiling_{unit}")
    return (lo, hi) if lo is not None and hi is not None else None


def _example(schema: Mapping[str, Any], limits: Mapping[str, Any], name: str = "") -> Any:
    """A minimal instance of ``schema``: its required fields, each at the base's value (``base``), its default, its
    constant, the middle of its choices or its range (each end the contract names, see :func:`_range`, else the
    schema's), else its one inclusive limit, or empty.
    A required number with no range, or a map whose keys only the round can name, raises :class:`_Missing`:
    an example never holds a value the contract does not give."""
    if name in (limits.get("base") or {}):
        return limits["base"][name]
    if "default" in schema:
        return schema["default"]
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][len(schema["enum"]) // 2]
    if "oneOf" in schema:
        return _example(schema["oneOf"][0], limits, name)
    if "properties" in schema:
        # A field bounded above by a sibling (``<field>_exclusive_upper_field``) takes the middle below it.
        example: dict[str, Any] = {}
        required = schema.get("required", ())
        for key in sorted(required, key=lambda key: f"{key}_exclusive_upper_field" in limits):
            scope = {**limits, **nested} if isinstance(nested := limits.get(key), Mapping) else limits
            if (upper := limits.get(f"{key}_exclusive_upper_field")) in example:
                scope = {**scope, key: [None, example[upper]]}
            example[key] = _example(schema["properties"][key], scope, key)
        return {key: example[key] for key in required}
    if isinstance(extra := schema.get("additionalProperties"), Mapping):
        keys = limits.get(name)
        if not (isinstance(keys, list) and keys):
            raise _Missing(f"this round's bounds name no {name}")
        return {key: _example(extra, limits, key) for key in keys}
    kinds = schema.get("type")
    kinds = kinds if isinstance(kinds, list) else [kinds]
    if "null" in kinds:
        return None
    if "array" in kinds:
        count = schema.get("minItems", 0)
        return [_example(schema["items"], limits, name)] * count if count else []
    if "number" in kinds or "integer" in kinds:
        named = _range(limits, name) or (None, None)
        lo = named[0] if named[0] is not None else schema.get("minimum", schema.get("exclusiveMinimum"))
        hi = named[1] if named[1] is not None else schema.get("maximum", schema.get("exclusiveMaximum"))
        span = (lo, hi) if lo is not None and hi is not None else None
        edge = schema.get("minimum", schema.get("maximum"))
        if span is None and edge is None:
            raise _Missing(f"this round's contract gives no range for {name}")
        value = (span[0] + span[1]) / 2 if span is not None else edge
        return int(value) if "integer" in kinds else value
    return {"boolean": False, "string": "", "object": {}}.get(kinds[0])


def _floor_limit(bound: Mapping[str, Any]) -> dict[str, Any]:
    """The protection-floor bound as fields; its rule and cuts lines stay in ``--detail`` (ADR-0462)."""
    return {"refuses": GAIN_BELOW_PROTECTION_FLOOR, "floors_hz": bound["floors_hz"], "max_gain_db": bound["max_gain_db"],
            "margin_octaves": bound["margin_octaves"], "cuts_count": False}


def short_section(section: str, contract: Mapping[str, Any]) -> dict[str, Any]:
    """Section ``section``'s contract, short: what refuses and what only advises, its fields and a starting
    example. An unavailable section keeps only why: its status, reason and detail. The example is the
    contract's recipe when it has one; a recipe it cannot build, or a part the round's bounds do not name,
    gives no example and a line that says what is missing."""
    if not is_available(contract):
        return {key: contract[key] for key in ("status", "reason", "detail") if key in contract}
    schema, envelope = contract["schema"], _ENVELOPE[section]
    authored = {**schema, "properties": {key: value for key, value in schema["properties"].items() if key not in envelope},
                "required": [key for key in schema.get("required", ()) if key not in envelope]}
    fields, parts = _hoisted(_field(authored))
    bounds = contract.get("bounds") or {}
    short: dict[str, Any] = {key: contract[key] for key in _SHORT_KEYS
                             if key in contract and contract[key] not in bounds.values()}
    if "boost_gain_below_protection_floor" in short.get("bounds", {}):
        short["bounds"] = {**short["bounds"], "boost_gain_below_protection_floor":
                           _floor_limit(short["bounds"]["boost_gain_below_protection_floor"])}
    if "shared_headroom" in contract:
        # The bass boost is not charged against program headroom; its receipt carries its own reserve.
        short["program_headroom"] = {"charged": "bass_extension" in contract["shared_headroom"]["charged_layers"],
                                     "receipt_field": "bass_reserve_db"}
    short.update(fields=fields, **({"parts": parts} if parts else {}))
    recipe = contract.get("recipe")
    if isinstance(recipe, Mapping) and is_available(recipe):
        # Whole, not rounded: the recipe is a document the door already reads.
        return {**_rounded(short), "example": recipe}
    if isinstance(recipe, Mapping):
        short["recipe"] = {key: recipe[key] for key in ("status", "reason") if key in recipe}
        short["no_example"] = f"the recipe is {section_line(recipe)}"
    else:
        try:
            short["example"] = _example(authored, {**(contract.get(ADVISORY_THRESHOLDS_KEY) or {}), **bounds})
        except _Missing as missing:
            short["no_example"] = str(missing)
    return _rounded(short)
