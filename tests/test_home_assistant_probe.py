# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import httpx

from jasper.tools.home_assistant_client import HAClient, probe_status


# ---- probe_status (async) ---------------------------------------------------

def _mock_client(handler):
    """Return an httpx.AsyncClient backed by MockTransport with the
    auth header set, mirroring HAClient._client() output. Returned
    client is passed via monkeypatch into a captured HAClient instance."""
    transport = httpx.MockTransport(handler)
    return httpx.AsyncClient(
        transport=transport,
        headers={"Authorization": "Bearer test"},
    )


async def test_probe_status_returns_unconfigured_when_url_missing():
    result = await probe_status("", "any-token")
    assert result == {
        "configured": False, "connected": False, "url": "",
        "instance_name": None, "version": None, "error": None,
    }


async def test_probe_status_returns_unconfigured_when_token_missing():
    result = await probe_status("http://homeassistant.local:8123", "")
    assert result["configured"] is False
    assert result["connected"] is False


async def test_probe_status_connected_returns_instance_metadata(monkeypatch):
    """Healthy HA: GET /api/ returns API running, GET /api/config returns
    location_name + version."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requested.append(path)
        if path == "/api/":
            return httpx.Response(200, json={"message": "API running."})
        if path == "/api/config":
            return httpx.Response(200, json={
                "location_name": "Home",
                "version": "2026.5.1",
            })
        return httpx.Response(404)

    # Patch HAClient._client to return the mocked client.

    async def fake_client(self):
        if self._http is None:
            self._http = _mock_client(handler)
        return self._http
    monkeypatch.setattr(HAClient, "_client", fake_client)

    result = await probe_status("http://homeassistant.local:8123", "test")

    assert result["configured"] is True
    assert result["connected"] is True
    assert result["url"] == "http://homeassistant.local:8123"
    assert result["instance_name"] == "Home"
    assert result["version"] == "2026.5.1"
    assert result["error"] is None
    # Both endpoints exercised in order.
    assert requested == ["/api/", "/api/config"]


async def test_probe_status_unreachable_returns_error(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("Connection refused")

    async def fake_client(self):
        if self._http is None:
            self._http = _mock_client(handler)
        return self._http
    monkeypatch.setattr(HAClient, "_client", fake_client)

    result = await probe_status("http://homeassistant.local:8123", "test")

    assert result["configured"] is True
    assert result["connected"] is False
    assert result["instance_name"] is None
    assert result["error"] and "Couldn't reach" in result["error"]


async def test_probe_status_401_marks_not_connected(monkeypatch):
    def handler(request):
        return httpx.Response(401, text="Unauthorized")

    async def fake_client(self):
        if self._http is None:
            self._http = _mock_client(handler)
        return self._http
    monkeypatch.setattr(HAClient, "_client", fake_client)

    result = await probe_status("http://homeassistant.local:8123", "bad")
    assert result["configured"] is True
    assert result["connected"] is False
    # Token error is surfaced through the generic "couldn't reach" copy —
    # probe_status doesn't differentiate auth from network at the UI
    # layer (that's the wizard's job). The error string just needs to
    # exist.
    assert result["error"]


async def test_probe_status_falls_back_when_config_endpoint_fails(monkeypatch):
    """GET /api/ OK but /api/config returns 500 — still report connected,
    just without the enriched name/version."""
    def handler(request):
        if request.url.path == "/api/":
            return httpx.Response(200, json={"message": "API running."})
        return httpx.Response(500)

    async def fake_client(self):
        if self._http is None:
            self._http = _mock_client(handler)
        return self._http
    monkeypatch.setattr(HAClient, "_client", fake_client)

    result = await probe_status("http://homeassistant.local:8123", "test")
    assert result["connected"] is True
    # Defaults when /api/config didn't give us anything.
    assert result["instance_name"] == "Home Assistant"
    assert result["version"] is None
