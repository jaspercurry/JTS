# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper.net.avahi_service: what only the shared renderer can show.

Escaping, the stray-placeholder guard and the fail-soft paths are pinned
through ``render_control_advert`` in test_control_advert.py.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from jasper.net import avahi_service
from jasper.net.avahi_service import RenderResult


_TEMPLATE = """<?xml version="1.0" standalone='no'?>
<service-group>
  <service>
    <type>_jasper-test._tcp</type>
    <txt-record>name=__SPEAKER_NAME__</txt-record>
  </service>
</service-group>
"""


@pytest.fixture
def template(tmp_path) -> Path:
    p = tmp_path / "template.service"
    p.write_text(_TEMPLATE)
    return p


def test_render_service_writes_mode_0644(template, tmp_path):
    out = tmp_path / "rendered.service"
    avahi_service.render_service(str(template), str(out), {"__SPEAKER_NAME__": "x"})
    assert (out.stat().st_mode & 0o777) == 0o644


def test_render_writes_only_when_the_bytes_change(template, tmp_path, monkeypatch):
    """Counted at the canonical writer, so the guard is exact rather than
    mtime-precision-dependent."""
    out = tmp_path / "rendered.service"
    writes = {"n": 0}
    real_write = avahi_service.atomic_write_text

    def _counting_write(path, text, **kwargs):
        writes["n"] += 1
        return real_write(path, text, **kwargs)

    monkeypatch.setattr(avahi_service, "atomic_write_text", _counting_write)

    def render(name: str) -> RenderResult:
        return avahi_service.render_service(
            str(template), str(out), {"__SPEAKER_NAME__": name},
        )

    assert render("Stable") is RenderResult.WROTE
    assert render("Stable") is RenderResult.UNCHANGED
    assert writes["n"] == 1
    assert render("Second") is RenderResult.WROTE
    assert writes["n"] == 2
    assert "name=Second" in out.read_text()


def test_escape_false_passes_value_through_verbatim(tmp_path):
    tmpl = tmp_path / "t.service"
    tmpl.write_text("<r>__VAL__</r>\n")
    out = tmp_path / "out.service"
    res = avahi_service.render_service(
        str(tmpl), str(out), {"__VAL__": "a&b"}, escape=False,
    )
    assert res is RenderResult.WROTE
    assert out.read_text() == "<r>a&b</r>\n"
