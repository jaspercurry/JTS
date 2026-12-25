# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""CamillaDSP graph text to data, with libyaml where the wheel carries it.

The pure-Python loader is most of the cost of compiling and proving a graph on
a Pi. ``yaml.YAMLError`` stays the parent of both loaders' errors. Stored graph
text is dumped with ``yaml.safe_dump``, whose bytes name the config.
"""

from __future__ import annotations

from typing import Any

import yaml

try:
    from yaml import CSafeLoader as _Loader
    from yaml import CSafeDumper as _Dumper
except ImportError:  # pragma: no cover - depends on the installed wheel
    from yaml import SafeLoader as _Loader  # type: ignore[assignment]
    from yaml import SafeDumper as _Dumper  # type: ignore[assignment]


def load_graph_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_Loader)


def dump_graph_yaml(graph: Any) -> str:
    return str(yaml.dump(graph, Dumper=_Dumper, sort_keys=False))
