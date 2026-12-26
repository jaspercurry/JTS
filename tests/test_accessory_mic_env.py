# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from jasper.accessories.mic_env import (
    MANUAL_MIC_SOURCES_KEY,
    ManualMicSourcesError,
    parse_manual_mic_sources,
    parse_manual_mic_value,
    read_accessory_mic_sources,
    render_manual_mic_env,
)
from jasper.voice.config import Config, VoiceConfigError


def test_render_and_parse_round_trip() -> None:
    body = render_manual_mic_env({"b_remote": "udp:9893", "a_remote": "udp:9892"})
    assert body == f"{MANUAL_MIC_SOURCES_KEY}=a_remote=udp:9892,b_remote=udp:9893\n"
    assert parse_manual_mic_sources(body) == ("a_remote", "b_remote")


def test_empty_sources_render_to_no_file_body() -> None:
    """Never a published key with no value — the writer unlinks instead."""
    assert render_manual_mic_env({}) == ""
    assert parse_manual_mic_sources("") == ()


@pytest.mark.parametrize(("value", "sources"), [
    ("wiim_remote_2=udp:9892", {"wiim_remote_2": "udp:9892"}),
    (" b = udp:9893 ,, a=udp:9892,", {"b": "udp:9893", "a": "udp:9892"}),
    ("a=plughw:CARD=X", {"a": "plughw:CARD=X"}),
    ("", {}),
    (" , ", {}),
])
def test_value_gives_the_device_of_each_source(value: str, sources: dict) -> None:
    assert parse_manual_mic_value(value) == sources
    for body in (f"{MANUAL_MIC_SOURCES_KEY}={value}\n", f'{MANUAL_MIC_SOURCES_KEY}="{value}"\n'):
        assert parse_manual_mic_sources(body) == tuple(sources)


@pytest.mark.parametrize("value", [
    "wiim_remote_2",
    "=udp:9892",
    "wiim_remote_2=",
    "a b=udp:9892",
    "a=udp:1,a=udp:2",
    # One usable entry beside a broken one: partial acceptance would open the gate
    # for a daemon that then refuses to start.
    "good=udp:9892,bad",
    "bad,good=udp:9892",
])
def test_an_unparsable_value_parks_voice_and_never_reads_as_no_accessory(
    value: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ManualMicSourcesError):
        parse_manual_mic_sources(f"{MANUAL_MIC_SOURCES_KEY}={value}\n")
    # This type is what makes the daemon speak its park cue.
    monkeypatch.setenv("JASPER_VOICE_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv(MANUAL_MIC_SOURCES_KEY, value)
    with pytest.raises(VoiceConfigError, match=MANUAL_MIC_SOURCES_KEY):
        Config.from_env()


def test_last_assignment_wins_like_systemd(tmp_path, monkeypatch) -> None:
    path = tmp_path / "accessory-mics.env"
    path.write_text(
        f"{MANUAL_MIC_SOURCES_KEY}=old=udp:1\n"
        f"{MANUAL_MIC_SOURCES_KEY}=new=udp:2\n",
    )
    monkeypatch.setenv("JASPER_ACCESSORY_MIC_ENV_FILE", str(path))
    assert read_accessory_mic_sources() == ("new",)


def test_missing_file_publishes_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(
        "JASPER_ACCESSORY_MIC_ENV_FILE", str(tmp_path / "absent.env"),
    )
    assert read_accessory_mic_sources() == ()

