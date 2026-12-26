# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import importlib
import re

import pytest

import jasper.grouping.config as grouping_config
from jasper.grouping.config import (
    DEFAULT_BUFFER_MS,
    DEFAULT_CLIENT_LATENCY_MS,
    LOCAL_SOURCES_PARK_REASON_BONDED_FOLLOWER,
    BondMember,
    GroupingConfig,
    _parse_roster,
    follower_leader_addr,
    format_roster,
    is_active_leader,
    is_bonded_follower,
    is_private_or_loopback_ipv4,
    load_config,
    local_sources_park_reason,
    local_sources_parked,
    validate_grouping,
    validate_roster,
)

ROSTER = (
    BondMember(addr="192.168.1.7", name="Living Right", channel="right"),
    BondMember(addr="10.0.0.8", name="Kitchen", channel="mono"),
)


def _refused_field(error: str | None) -> str:
    """The key an error names, and the roster member's field."""
    if error is None:
        return ""
    key, member_field = re.match(r"JASPER_GROUPING_(\w+?)\b(?: member (\w+)=)?", error).groups()
    return f"{key}.{member_field}" if member_field else key


def _validate(**fields) -> str | None:
    return validate_grouping(**{"role": "leader", "channel": "left", "bond_id": "b", "leader_addr": "", **fields})


def _load(tmp_path, *, toggle: str | None = "on", **keys: str) -> GroupingConfig:
    """The config a ``grouping.env`` with these ``JASPER_GROUPING_*`` keys gives."""
    env = tmp_path / "grouping.env"
    env.write_text("".join([
        "" if toggle is None else f"JASPER_GROUPING={toggle}\n",
        *(f"JASPER_GROUPING_{key}={value}\n" for key, value in keys.items())]))
    return load_config(str(env))


def _leader(tmp_path, **keys: str) -> GroupingConfig:
    return _load(tmp_path, **{"ROLE": "leader", "CHANNEL": "left", "BOND_ID": "den", **keys})


@pytest.mark.parametrize(("address", "private"), [
    ("10.0.0.7", True), ("172.16.0.7", True), ("192.168.1.7", True), ("127.0.0.1", True),
    ("8.8.8.8", False), ("jts3.local", False), ("", False), ("192.168.1.7 ", False),
    ("::1", False), ("fd00::7", False), ("fe80::7", False), ("::ffff:192.168.1.7", False),
])
def test_only_a_private_or_loopback_ipv4_literal_names_a_peer(address, private):
    """The cross-speaker control calls are IP-only by SSRF design, so every
    door that takes a peer shares the rule."""
    assert is_private_or_loopback_ipv4(address) is private
    roster = (BondMember(addr=address, name="peer", channel="right"),)
    refused = "" if private else "ROSTER.addr"
    assert _refused_field(validate_roster(roster)) == refused
    assert _refused_field(_validate(roster=roster)) == refused
    if address:
        assert _refused_field(_validate(peer_addr=address)) == ("" if private else "PEER_ADDR")


@pytest.mark.parametrize(("fields", "refused"), [
    ({}, ""),
    ({"bond_id": ""}, "BOND_ID"),
    ({"channel": "surround"}, "CHANNEL"),
    ({"codec": "mp3"}, "CODEC"),
    ({"role": "boss"}, "ROLE"),
    # The first bad field of the cascade is the one reported.
    ({"bond_id": "", "channel": "surround"}, "BOND_ID"),
    ({"channel": "surround", "codec": "mp3"}, "CHANNEL"),
    ({"codec": "mp3", "role": "boss"}, "CODEC"),
    ({"role": "follower"}, "LEADER_ADDR"),
    # leader_addr feeds the snapclient argv, a URL build and a link: a value
    # with "/", "@" or whitespace would reshape a URL rather than name a host.
    *(({"role": "follower", "leader_addr": host}, "")
      for host in ("10.0.0.7", "jts.local", "jts.local.", "speaker-2")),
    *(({"role": "follower", "leader_addr": host}, "LEADER_ADDR")
      for host in ("evil.com/x", "user@host", "jts local", "http://jts.local", "[::1]")),
    ({"peer_name": "ok name"}, ""),
    ({"peer_name": "x" * 64}, ""),
    ({"peer_name": "x" * 65}, "PEER_NAME"),
    ({"peer_name": "a\nb"}, "PEER_NAME"),
    ({"roster": ROSTER}, ""),
])
def test_validate_grouping_names_the_field_it_refuses(fields, refused):
    assert _refused_field(_validate(**fields)) == refused


# "sub" is retired, so a stale roster fails loud too.
@pytest.mark.parametrize(("fields", "refused"), [
    ({}, ""), ({"channel": "bogus"}, "ROSTER.channel"), ({"channel": "sub"}, "ROSTER.channel"),
    ({"name": "x" * 64}, ""), ({"name": "x" * 65}, "ROSTER.name"), ({"name": "a\nb"}, "ROSTER.name")])
