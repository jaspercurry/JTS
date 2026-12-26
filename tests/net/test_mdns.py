# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import sys
import types

import pytest

from jasper.net import mdns
from jasper.net.mdns import DiscoveredService, browse_once


# Only the part of `zeroconf` and `zeroconf.asyncio` that jasper.net.mdns._browse calls.


class _FakeInfo:
    def __init__(self, type_, name):  # noqa: ANN001
        self._type = type_
        self.name = name
        spec = _RESOLVE_MAP.get(name, {})
        self._ok = spec.get("ok", True)
        self.server = spec.get("server", "")
        self.port = spec.get("port", 0)
        self._addresses = spec.get("addresses", [])
        self.properties = spec.get("properties", {})

    async def async_request(self, zc, timeout_ms):  # noqa: ANN001
        if isinstance(self._ok, Exception):
            raise self._ok
        return self._ok

    def parsed_scoped_addresses(self):
        return list(self._addresses)


class _FakeZeroconfCore:
    pass


class _FakeAsyncZeroconf:
    def __init__(self, *a, ip_version=None, **k):  # noqa: ANN001
        self.zeroconf = _FakeZeroconfCore()
        self.closed = False

    async def async_close(self):
        self.closed = True


class _FakeAsyncServiceBrowser:
    def __init__(self, zc, types_, handlers=None):  # noqa: ANN001
        import asyncio

        loop = asyncio.get_running_loop()
        self.cancelled = False
        state_added = _FakeServiceStateChange.Added
        for h in handlers or []:
            for name in _BROWSE_NAMES:
                loop.call_soon_threadsafe(h, zc, types_[0], name, state_added)

    async def async_cancel(self):
        self.cancelled = True


class _FakeIPVersion:
    V4Only = "v4only"


class _FakeServiceStateChange:
    Added = "added"
    Updated = "updated"


_RESOLVE_MAP: dict = {}
_BROWSE_NAMES: list = []

# Seconds. The fake browser delivers names with ``loop.call_soon_threadsafe``, and a zero
# window can resume before that queue drains.
_T = 0.02


def _install_fake_zeroconf(monkeypatch, *, names, resolve):
    """``_browse`` imports zeroconf lazily, so it finds these fakes in sys.modules."""
    global _RESOLVE_MAP, _BROWSE_NAMES
    _RESOLVE_MAP = dict(resolve)
    _BROWSE_NAMES = list(names)

    zc_mod = types.ModuleType("zeroconf")
    zc_mod.IPVersion = _FakeIPVersion
    zc_mod.ServiceStateChange = _FakeServiceStateChange

    aio_mod = types.ModuleType("zeroconf.asyncio")
    aio_mod.AsyncServiceBrowser = _FakeAsyncServiceBrowser
    aio_mod.AsyncServiceInfo = _FakeInfo
    aio_mod.AsyncZeroconf = _FakeAsyncZeroconf
    zc_mod.asyncio = aio_mod

    monkeypatch.setitem(sys.modules, "zeroconf", zc_mod)
    monkeypatch.setitem(sys.modules, "zeroconf.asyncio", aio_mod)


def test_browse_once_returns_empty_when_zeroconf_import_fails(monkeypatch):
    monkeypatch.setitem(sys.modules, "zeroconf", None)  # forces ImportError
    monkeypatch.setitem(sys.modules, "zeroconf.asyncio", None)
    assert browse_once("_jasper-control._tcp.local.", timeout=0.0) == []


def test_browse_once_returns_empty_when_asyncio_run_raises(monkeypatch):
    def _boom(coro):
        # Closed, or it warns that it was never awaited.
        coro.close()
        raise RuntimeError("event loop exploded")

    monkeypatch.setattr(mdns.asyncio, "run", _boom)
    assert browse_once("_jasper-control._tcp.local.", timeout=0.0) == []


