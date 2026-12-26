# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from jasper.identity.speaker_name import (
    DEFAULT_SPEAKER_NAME,
    ENV_VAR,
    ENV_VAR_ROOM,
    SpeakerNameError,
    SpeakerNameState,
    default_room,
    initial_name_from_hostname,
    read_state,
    runtime_name,
    runtime_room,
    validate_name,
    validate_room,
    write_state,
)
from jasper.identity.speaker_name_discovery import _display_name_candidates


def test_speaker_name_state_positional_name_first_room_defaults_empty():
    """Back-compat contract: `name` stays the first positional field so
    SpeakerNameState(name) keeps working; `room` joins as a defaulted
    field (the identity home is now name + room)."""
    st = SpeakerNameState("Kitchen")
    assert st.name == "Kitchen"
    assert st.room == ""  # defaulted — old positional construction unaffected
    # Room is a real second field when supplied.
    assert SpeakerNameState("Kitchen", "Upstairs").room == "Upstairs"


def test_validate_name_accepts_room_name_punctuation():
    assert validate_name("  Jasper's Kitchen-2  ") == "Jasper's Kitchen-2"
    assert validate_name("Living Room #2") == "Living Room #2"
    assert validate_name("A&B + C") == "A&B + C"


@pytest.mark.parametrize(
    ("hostname", "expected"),
    [
        ("jts.local", "JTS"),
        ("jts4.local", "JTS4"),
        ("JTS-12.local.", "JTS12"),
        ("kitchen.local", "Kitchen"),
        ("living-room.local", "Living Room"),
        ("workshop", "Workshop"),
    ],
)
def test_initial_name_from_hostname_is_readable_and_collision_avoiding(
    hostname: str,
    expected: str,
):
    assert initial_name_from_hostname(hostname) == expected


def test_initial_name_from_hostname_uses_safe_bounded_fallbacks():
    assert initial_name_from_hostname("") == DEFAULT_SPEAKER_NAME
    assert initial_name_from_hostname("...local") == DEFAULT_SPEAKER_NAME
    assert initial_name_from_hostname("kitchen$(touch).local") == "Kitchen Touch"
    assert len(initial_name_from_hostname("a" * 63 + ".local")) == 32


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "-Kitchen",
        "Kitchen-",
        "Kitchen/Bedroom",
        "Kitchen$",
        "Jasper’s Room",
        "x" * 33,
    ],
)
def test_validate_name_rejects_unsafe_names(raw: str):
    with pytest.raises(SpeakerNameError):
        validate_name(raw)


def test_validate_room_allows_empty_for_unset():
    # An optional room: empty / whitespace normalizes to "" rather than raising.
    assert validate_room("") == ""
    assert validate_room("   ") == ""


@pytest.mark.parametrize(("hostname", "room"), [
    ("jts-bedroom", "bedroom"), ("Living Room", "living-room"), ("jts", "default"),
])
def test_an_unset_room_is_named_after_the_host(hostname, room):
    assert default_room(hostname) == room


def test_validate_room_reuses_name_rules():
    assert validate_room("  Living Room  ") == "Living Room"
    assert validate_room("Bedroom #2") == "Bedroom #2"
    with pytest.raises(SpeakerNameError):
        validate_room("Kitchen/Bedroom")


def test_state_file_round_trips_spaces_and_apostrophes(tmp_path):
    path = tmp_path / "speaker_name.env"
    saved = write_state("Jasper's Room #2", path=str(path))

    assert saved == "Jasper's Room #2"
    # Both keys are persisted; room defaults to "" when not supplied.
    assert path.read_text() == (
        'JASPER_SPEAKER_NAME="Jasper\'s Room #2"\n'
        'JASPER_SPEAKER_ROOM=""\n'
    )
    state = read_state(str(path))
    assert state.name == "Jasper's Room #2"
    assert state.room == ""
    assert state.source == "state"


def test_state_file_round_trips_name_and_room(tmp_path):
    path = tmp_path / "speaker_name.env"
    write_state("Kitchen", "Upstairs", path=str(path))
    state = read_state(str(path))
    assert state.name == "Kitchen"
    assert state.room == "Upstairs"
    assert state.source == "state"


def test_write_state_applies_requested_mode_before_publish(tmp_path, monkeypatch):
    path = tmp_path / "speaker_name.env"
    real_replace = os.replace
    published_modes: list[int] = []

    def inspect_then_replace(source, target):
        published_modes.append(stat.S_IMODE(os.stat(source).st_mode))
        real_replace(source, target)

    monkeypatch.setattr("jasper.platform.atomic_io.os.replace", inspect_then_replace)

    write_state("Kitchen", "Upstairs", path=str(path), mode=0o660)

    assert published_modes == [0o660]
    assert stat.S_IMODE(path.stat().st_mode) == 0o660