def test_validate_roster_names_the_member_field_it_refuses(fields, refused):
    """Not gated on enabled: the writer runs it on every roster."""
    assert validate_roster(()) is None
    member = BondMember(**{"addr": "10.0.0.5", "name": "x", "channel": "right", **fields})
    assert _refused_field(validate_roster((*ROSTER, member))) == refused


def test_an_absent_file_is_a_solo_speaker(tmp_path):
    assert load_config(str(tmp_path / "nope" / "grouping.env")) == GroupingConfig(
        enabled=False, role="", channel="stereo", bond_id="", leader_addr="", buffer_ms=DEFAULT_BUFFER_MS,
        codec="flac", error=None, client_latency_ms=DEFAULT_CLIENT_LATENCY_MS, left_delay_ms=0.0,
        right_delay_ms=0.0, trim_db=0.0, peer_addr="", peer_name="", roster=())


@pytest.mark.parametrize("toggle", ["off", None, "garbage", "1", "true", "yes", "enabled", "  ", "of"])
def test_a_toggle_that_is_not_on_fails_safe_to_disabled(tmp_path, toggle):
    """A broken toggle never leaves grouping ON, and a bad field is moot."""
    cfg = _load(tmp_path, toggle=toggle, ROLE="leader", CODEC="mp3")
    assert (cfg.enabled, cfg.error) == (False, None)


@pytest.mark.parametrize("toggle", ["on", "ON", " on ", "\ton\t", "oN ", '"on"'])
def test_the_toggle_ignores_case_space_and_systemd_quotes(tmp_path, toggle):
    cfg = _leader(tmp_path, toggle=toggle, BOND_ID="'living-room'")
    assert (cfg.enabled, cfg.bond_id, cfg.error) == (True, "living-room", None)


@pytest.mark.parametrize(("keys", "loaded"), [
    ({}, {"role": "leader", "channel": "left", "bond_id": "den", "codec": "flac",
          "buffer_ms": DEFAULT_BUFFER_MS, "roster": ()}),
    ({"ROLE": "follower", "CHANNEL": "right", "LEADER_ADDR": "192.168.1.50"},
     {"role": "follower", "channel": "right", "leader_addr": "192.168.1.50"}),
    ({"CHANNEL": ""}, {"channel": "stereo"}),
    *(({"CODEC": codec}, {"codec": codec}) for codec in ("pcm", "flac", "opus")),
    ({"CODEC": ""}, {"codec": "flac"}),
    # A bad buffer clamps silently.
    *(({"BUFFER_MS": value}, {"buffer_ms": expected}) for value, expected in (
        ("notanumber", DEFAULT_BUFFER_MS), ("-5", 150), ("10", 150), ("150", 150), ("400", 400), ("1500", 1500),
        ("99999", 1500))),
    ({"CLIENT_LATENCY_MS": "12", "LEFT_DELAY_MS": "1.25", "RIGHT_DELAY_MS": "0.5"},
     {"client_latency_ms": 12, "left_delay_ms": 1.25, "right_delay_ms": 0.5}),
    ({"TRIM_DB": "-3.5"}, {"trim_db": -3.5}),
    ({"PEER_ADDR": "192.168.1.9", "PEER_NAME": "JTS3"}, {"peer_addr": "192.168.1.9", "peer_name": "JTS3"}),
    ({"ROSTER": format_roster(ROSTER)}, {"roster": ROSTER}),
])
def test_an_enabled_config_loads_its_keys(tmp_path, keys, loaded):
    cfg = _leader(tmp_path, **keys)
    assert (cfg.enabled, cfg.error) == (True, None)
    assert {name: getattr(cfg, name) for name in loaded} == loaded


# Pair trim only attenuates (the LOUDER speaker comes down).
@pytest.mark.parametrize(("keys", "refused"), [
    ({"BOND_ID": ""}, "BOND_ID"),
    ({"CHANNEL": "surround"}, "CHANNEL"),
    ({"CHANNEL": "sub"}, "CHANNEL"),
    ({"ROLE": "boss"}, "ROLE"),
    ({"ROLE": ""}, "ROLE"),
    ({"CODEC": "mp3"}, "CODEC"),
    ({"ROLE": "follower"}, "LEADER_ADDR"),
    *(({key: value}, key) for key, values in {
        "CLIENT_LATENCY_MS": ("later", "-1"), "LEFT_DELAY_MS": ("fast", "-0.1"), "RIGHT_DELAY_MS": ("fast", "-0.1"),
        "TRIM_DB": ("loud", "1.0", "-30"), "PEER_ADDR": ("8.8.8.8", "jts3.local")}.items() for value in values),
    ({"ROSTER": "8.8.8.8|x|right"}, "ROSTER.addr"),
])
def test_an_enabled_config_with_a_bad_field_stays_on_and_names_it(tmp_path, keys, refused):
    cfg = _leader(tmp_path, **keys)
    assert (cfg.enabled, _refused_field(cfg.error)) == (True, refused)


