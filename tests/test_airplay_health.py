# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import time
import types

import pytest


import jasper.control.airplay_health as airplay_health
from jasper.platform import service_units
from jasper.control._health_fields import as_int
from jasper.control.airplay_health import (
    AirPlayHealthSampler,
    classify_journal_line,
)
from jasper.control.camilla_health import CamillaHealth
from jasper.control.fanin_view import FaninView


def _fanin_status(
    *,
    airplay_frames: int = 0,
    airplay_xruns: int = 0,
    output_frames: int = 0,
    input_buffer_frames: int = 4096,
    progress_age_ms: int = 0,
    selected_input: str | None = None,
) -> dict:
    airplay_input = {
        "label": "airplay",
        "pcm": "hw:Loopback,1,1",
        "frames_read": airplay_frames,
        "xrun_count": airplay_xruns,
    }
    return {
        "input_buffer_frames": input_buffer_frames,
        "selected_input": selected_input,
        "inputs": [airplay_input],
        "output": {
            "sample_rate": 48000,
            "period_frames": 256,
            "frames_written": output_frames,
        },
        "watchdog": {
            "pings_sent": 10,
            "pings_skipped": 0,
            "last_progress_age_ms": progress_age_ms,
        },
    }


def _sampler(
    *, fanin_probe=None, camilla_probe=None,
    time_fn=time.time, **kwargs,
) -> AirPlayHealthSampler:
    kwargs.setdefault("maintenance_suppress_path", None)
    kwargs.setdefault("warmup_sec", 0.0)
    kwargs.setdefault("connect_grace_sec", 0.0)
    return AirPlayHealthSampler(
        fanin_view=FaninView(probe=fanin_probe),
        camilla=CamillaHealth(probe=camilla_probe, time_fn=time_fn),
        time_fn=time_fn,
        **kwargs,
    )


@pytest.mark.parametrize("value", [True, False, float("inf")])
def test_as_int_treats_bool_and_infinity_as_absent(value: object) -> None:
    """A stray bool or infinity in upstream JSON reads as "couldn't tell" (the
    default), never as True/False's numeric identity or an OverflowError."""
    assert as_int(value, default=7) == 7


def test_classify_journal_lines_for_documented_airplay_patterns() -> None:
    drop = classify_journal_line(
        "shairport-sync",
        "player.c:1130 Dropping out of date packet 123. "
        "Lead time is 0.118 seconds",
    )
    assert drop is not None
    assert drop["type"] == "shairport_packet_drop"
    assert drop["severity"] == "issue"
    assert drop["lead_time_sec"] == 0.118


def test_offset_too_short_warning_rolls_into_shairport_events() -> None:
    """The bonded-leader tight-regime warning rolls into the `shairport_events`
    bucket like its siblings (shairport_oos / shairport_broken_pipe)."""
    too_short = (
        "The stream latency (0.300000 seconds) is too short to accommodate an "
        "audio backend latency offset of 0.550000 seconds and a backend buffer "
        "of 0.100000 seconds. The audio_backend_latency_offset has been set to "
        "zero."
    )
    ev = classify_journal_line("shairport-sync", too_short)
    assert ev is not None and ev["type"] == "shairport_offset_too_short"

    now = [1000.0]
    sampler = _sampler(time_fn=lambda: now[0])
    sampler._record_event(now[0], ev)
    summary = sampler._summary_locked(window_sec=1800.0)
    assert summary["shairport_events"] >= 1