def test_concurrent_state_writes_use_distinct_complete_tempfiles(
    tmp_path,
    monkeypatch,
):
    """Overlapping wizard saves publish one complete identity, never mixed text."""
    path = tmp_path / "speaker_name.env"
    real_replace = os.replace
    publish_barrier = threading.Barrier(2)
    source_paths: list[str] = []
    source_paths_lock = threading.Lock()

    def synchronized_replace(source, target):
        with source_paths_lock:
            source_paths.append(os.fspath(source))
        publish_barrier.wait(timeout=2)
        real_replace(source, target)

    monkeypatch.setattr("jasper.platform.atomic_io.os.replace", synchronized_replace)

    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = [
            pool.submit(write_state, "Kitchen", "Upstairs", str(path)),
            pool.submit(write_state, "Office", "Downstairs", str(path)),
        ]
        assert sorted(write.result(timeout=3) for write in writes) == [
            "Kitchen",
            "Office",
        ]

    assert len(set(source_paths)) == 2
    assert path.read_text(encoding="utf-8") in {
        'JASPER_SPEAKER_NAME="Kitchen"\nJASPER_SPEAKER_ROOM="Upstairs"\n',
        'JASPER_SPEAKER_NAME="Office"\nJASPER_SPEAKER_ROOM="Downstairs"\n',
    }
    assert list(tmp_path.glob(".speaker_name.env.*.tmp")) == []


def test_write_state_cleans_temp_file_on_publish_failure(tmp_path, monkeypatch):
    path = tmp_path / "speaker_name.env"

    def fail_replace(_source, _target):
        raise OSError("simulated replace failure")

    monkeypatch.setattr("jasper.platform.atomic_io.os.replace", fail_replace)

    with pytest.raises(OSError, match="simulated replace failure"):
        write_state("Kitchen", "Upstairs", path=str(path))

    assert not path.exists()
    assert list(tmp_path.glob(".speaker_name.env.*.tmp")) == []


def test_write_state_preserves_existing_room_on_name_only_save(tmp_path):
    """Back-compat: write_state(name) keeps the previously-stored room."""
    path = tmp_path / "speaker_name.env"
    write_state("Kitchen", "Upstairs", path=str(path))
    # Rename without re-passing the room — the room must survive.
    write_state("Living Room", path=str(path))
    state = read_state(str(path))
    assert state.name == "Living Room"
    assert state.room == "Upstairs"


def test_write_state_can_clear_room_with_empty_string(tmp_path):
    path = tmp_path / "speaker_name.env"
    write_state("Kitchen", "Upstairs", path=str(path))
    write_state("Kitchen", "", path=str(path))
    assert read_state(str(path)).room == ""


def test_read_state_parses_room_regardless_of_line_order(tmp_path):
    path = tmp_path / "speaker_name.env"
    # Room line BEFORE name line — read_state must still pick up both.
    path.write_text('JASPER_SPEAKER_ROOM="Den"\nJASPER_SPEAKER_NAME="Office"\n')
    state = read_state(str(path))
    assert state.name == "Office"
    assert state.room == "Den"


def test_read_state_invalid_room_falls_back_to_empty_keeps_name(tmp_path):
    path = tmp_path / "speaker_name.env"
    path.write_text('JASPER_SPEAKER_NAME="Office"\nJASPER_SPEAKER_ROOM="Bad/Room"\n')
    state = read_state(str(path))
    assert state.name == "Office"
    assert state.room == ""


def test_missing_state_defaults_to_jts(tmp_path):
    state = read_state(str(tmp_path / "missing.env"))
    assert state.name == DEFAULT_SPEAKER_NAME
    assert state.room == ""
    assert state.source == "default"


def test_runtime_name_uses_environment_before_state(tmp_path):
    path = tmp_path / "speaker_name.env"
    write_state("Kitchen", path=str(path))
    assert runtime_name(environ={ENV_VAR: "Living Room"}, path=str(path)) == "Living Room"


def test_runtime_room_env_first_then_state_then_empty(tmp_path):
    path = tmp_path / "speaker_name.env"
    write_state("Kitchen", "FromFile", path=str(path))
    # Env wins.
    assert runtime_room(environ={ENV_VAR_ROOM: "FromEnv"}, path=str(path)) == "FromEnv"
    # Blank env falls through to the file.
    assert runtime_room(environ={ENV_VAR_ROOM: "  "}, path=str(path)) == "FromFile"
    # No env, no file → "".
    assert runtime_room(environ={}, path=str(tmp_path / "missing.env")) == ""


def test_raop_instance_name_candidate_strips_mac_prefix():
    candidates = _display_name_candidates(
        "AABBCCDDEEFF@Living Room._raop._tcp.local.",
        "_raop._tcp.local.",
    )
    assert "Living Room" in candidates