def test_browse_once_maps_fake_service_info(monkeypatch):
    _install_fake_zeroconf(
        monkeypatch,
        names=["JTS jasper-control on jts3._jasper-control._tcp.local."],
        resolve={
            "JTS jasper-control on jts3._jasper-control._tcp.local.": {
                "ok": True,
                "server": "jts3.local.",
                "port": 8780,
                "addresses": ["192.168.1.9"],
                "properties": {b"name": b"Living Room", b"room": b"bedroom"},
            },
        },
    )
    out = browse_once("_jasper-control._tcp.local.", timeout=_T)
    assert len(out) == 1
    svc = out[0]
    assert isinstance(svc, DiscoveredService)
    assert svc.name == "JTS jasper-control on jts3._jasper-control._tcp.local."
    assert svc.server == "jts3.local."
    assert svc.addresses == ("192.168.1.9",)
    assert svc.port == 8780
    assert svc.txt == {"name": "Living Room", "room": "bedroom"}


def test_browse_once_decodes_txt_bytes_with_replacement(monkeypatch):
    """Invalid bytes become U+FFFD. A bare key without "=" has the value None and decodes to ''."""
    name = "x._jasper-control._tcp.local."
    _install_fake_zeroconf(
        monkeypatch,
        names=[name],
        resolve={
            name: {
                "server": "x.local.",
                "port": 8780,
                "addresses": ["10.0.0.5"],
                "properties": {b"label": b"caf\xc3\xa9", b"bad": b"\xff", b"flag": None},
            },
        },
    )
    out = browse_once("_jasper-control._tcp.local.", timeout=_T)
    assert len(out) == 1
    txt = out[0].txt
    assert txt["label"] == "café"
    assert txt["bad"] == "�"
    assert txt["flag"] == ""


def test_browse_once_skips_unresolvable_entry_keeps_others(monkeypatch):
    raises = "raises._jasper-control._tcp.local."
    falsey = "falsey._jasper-control._tcp.local."
    good = "good._jasper-control._tcp.local."
    _install_fake_zeroconf(
        monkeypatch,
        names=[raises, falsey, good],
        resolve={
            raises: {"ok": RuntimeError("resolve boom")},
            falsey: {"ok": False},
            good: {
                "ok": True, "server": "good.local.", "port": 8780,
                "addresses": ["10.0.0.7"], "properties": {},
            },
        },
    )
    out = browse_once("_jasper-control._tcp.local.", timeout=_T)
    assert [s.server for s in out] == ["good.local."]


def test_browse_once_drops_addressless_instance(monkeypatch):
    """Every consumer needs an address."""
    no_addr = "noaddr._jasper-control._tcp.local."
    with_addr = "ok._jasper-control._tcp.local."
    _install_fake_zeroconf(
        monkeypatch,
        names=[no_addr, with_addr],
        resolve={
            no_addr: {"ok": True, "server": "noaddr.local.", "port": 8780,
                      "addresses": [], "properties": {}},
            with_addr: {"ok": True, "server": "ok.local.", "port": 8780,
                        "addresses": ["10.0.0.8"], "properties": {}},
        },
    )
    out = browse_once("_jasper-control._tcp.local.", timeout=_T)
    assert [s.server for s in out] == ["ok.local."]
    assert out[0].addresses == ("10.0.0.8",)


def test_browse_once_dedupes_repeated_names(monkeypatch):
    """The browser can report one instance as both Added and Updated."""
    name = "dup._jasper-control._tcp.local."
    _install_fake_zeroconf(
        monkeypatch,
        names=[name, name, name],
        resolve={
            name: {"ok": True, "server": "dup.local.", "port": 8780,
                   "addresses": ["10.0.0.9"], "properties": {}},
        },
    )
    out = browse_once("_jasper-control._tcp.local.", timeout=_T)
    assert len(out) == 1
    assert out[0].server == "dup.local."


def test_browse_once_defaults_port_to_zero_when_absent(monkeypatch):
    """The caller decides whether to use a default port."""
    name = "p._jasper-control._tcp.local."
    _install_fake_zeroconf(
        monkeypatch,
        names=[name],
        resolve={
            name: {"ok": True, "server": "p.local.", "port": 0,
                   "addresses": ["10.0.0.10"], "properties": {}},
        },
    )
    out = browse_once("_jasper-control._tcp.local.", timeout=_T)
    assert out[0].port == 0


def test_discovered_service_is_frozen():
    svc = DiscoveredService(
        name="n", server="s.local.", addresses=("1.2.3.4",), port=8780, txt={},
    )
    with pytest.raises(Exception):  # FrozenInstanceError
        svc.port = 9999  # type: ignore[misc]