def test_deploy_maintenance_suppresses_events_and_advances_journal_cursor(
    tmp_path,
) -> None:
    marker = tmp_path / "airplay-health-suppress-until"
    marker.write_text("1020\n", encoding="utf-8")
    now = [1000.0]
    statuses = [
        _fanin_status(airplay_frames=0, airplay_xruns=0, output_frames=0),
        _fanin_status(
            airplay_frames=240000,
            airplay_xruns=2,
            output_frames=240000,
        ),
        _fanin_status(
            airplay_frames=1680000,
            airplay_xruns=3,
            output_frames=1680000,
        ),
    ]
    journal_calls: list[tuple[tuple[str, ...], float, float]] = []

    def journal(units, since: float, until: float) -> list[tuple[str, str]]:
        journal_calls.append((units, since, until))
        if "shairport-sync" not in units:
            return []
        return [("shairport-sync", "recovering from a previous underrun")]

    sampler = AirPlayHealthSampler(
        fanin_view=FaninView(probe=lambda: statuses.pop(0)),
        journal_reader=journal,
        camilla=CamillaHealth(probe=lambda: None, time_fn=lambda: now[0]),
        maintenance_suppress_path=str(marker),
        warmup_sec=0.0,
        connect_grace_sec=0.0,
        time_fn=lambda: now[0],
    )

    sampler.sample_once(False)
    now[0] += 5.0
    sampler.sample_once(False)

    snap = sampler.snapshot()
    assert snap["suppressed_reason"] == "maintenance"
    assert snap["summary_5m"]["fanin_airplay_xruns"] == 0
    assert snap["summary_5m"]["shairport_underruns"] == 0
    assert snap["events"] == []
    assert journal_calls == []

    marker.write_text("1000\n", encoding="utf-8")
    now[0] = 1035.0
    sampler.sample_once(False)

    snap = sampler.snapshot()
    assert snap["suppressed_reason"] is None
    assert snap["summary_5m"]["fanin_airplay_xruns"] == 1
    assert snap["summary_5m"]["shairport_underruns"] == 1
    assert snap["events"][-1]["type"] == "shairport_underrun"
    assert "shairport-sync" in journal_calls[0][0]
    assert journal_calls[0][1] == 1005.0


def test_journal_scan_widens_after_no_airplay_session_for_5_minutes() -> None:
    """R21 (#4416): an idle box forks journalctl every JOURNAL_INTERVAL_SEC
    forever. Once no session has been seen for JOURNAL_IDLE_THRESHOLD_SEC,
    SHAIRPORT's scan cadence widens to JOURNAL_IDLE_INTERVAL_SEC."""
    now = [1000.0]
    shairport_calls: list[float] = []
    camilla_calls: list[float] = []

    def journal(units, since, until) -> list[tuple[str, str]]:
        if "shairport-sync" in units:
            shairport_calls.append(now[0])
        if "jasper-camilla" in units:
            camilla_calls.append(now[0])
        return []

    sampler = AirPlayHealthSampler(
        fanin_view=FaninView(probe=lambda: _fanin_status()),
        journal_reader=journal,
        camilla=CamillaHealth(probe=lambda: None, time_fn=lambda: now[0]),
        maintenance_suppress_path=None,
        warmup_sec=0.0,
        connect_grace_sec=0.0,
        time_fn=lambda: now[0],
    )

    sampler.sample_once(False)  # t=1000, idle_for=0: default 30 s cadence, both scan.
    assert len(shairport_calls) == 1
    assert len(camilla_calls) == 1

    now[0] += 305.0  # t=1305, idle_for=305 >= the 300 s threshold: widened.
    sampler.sample_once(False)  # shairport: 305 >= 120 s widened -> scans.
    assert len(shairport_calls) == 2
    assert len(camilla_calls) == 2  # camilla: unaffected, still base cadence.

    now[0] += 100.0  # t=1405, only 100 s since shairport's last scan.
    sampler.sample_once(False)  # shairport: 100 < 120 s widened -> no scan.
    assert len(shairport_calls) == 2
    assert len(camilla_calls) == 3  # camilla: 100 >= 30 s base -> scans.

    now[0] += 30.0  # t=1435, 130 s since shairport's last scan.
    sampler.sample_once(False)  # shairport: 130 >= 120 s widened -> scans.
    assert len(shairport_calls) == 3
    assert len(camilla_calls) == 4  # camilla: 30 >= 30 s base -> scans.


def test_journal_scan_returns_to_default_cadence_once_a_session_starts() -> None:
    """The idle->active transition resets the idle clock, so SHAIRPORT's next
    scan after a session starts is back on the 30 s cadence, not still
    widened."""
    now = [1000.0]
    shairport_calls: list[float] = []

    def journal(units, since, until) -> list[tuple[str, str]]:
        if "shairport-sync" in units:
            shairport_calls.append(now[0])
        return []

    sampler = AirPlayHealthSampler(
        fanin_view=FaninView(probe=lambda: _fanin_status()),
        journal_reader=journal,
        camilla=CamillaHealth(probe=lambda: None, time_fn=lambda: now[0]),
        maintenance_suppress_path=None,
        warmup_sec=0.0,
        connect_grace_sec=0.0,
        time_fn=lambda: now[0],
    )

    sampler.sample_once(False)  # t=1000, scans.
    now[0] += 305.0  # t=1305, idle -> widened cadence.
    sampler.sample_once(False)  # 305 >= 120 -> scans.
    assert len(shairport_calls) == 2

    now[0] += 30.0  # t=1335: idle_for resets to 0, still 30 >= 30.
    sampler.sample_once(True)
    assert len(shairport_calls) == 3

    now[0] += 35.0  # t=1370, 35 s since the last scan.
    sampler.sample_once(True)  # 35 >= the DEFAULT 30 s (not still 120 s) -> scans.
    assert len(shairport_calls) == 4


