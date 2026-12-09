# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Cross-language pins for the route-health counters a measurement take reads.
"""
from __future__ import annotations

import json
from pathlib import Path

from jasper.platform.route_health import (
    TAKE_FAULT_COUNTER_PATHS,
    TAKE_FAULT_COUNTER_SUFFIXES,
)

_REPO = Path(__file__).resolve().parents[1]
_FANIN_STATE_RS = _REPO / "rust" / "jasper-fanin" / "src" / "state.rs"
_OUTPUTD_SNAPSHOT_RS = _REPO / "rust" / "jasper-outputd" / "src" / "snapshot.rs"

# The route-health surfaces and the Rust source that serializes each.
_SURFACE_SOURCES = {
    "fanin": _FANIN_STATE_RS,
    "outputd": _OUTPUTD_SNAPSHOT_RS,
}


def _rust_status_emits_leaf(source: str, leaf: str) -> bool:
    """True iff `source` emits `leaf` as a JSON key.
    """

    return f'\\"{leaf}\\":' in source or f'"{leaf}"' in source


def test_take_fault_counter_names_exist_in_rust_status_json():
    snapshots = (_REPO / "tests/fixtures/outputd-snapshots.jsonl").read_text().splitlines()
    for snapshot in snapshots:
        content = json.loads(snapshot)["content"]
        assert not {"xrun_count", "xrun_rate_per_hour", "last_xrun_age_ms"} & content.keys()
    sources = {name: path.read_text(encoding="utf-8") for name, path in _SURFACE_SOURCES.items()}
    for path in TAKE_FAULT_COUNTER_PATHS:
        surface = path[0]
        assert surface in sources, (
            f"health-counter path {path!r} names an unknown surface {surface!r}; "
            f"add its Rust source to _SURFACE_SOURCES to cross-check it"
        )
        leaf = path[-1]
        assert _rust_status_emits_leaf(sources[surface], leaf), (
            f"health counter {leaf!r} (path {path!r}) is no longer emitted "
            f"by {surface}'s status serializer. Update both sides together."
        )


def test_take_fault_counter_suffixes_exist_in_fanin_status_json():
    # Per-lane fan-in counters are matched by dotted-path SUFFIX because the
    # lane index is not stable.
    fanin_src = _FANIN_STATE_RS.read_text(encoding="utf-8")
    for suffix in TAKE_FAULT_COUNTER_SUFFIXES:
        assert suffix[:2] == ("fanin", "inputs"), (
            f"unexpected suffix shape {suffix!r}; the fan-in cross-check only "
            "validates fanin.inputs.* per-lane counters"
        )
        leaf = suffix[-1]
        assert _rust_status_emits_leaf(fanin_src, leaf), (
            f"per-lane health counter {leaf!r} (suffix {suffix!r}) is no longer "
            "emitted by jasper-fanin's state.rs status serializer. "
            "Update both sides together."
        )
