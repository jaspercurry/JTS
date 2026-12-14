# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from email.message import Message

import pytest

from jasper.net import http_security
from jasper.device_probe.usb_network import derive_plan


USB_PLAN = derive_plan("10000000abcdef01")


def _headers(**values: str) -> Message:
    msg = Message()
    for key, value in values.items():
        msg[key.replace("_", "-")] = value
    return msg


def test_normalize_host_strips_ports_and_brackets():
    assert http_security.normalize_host("jts.local:8780") == "jts.local"
    assert http_security.normalize_host("[::1]:8780") == "::1"
    assert http_security.normalize_host("speaker.local.") == "speaker.local"


@pytest.fixture
def local_names(monkeypatch):
    monkeypatch.setenv("JASPER_HOSTNAME", "speaker.local")
    monkeypatch.setenv("JASPER_MANAGEMENT_ALLOWED_HOSTS", "musicbox.lan")
    monkeypatch.setattr(http_security.socket, "gethostname", lambda: "jts")


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("192.168.1.23:8780", True),
        ("10.1.2.3", True),
        ("localhost:8780", True),
        ("speaker.local:8780", True),
        ("speaker:8780", True),
        ("musicbox.lan:8780", True),
        # The USB management fallback and pre-DHCP link-local addresses.
        (USB_PLAN.device_address, True),
        (f"{USB_PLAN.device_address}:8780", True),
        ("10.12.194.1", True),
        ("169.254.12.34", True),
        # RFC 6762 collision rename of THIS machine's hostname.
        ("jts-2.local", True),
        ("jts-2", True),
        ("jts-12.local:8780", True),
        ("evil.example:8780", False),
        ("evil.example", False),
        ("11.12.194.1", False),
        ("0.0.0.0:8780", False),
        ("other-2.local", False),
        ("jts-evil.local", False),
        ("jts-2.evil.example", False),
        ("jts-.local", False),
        ("jts2.local", False),
    ],
)
def test_management_read_host_verdict(local_names, host, allowed):
    expected = (True, "ok") if allowed else (False, "host_not_allowed")
    assert http_security.management_read_allowed({"host": host}) == expected


def test_management_read_rejects_cross_site_fetch_metadata():
    ok, reason = http_security.management_read_allowed({
        "Host": "192.168.1.23:8780",
        "Sec-Fetch-Site": "cross-site",
    })
    assert (ok, reason) == (False, "cross_site_request")


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        pytest.param(
            _headers(Host="192.168.1.23:8780"), (True, "ok"),
            id="allows_missing_origin_for_non_browser_clients",
        ),
        pytest.param(
            _headers(Host="jts.local", Origin="http://jts.local"), (True, "ok"),
            id="allows_same_host_page_through_nginx",
        ),
        pytest.param(
            _headers(Host="jts.local", Origin="https://jts.local"), (True, "ok"),
            id="https_origin_matches_portless_host_on_default_port",
        ),
        pytest.param(
            _headers(Host="jts.local:8770", Origin="http://jts.local:8770"), (True, "ok"),
            id="allows_direct_same_port_access",
        ),
        pytest.param(
            _headers(Host="192.168.1.23:8780", Origin="http://192.168.1.23:8780"),
            (True, "ok"),
            id="allows_ip_address_host_same_port",
        ),
        pytest.param(
            _headers(Host="jts.local:8780", Origin="http://jts.local:1780"),
            (False, "origin_host_mismatch"),
            id="rejects_same_host_other_port",
        ),
        pytest.param(
            _headers(Host="jts.local:8780", Origin="http://jts.local"),
            (False, "origin_host_mismatch"),
            id="rejects_default_port_page_against_explicit_port",
        ),
        pytest.param(
            _headers(Host="jts.local", Origin="http://jts.local:1780"),
            (False, "origin_host_mismatch"),
            id="rejects_non_default_origin_port_through_nginx",
        ),
        pytest.param(
            _headers(Host="127.0.0.1:8780", Origin="http://localhost:8780"), (True, "ok"),
            id="allows_loopback_name_ip_pair",
        ),
        pytest.param(
            _headers(Host="192.168.1.23:8780", Origin="https://evil.example"),
            (False, "origin_not_allowed"),
            id="rejects_cross_site_origin",
        ),
        pytest.param(
            _headers(Host="jts.local:8780", Origin="null"),
            (False, "origin_not_allowed"),
            id="rejects_null_origin",
        ),
        pytest.param(
            _headers(Host="evil.example:8780", Origin="http://evil.example:8780"),
            (False, "host_not_allowed"),
            id="rejects_dns_rebinding_host_even_if_origin_matches",
        ),
        pytest.param(
            {"Host": "192.168.1.23:8780", "Sec-Fetch-Site": "cross-site"},
            (False, "cross_site_request"),
            id="rejects_cross_site_fetch_metadata_without_origin",
        ),
        pytest.param(
            _headers(Host="192.168.1.23:8780", Origin="http://jts.local"),
            (False, "origin_host_mismatch"),
            id="rejects_origin_host_mismatch_between_local_aliases",
        ),
        pytest.param(
            {"host": "evil.example:8780", "origin": "http://evil.example:8780"},
            (False, "host_not_allowed"),
            id="case_folds_header_keys",
        ),
    ],
)
def test_mutating_request(headers, expected):
    assert http_security.mutating_request_allowed(headers) == expected


def test_extra_hosts_callable_runs_only_when_the_static_rules_miss(monkeypatch):
    """``extra_hosts`` is a callable so a statically-allowed Host never
    pays its lookup (identity_state's binding stats identity.env)."""
    calls: list[int] = []

    def extra() -> frozenset[str]:
        calls.append(1)
        return frozenset({"kitchen-2.local"})

    monkeypatch.setattr(http_security.socket, "gethostname", lambda: "unrelated")
    assert http_security.management_read_allowed(
        {"Host": "kitchen-2.local"}, extra_hosts=extra,
    ) == (True, "ok")
    assert http_security.management_read_allowed(
        {"Host": "evil.example"}, extra_hosts=extra,
    ) == (False, "host_not_allowed")
    calls.clear()
    assert http_security.management_read_allowed(
        {"Host": "localhost"}, extra_hosts=extra,
    ) == (True, "ok")
    assert calls == []