def test_snapshot_returns_independent_nested_copies() -> None:
    now = [4000.0]
    sampler = _sampler(
        fanin_probe=lambda: _fanin_status(),
        journal_reader=lambda _unit, _since, _now: [],
        camilla_probe=lambda: None,
        time_fn=lambda: now[0],
    )

    sampler.sample_once(False)
    snap = sampler.snapshot()
    snap["current"]["fanin"]["airplay"]["xrun_count"] = 999
    snap["events"].append({"type": "mutated"})

    fresh = sampler.snapshot()
    assert fresh["current"]["fanin"]["airplay"]["xrun_count"] == 0
    assert fresh["events"] == []


def test_default_journal_reader_uses_since_and_until(monkeypatch) -> None:
    calls: list[tuple[list[str], dict]] = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return types.SimpleNamespace(returncode=0, stdout="\n".join([
            json.dumps({"_SYSTEMD_UNIT": "shairport-sync.service", "MESSAGE": "one"}),
            json.dumps({"_SYSTEMD_UNIT": "librespot.service", "MESSAGE": "two"}),
            json.dumps({"_SYSTEMD_UNIT": "sshd.service", "MESSAGE": "not scanned"}),
            json.dumps({"_SYSTEMD_UNIT": "librespot.service", "MESSAGE": [1, 2]}),
            json.dumps(["not", "an", "object"]),
            "not json",
        ]) + "\n")

    monkeypatch.setattr(service_units.subprocess, "run", fake_run)

    lines = AirPlayHealthSampler._read_journal_lines(
        ("shairport-sync", "librespot"),
        10.1234,
        40.5678,
    )

    assert lines == [("shairport-sync", "one"), ("librespot", "two")]
    assert calls
    args, kwargs = calls[0]
    assert args.count("-u") == 2
    assert args[args.index("--since") + 1] == "@10.123"
    assert args[args.index("--until") + 1] == "@40.568"
    assert "--output-fields=_SYSTEMD_UNIT,MESSAGE" in args
    assert kwargs["timeout"] == airplay_health.SUBPROCESS_TIMEOUT_SEC


def test_default_journal_reader_fails_soft_when_journal_is_unavailable(
    monkeypatch,
) -> None:
    def fail(*_a, **_kw):
        raise service_units.JournalctlUnavailable("timed out")

    monkeypatch.setattr(airplay_health, "run_journalctl_json", fail)

    assert AirPlayHealthSampler._read_journal_lines(("shairport-sync",), 1, 2) == []


def test_boot_warmup_suppresses_transient_audio_path_events() -> None:
    # A reboot's content-xrun + AirPlay-resync settling must NOT show as
    # incidents during the warmup window.
    now = [1000.0]
    statuses = [
        _fanin_status(airplay_frames=0, airplay_xruns=5, output_frames=0),
        _fanin_status(
            airplay_frames=240000, airplay_xruns=7, output_frames=240000,
        ),
        _fanin_status(
            airplay_frames=6000000, airplay_xruns=9, output_frames=6000000,
        ),
    ]
    sampler = AirPlayHealthSampler(
        fanin_view=FaninView(probe=lambda: statuses.pop(0)),
        journal_reader=lambda _u, _s, _n: [
            ("shairport-sync", "recovering from a previous underrun"),
        ],
        camilla=CamillaHealth(probe=lambda: None, time_fn=lambda: now[0]),
        maintenance_suppress_path=None,
        warmup_sec=120.0,
        connect_grace_sec=0.0,
        time_fn=lambda: now[0],
    )

    sampler.sample_once(False)            # t=1000, within warmup (started_at=1000)
    now[0] += 5.0
    sampler.sample_once(False)            # t=1005, still within warmup

    snap = sampler.snapshot()
    assert snap["warmup_active"] is True
    assert snap["suppressed_reason"] == "warmup"
    assert snap["summary_5m"]["fanin_airplay_xruns"] == 0
    assert snap["summary_5m"]["shairport_underruns"] == 0
    assert snap["events"] == []

    # Past the warmup window a genuine recovery event surfaces again.
    now[0] = 1000.0 + 121.0
    sampler.sample_once(False)

    snap = sampler.snapshot()
    assert snap["warmup_active"] is False
    assert snap["suppressed_reason"] is None
    assert snap["summary_5m"]["fanin_airplay_xruns"] == 2


