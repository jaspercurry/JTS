# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.dom import minidom

import pytest

from jasper.net import avahi_service
from jasper.identity import control_advert as ca
from tests._log_events import event_records

_REPO = Path(__file__).resolve().parent.parent
_TEMPLATE_SRC = _REPO / "deploy" / "avahi" / "jasper-control.service.template"
_STATIC_SRC = _REPO / "deploy" / "avahi" / "jasper-control.service"

# Every XML metacharacter at once. One unescaped character makes Avahi
# reject the whole service-group and room discovery goes offline.
HOSTILE = 'A & <b> "x" \''


@pytest.fixture
def template(tmp_path) -> Path:
    p = tmp_path / "jasper-control.service.template"
    p.write_text(_TEMPLATE_SRC.read_text())
    return p


def _typed_room(monkeypatch, room: str) -> None:
    monkeypatch.setattr(
        ca.speaker_name, "read_state", lambda: ca.speaker_name.SpeakerNameState("JTS", room),
    )


def _txt_records(xml_text: str) -> list[str]:
    # minidom does not fetch the external avahi-service.dtd.
    doc = minidom.parseString(xml_text)
    return [
        n.firstChild.data if n.firstChild else ""
        for n in doc.getElementsByTagName("txt-record")
    ]


def _service_block(xml_text: str) -> str:
    m = re.search(r"<service>.*?</service>", xml_text, re.DOTALL)
    assert m, "no <service> block found"
    return m.group(0)


def test_module_path_constants_are_pinned():
    # deploy/lib/install/discovery.sh drops the template at the first path.
    assert ca.CONTROL_AVAHI_TEMPLATE == "/etc/jasper/avahi-templates/jasper-control.service"
    assert ca.CONTROL_AVAHI_SERVICE == "/etc/avahi/services/jasper-control.service"


def test_hostile_values_yield_valid_xml_and_round_trip(template, tmp_path, monkeypatch):
    _typed_room(monkeypatch, HOSTILE)
    out = tmp_path / "rendered.service"
    ok = ca.render_control_advert(
        HOSTILE, peer_id=HOSTILE, template=str(template), out=str(out),
    )
    assert ok is True
    text = out.read_text()

    assert "<b>" not in text
    assert "&lt;b&gt;" in text
    assert "&amp;" in text
    # Both parsers raise on malformed XML.
    assert _txt_records(text) == ["name=" + HOSTILE, "room=" + HOSTILE, "peer_id=" + HOSTILE]
    root = ET.fromstring(text)
    assert root.find("./service/txt-record").text == "name=" + HOSTILE
    assert root.tag == "service-group"
    assert len(root.findall("./service")) == 1
    assert len(root.findall("./service/txt-record")) == 3


def _boom():
    raise RuntimeError("unreadable")


@pytest.mark.parametrize(
    ("name", "hostname", "runtime_name", "expected"),
    [
        pytest.param("Kitchen", None, None, "Kitchen", id="given"),
        pytest.param("", "myhost.local", None, "myhost.local", id="empty_to_hostname"),
        pytest.param("   ", "ws.local", None, "ws.local", id="blank_to_hostname"),
        pytest.param("", None, None, "jts.local", id="no_hostname_default"),
        pytest.param(None, None, lambda: "Living Room", "Living Room", id="none_reads_identity"),
        pytest.param(None, "fallback.local", _boom, "JTS", id="identity_failure_default"),
    ],
)
def test_advertised_name_is_never_empty(
    template, tmp_path, monkeypatch, name, hostname, runtime_name, expected,
):
    if hostname is None:
        monkeypatch.delenv("JASPER_HOSTNAME", raising=False)
    else:
        monkeypatch.setenv("JASPER_HOSTNAME", hostname)
    if runtime_name is not None:
        monkeypatch.setattr("jasper.identity.speaker_name.runtime_name", runtime_name)
    out = tmp_path / "rendered.service"

    ok = ca.render_control_advert(
        name, peer_id="pid-1", template=str(template), out=str(out),
    )

    assert ok is True
    text = out.read_text()
    assert _txt_records(text) == ["name=" + expected, "room=", "peer_id=pid-1"]
    assert ET.fromstring(text).find("./service/txt-record").text == "name=" + expected


@pytest.mark.parametrize("stored", ["uuid-abc-123", None], ids=["stored", "no_file"])
def test_default_peer_id_reads_identity(template, tmp_path, monkeypatch, stored):
    """Consumers address a specific speaker by peer_id; a failed read must
    not take the advert down."""
    peer_id_file = tmp_path / "peer_id"
    if stored is not None:
        peer_id_file.write_text(stored + "\n")
    monkeypatch.setattr("jasper.identity.reader.PEER_ID_FILE", str(peer_id_file))
    out = tmp_path / "rendered.service"
    ok = ca.render_control_advert("Kitchen", template=str(template), out=str(out))
    assert ok is True
    assert _txt_records(out.read_text()) == [
        "name=Kitchen", "room=", "peer_id=" + (stored or ""),
    ]


def test_rendered_service_block_matches_static_fallback(template, tmp_path):
    """discovery.sh installs the static file when the render is unavailable:
    the two must differ only by the TXT records."""
    out = tmp_path / "rendered.service"
    ca.render_control_advert(
        "Whatever", peer_id="pid-1", template=str(template), out=str(out),
    )
    rendered_block = _service_block(out.read_text())
    static_block = _service_block(_STATIC_SRC.read_text())
    stripped = re.sub(
        r"\n[ \t]*<txt-record>(?:name|room|peer_id)=.*?</txt-record>", "", rendered_block,
    )
    assert stripped == static_block
    assert "<type>_jasper-control._tcp</type>" in rendered_block
    assert "<port>8780</port>" in rendered_block
    assert rendered_block.count("<txt-record>") == static_block.count("<txt-record>") + 3


def _missing(template: Path, monkeypatch) -> None:
    template.unlink()


def _unreadable(template: Path, monkeypatch) -> None:
    real_read_text = Path.read_text

    def _read(self, *a, **k):
        if self == template:
            raise OSError("permission denied")
        return real_read_text(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", _read)


def _stray_token(template: Path, monkeypatch) -> None:
    template.write_text(template.read_text().replace(
        "</service-group>", "  <x>__UNKNOWN_TOKEN__</x>\n</service-group>",
    ))


def _write_fails(template: Path, monkeypatch) -> None:
    def _boom_write(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(avahi_service, "atomic_write_text", _boom_write)


@pytest.mark.parametrize(
    "break_it", [_missing, _unreadable, _stray_token, _write_fails],
    ids=["missing_template", "unreadable_template", "stray_placeholder", "write_failure"],
)
def test_render_failure_returns_false_and_writes_nothing(
    template, tmp_path, monkeypatch, break_it,
):
    """Fail-soft: the callers (/speaker save, install) must never see a raise,
    and Avahi must never get a half-rendered file."""
    out = tmp_path / "rendered.service"
    break_it(template, monkeypatch)
    assert ca.render_control_advert("x", template=str(template), out=str(out)) is False
    assert not out.exists()


def test_unchanged_render_logs_no_second_install_event(template, tmp_path, caplog):
    out = tmp_path / "rendered.service"
    with caplog.at_level(logging.INFO):
        ca.render_control_advert("Stable", template=str(template), out=str(out))
        assert len(event_records(caplog, "control_advert.installed")) == 1
        first = out.read_text()

        caplog.clear()
        ok = ca.render_control_advert("Stable", template=str(template), out=str(out))
    assert ok is True
    assert out.read_text() == first
    assert event_records(caplog, "control_advert.installed") == []
