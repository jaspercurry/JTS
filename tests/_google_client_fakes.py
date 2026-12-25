# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared Google client scaffolding for Calendar and Gmail tool tests."""

from __future__ import annotations

from typing import Any

import httpx

from jasper.tools import google_creds as gc
from jasper.tools.google_creds import GoogleAccount, GoogleClients, GoogleRegistry


class FakeGoogle:
    """Google's read API: one reply per URL path, and every request it got.

    A reply is a JSON payload, an HTTP status or an exception to raise. A path
    with no reply gets `{}`, as Google sends for an empty list."""

    def __init__(self, replies: dict[str, Any] | None = None) -> None:
        self.replies = replies or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.get(request.url.path, {})
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            return httpx.Response(reply)
        return httpx.Response(200, json=reply)


def make_google_clients(
    monkeypatch,
    *,
    accounts: tuple[str, ...] = ("jasper", "brittany"),
    google: Any = None,
    token: str | None = "access-token",
) -> GoogleClients:
    """Clients whose first account is default and whose refresh gives `token`."""

    async def load_credentials(account, **kwargs):
        return token

    monkeypatch.setattr(gc, "load_credentials", load_credentials)
    registry = GoogleRegistry()
    for index, name in enumerate(accounts):
        registry.add_or_update(GoogleAccount(name=name), make_default=index == 0)
    return GoogleClients(
        registry=registry,
        client_id="x",
        client_secret="y",
        transport=httpx.MockTransport(google or FakeGoogle()),
    )