def test_airplay_connect_grace_suppresses_session_establish() -> None:
    now = [5000.0]
    journal: dict[str, list[str]] = {"shairport-sync": [], "jasper-camilla": []}
    calls = []

    def reader(units, since, until):
        calls.append((units, since, until))
        return [(unit, line) for unit in units for line in journal[unit]]

    sampler = _playing_sampler(
        now, reader=reader,
        fanin_probe=lambda: _fanin_status(
            airplay_frames=int(now[0] * 48000),
            airplay_xruns=int(now[0] >= 5036.0) + int(now[0] >= 5076.0),
        ),
        connect_grace_sec=45.0,
    )
    sampler.sample_once(False)
    assert sampler.snapshot()["suppressed_reason"] is None

    journal["shairport-sync"] = ["rtp.c sync: Large negative sync error"]
    journal["jasper-camilla"] = _material_short_read_lines(100)
    for offset, count in ((31.0, 100), (36.0, 100), (61.0, 200)):
        now[0] = 5000.0 + offset
        sampler.sample_once(True)
        snap = sampler.snapshot()
        assert snap["suppressed_reason"] == "airplay_connect"
        assert snap["summary_5m"]["shairport_sync_errors"] == 0
        assert snap["summary_5m"]["fanin_airplay_xruns"] == 0
        assert snap["summary_5m"]["camilla_short_reads"] == count
        assert {event["type"] for event in snap["events"]} == {"camilla_short_read"}
    assert calls == [
        (("shairport-sync",), 5000.0, 5000.0),
        (("jasper-camilla",), 5000.0, 5000.0),
        (("jasper-camilla",), 5000.0, 5031.0),
        (("jasper-camilla",), 5031.0, 5061.0),
    ]

    now[0] += 46.0
    sampler.sample_once(True)
    snap = sampler.snapshot()
    assert snap["suppressed_reason"] is None
    assert snap["summary_5m"]["shairport_sync_errors"] == 1
    assert snap["summary_5m"]["fanin_airplay_xruns"] == 1

    # Mux not answering for a while is not a new session.
    for playing in (None, True):
        now[0] += 5.0
        sampler.sample_once(playing)
        snap = sampler.snapshot()
        assert snap["suppressed_reason"] is None
        assert snap["current"]["playing"] is playing


def _material_short_read_lines(count: int, frames: int = 970) -> list[str]:
    # deficit 1024-970 = 54 > 11 => material; matches CAMILLA_SHORT_READ_RE.
    return [
        f"PB: Capture read {frames} frames instead of the requested 1024"
        for _ in range(count)
    ]


def _playing_sampler(now, *, reader, **kw) -> AirPlayHealthSampler:
    cam = {"rate_adjust": 1.0002, "capture_rate": 48125, "buffer_level": 2040}
    kw.setdefault("fanin_probe", lambda: _fanin_status(airplay_frames=240000))
    kw.setdefault("camilla_probe", lambda: dict(cam))
    kw.setdefault("time_fn", lambda: now[0])
    return _sampler(journal_reader=reader, **kw)


