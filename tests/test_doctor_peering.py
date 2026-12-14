# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the jasper-doctor peering domain."""
from __future__ import annotations

import pytest

from jasper.cli.doctor import peering

_TWO_SIBLINGS = (
    "+ eth0 IPv4 JTSpeer_alice _jasper-peer._udp local\n"
    "= eth0 IPv4 JTSpeer_alice _jasper-peer._udp local\n"
    "  hostname = [alice.local]\n"
    '  txt = ["peer_id=alice-uuid" "room=kitchen" "primary=1" "proto=1"]\n'
    "+ eth0 IPv4 JTSpeer_bob _jasper-peer._udp local\n"
    "= eth0 IPv4 JTSpeer_bob _jasper-peer._udp local\n"
    "  hostname = [bob.local]\n"
    '  txt = ["peer_id=bob-uuid" "room=bedroom" "primary=0" "proto=1"]\n'
)


@pytest.mark.parametrize(
    "file_text, state, file_status",
    [
        (None, "off", "missing"),
        ("JASPER_PEERING=off\n", "off", "loaded"),
        ("JASPER_PEERING=banana\n", "off", "loaded"),
        ("JASPER_PEERING=on\n", "on", None),
        ("DIR", "unknown", "unreadable"),
    ],
    ids=["missing", "off", "unknown-value", "on", "unreadable"],
)
def test_peering_gate_says_off_only_on_positive_evidence(
    monkeypatch, tmp_path, file_text, state, file_status,
):
    monkeypatch.delenv("JASPER_PEERING", raising=False)
    env = tmp_path / "peering.env"
    if file_text == "DIR":
        env.mkdir()
    elif file_text is not None:
        env.write_text(file_text)
    monkeypatch.setattr(peering, "PEERING_ENV_FILE", str(env))
    verdict = peering.peering_gate()
    assert verdict.state == state
    if file_status is not None:
        assert verdict.evidence["gate"] == "peering"
        assert verdict.evidence["file_status"] == file_status


@pytest.mark.parametrize(
    "output, local_peer_id, reason",
    [
        ("+ eth0 IPv4 SomeOtherService _foo._tcp local\n", None, peering.REASON_DISCOVERY_NO_SIBLINGS),
        # Two advertised peers, one of them us — self is excluded.
        (_TWO_SIBLINGS, "alice-uuid", peering.REASON_DISCOVERY_SIBLINGS_VISIBLE),
        ('txt = ["peer_id=alice-uuid"]', "alice-uuid", peering.REASON_DISCOVERY_NO_SIBLINGS),
    ],
    ids=["no-peers", "one-sibling", "self-only"],
)
def test_check_peering_discovery_finds_siblings_excluding_self(
    monkeypatch, output, local_peer_id, reason
):
    monkeypatch.setattr("shutil.which", lambda p: "/usr/bin/avahi-browse")
    monkeypatch.setattr(
        "jasper.cli.doctor.peering.run",
        lambda *a, **kw: type("P", (), {"returncode": 0, "stdout": output})(),
    )
    if local_peer_id is not None:
        monkeypatch.setattr(
            "jasper.cli.doctor.peering._local_peer_id", lambda: local_peer_id
        )

    r = peering.check_peering_discovery()

    assert r.status == "ok"
    assert r.reason == reason


def test_check_peering_discovery_warns_without_avahi_browse(monkeypatch):
    """avahi-browse is an optional dep — unverifiable, not broken."""
    monkeypatch.setattr("shutil.which", lambda p: None)

    r = peering.check_peering_discovery()

    assert r.status == "warn"
    assert r.reason == peering.REASON_DISCOVERY_TOOL_MISSING


def test_check_peering_discovery_warns_on_browse_failure(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda p: "/usr/bin/avahi-browse")
    monkeypatch.setattr(
        "jasper.cli.doctor.peering.run",
        lambda *a, **kw: type("P", (), {"returncode": 1, "stdout": ""})(),
    )

    r = peering.check_peering_discovery()

    assert r.status == "warn"
    assert r.reason == peering.REASON_DISCOVERY_BROWSE_FAILED