def _config(**fields) -> GroupingConfig:
    return GroupingConfig(**{"enabled": True, "role": "follower", "channel": "right", "bond_id": "b",
                             "leader_addr": "jts.local", "buffer_ms": 400, "codec": "flac", "error": None, **fields})


@pytest.mark.parametrize(("fields", "follows", "leads"), [
    ({}, "jts.local", False),
    ({"role": "leader", "leader_addr": ""}, None, True),
    ({"role": "leader", "leader_addr": "", "error": "broken"}, None, False),
    ({"role": "", "enabled": False}, None, False),
    ({"enabled": False}, None, False),
    ({"error": "broken"}, None, False),
    ({"leader_addr": ""}, None, False),
])
def test_only_a_valid_enabled_member_has_its_role(fields, follows, leads):
    """The one follower predicate behind every pair-forward gate and the park
    policy, and the one leader predicate the AirPlay offset's writer and its
    observers share."""
    cfg = _config(**fields)
    assert (follower_leader_addr(cfg), is_active_leader(cfg)) == (follows, leads)
    assert is_bonded_follower(cfg) is local_sources_parked(cfg) is bool(follows)
    assert (local_sources_park_reason(cfg) == LOCAL_SOURCES_PARK_REASON_BONDED_FOLLOWER) is bool(follows)


@pytest.mark.parametrize(("members", "parsed"), [
    ((), ()),
    (ROSTER, ROSTER),
    # A slot with no address is meaningless.
    ((BondMember(addr="", name="x", channel="right"),), ()),
    ((BondMember(addr="10.0.0.5", name="a|b,c\nd", channel="right"),),
     (BondMember(addr="10.0.0.5", name="a b c d", channel="right"),)),
])
def test_a_roster_round_trips_with_a_clean_name(members, parsed):
    assert bool(format_roster(members)) is bool(parsed)
    assert _parse_roster(format_roster(members)) == parsed


@pytest.mark.parametrize("members", [
    # Unsanitized, the first would parse as two members, the second a foreign LAN IP.
    (BondMember(addr="10.0.0.5|x|sub,192.168.99.99", name="R", channel="right"),),
    (BondMember(addr="10.0.0.5", name="R", channel="sub,1.2.3.4|y|sub"),),
    # A stray delimiter must not drop the OTHER member.
    (BondMember(addr="10.0.0.7", name="Right", channel="right"),
     BondMember(addr="10.0.0.8", name="Kitchen", channel="mono|oops")),
], ids=["address", "channel", "neighbour"])
def test_a_delimiter_in_any_field_neither_injects_nor_drops_a_member(members):
    parsed = _parse_roster(format_roster(members))
    assert len(parsed) == len(members)
    assert validate_roster(parsed) is not None


def test_parse_roster_skips_malformed_entries():
    assert _parse_roster("10.0.0.5|Right|right,no-pipes-here,10.0.0.6|onlytwo,|EmptyAddr|sub,10.0.0.7|Sub|sub") == (
        BondMember(addr="10.0.0.5", name="Right", channel="right"),
        BondMember(addr="10.0.0.7", name="Sub", channel="sub"),
    )


@pytest.mark.parametrize("module_name, attr", [
    ("jasper.multiroom.airplay_latency", "is_active_leader"),
    ("jasper.grouping.member_config", "is_active_leader"),
    ("jasper.grouping.member_config", "load_config"),
    ("jasper.multiroom.reconcile", "is_active_leader"),
    ("jasper.multiroom.reconcile", "is_active_member"),
    ("jasper.multiroom.reconcile", "load_config"),
    ("jasper.multiroom.reconcile", "local_sources_parked"),
    ("jasper.multiroom.runtime_balance", "is_active_member"),
    ("jasper.multiroom.runtime_balance", "load_config"),
    ("jasper.multiroom.state", "load_config"),
    ("jasper.multiroom.tts_route", "is_active_member"),
])
def test_multiroom_modules_resolve_config_callables_at_call_time(monkeypatch, module_name, attr):
    """A module reaches a config CALLABLE through ``config``, and holds no
    captured binding of its own (#1270, #1678)."""
    module = importlib.import_module(module_name)
    sentinel = object()
    monkeypatch.setattr(grouping_config, attr, sentinel)
    assert getattr(module, attr, sentinel) is sentinel
