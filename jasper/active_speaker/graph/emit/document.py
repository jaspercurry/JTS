# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Mapping

import yaml

from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError
from jasper.camilla.graph_yaml import load_graph_yaml
from jasper.platform.atomic_io import atomic_write_text

logger = logging.getLogger(__name__)


def _graph_document(header: str, *, devices: str, filters: str, mixers: str, pipeline: str) -> str:
    return f"""---
{header}

{devices}

filters:
{filters}

mixers:
{mixers}

pipeline:
{pipeline}
"""


def _read_graph(text: str) -> Any:
    """An emitted config as CamillaDSP reads it; the emit gates judge this, never the emitter's own parts."""
    try:
        return load_graph_yaml(text)
    except yaml.YAMLError as exc:
        raise ActiveSpeakerConfigError(f"emitted active-speaker config did not parse as YAML: {exc}") from exc


def _reserialize_keeping_header(text: str, payload: Mapping[str, Any]) -> str:
    """``payload`` re-serialised under ``text``'s own comment header, which carries the source marker every graph door
    reads.
    """
    header = "\n".join(line for line in text.splitlines() if line.startswith("#"))
    return header + "\n" + yaml.safe_dump(dict(payload), sort_keys=False)


def _write_graph(out_path: str | Path, text: str) -> None:
    out_path = Path(out_path)
    if not out_path.parent.exists():
        raise FileNotFoundError(f"parent directory does not exist: {out_path.parent}")
    # Group-readable: root-owned CamillaDSP helpers and the non-root jasper-web both read these.
    atomic_write_text(out_path, text, mode=0o640)