def test_link_counters_read_iface_and_snmp_fields(tmp_path, monkeypatch) -> None:
    wireless = tmp_path / "wireless"
    wireless.write_text(
        "Inter-| sta-|   Quality        |   Discarded packets               "
        "| Missed | WE\n"
        " face | tus | link level noise |  nwid  crypt   frag  retry   misc "
        "| beacon | 22\n"
        " wlan0: 0000   61.  -49.  -256        0      0      0      2      0"
        "        0\n",
        encoding="utf-8",
    )
    snmp = tmp_path / "snmp"
    snmp.write_text(
        "Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors\n"
        "Udp: 123 4 0 100 7 0\n"
        "Tcp: RtoAlgorithm RtoMin RtoMax MaxConn ActiveOpens PassiveOpens "
        "AttemptFails EstabResets CurrEstab InSegs OutSegs\n"
        "Tcp: 1 200 120000 -1 10 5 0 0 2 5000 4800\n",
        encoding="utf-8",
    )
    (tmp_path / "wlan0_rx_bytes").write_text("1000\n", encoding="utf-8")

    monkeypatch.setattr(airplay_health, "PROC_NET_WIRELESS_PATH", str(wireless))
    monkeypatch.setattr(airplay_health, "PROC_NET_SNMP_PATH", str(snmp))
    monkeypatch.setattr(
        airplay_health,
        "SYS_CLASS_NET_RX_BYTES_TMPL",
        str(tmp_path / "{iface}_rx_bytes"),
    )

    counters = airplay_health._read_link_counters()

    assert counters == {
        "iface": "wlan0",
        "rx_bytes": 1000,
        "udp_in_datagrams": 123,
        "udp_rcvbuf_errors": 7,
        "tcp_in_segs": 5000,
    }


def test_link_counters_absent_proc_files_yield_none_not_zero(
    tmp_path, monkeypatch,
) -> None:
    monkeypatch.setattr(
        airplay_health, "PROC_NET_WIRELESS_PATH", str(tmp_path / "no-wireless"),
    )
    monkeypatch.setattr(
        airplay_health, "PROC_NET_SNMP_PATH", str(tmp_path / "no-snmp"),
    )
    monkeypatch.setattr(
        airplay_health,
        "SYS_CLASS_NET_RX_BYTES_TMPL",
        str(tmp_path / "{iface}_rx_bytes"),
    )

    counters = airplay_health._read_link_counters()

    assert counters == {
        "iface": None,
        "rx_bytes": None,
        "udp_in_datagrams": None,
        "udp_rcvbuf_errors": None,
        "tcp_in_segs": None,
    }


def test_link_probe_counter_deltas_become_per_second_rates() -> None:
    counters = [
        {
            "iface": "wlan0", "rx_bytes": 1000, "udp_in_datagrams": 100,
            "udp_rcvbuf_errors": 0, "tcp_in_segs": 50,
        },
        {
            "iface": "wlan0", "rx_bytes": 6000, "udp_in_datagrams": 600,
            "udp_rcvbuf_errors": 2, "tcp_in_segs": 300,
        },
    ]
    now = [1000.0]
    sampler = _sampler(
        fanin_probe=lambda: _fanin_status(),
        link_probe=lambda: counters.pop(0),
        time_fn=lambda: now[0],
    )

    sampler.sample_once(False)
    now[0] += 5.0
    sampler.sample_once(False)

    link = sampler.snapshot()["current"]["link"]
    assert link["rx_bytes_per_sec"] == 1000.0
    assert link["udp_in_datagrams_per_sec"] == 100.0
    assert link["udp_rcvbuf_errors_delta"] == 2
    assert link["tcp_in_segs_per_sec"] == 50.0


def test_link_baseline_resets_when_the_source_leaves_airplay() -> None:
    now = [1000.0]
    statuses = [
        _fanin_status(selected_input="airplay", airplay_frames=0),
        _fanin_status(selected_input="airplay", airplay_frames=5000),
        _fanin_status(selected_input="spotify", airplay_frames=5000),
    ]
    rx_bytes = iter([10000, 15000, 15000])
    sampler = _sampler(
        fanin_probe=lambda: statuses.pop(0),
        link_probe=lambda: {
            "iface": "wlan0", "rx_bytes": next(rx_bytes),
            "udp_in_datagrams": 0, "udp_rcvbuf_errors": 0, "tcp_in_segs": 0,
        },
        time_fn=lambda: now[0],
    )

    sampler.sample_once(False)
    now[0] += 5.0
    sampler.sample_once(False)
    assert (
        sampler.snapshot()["current"]["link"]["rx_bytes_per_sec_baseline"] == 1000.0
    )

    now[0] += 5.0
    sampler.sample_once(False)
    assert sampler.snapshot()["current"]["link"]["rx_bytes_per_sec_baseline"] is None
