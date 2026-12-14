# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for `jasper.voice.push_to_talk.PushToTalk`: the zero-wake-leg
derivation and the hold-cap decision, constructed and read directly with no
`WakeLoop` involved (#2205)."""
from __future__ import annotations

import logging

import pytest

from jasper.voice.push_to_talk import (
    HARD_RECORDING_CAP_SEC,
    PTT_MIN_INPUT_CAP_SEC,
    PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC,
)
from tests._log_events import event_fields, event_records
from tests._manual_mics import remote_mic


def _remote_runtime():
    return [remote_mic()]


def test_push_to_talk_only_is_derived_from_resolved_runtime():
    """The daemon knows it is push-to-talk from what it actually opened —
    zero wake legs plus at least one manual mic source — never from a config
    string it might have inherited from a default."""
    from jasper.voice.push_to_talk import PushToTalk

    assert PushToTalk(_remote_runtime(), have_wake_legs=False).only is True
    # Zero legs and no manual source is a broken speaker, not a PTT one.
    assert PushToTalk([], have_wake_legs=False).only is False
    # A remote on a speaker that also has a room mic is additive.
    assert PushToTalk(_remote_runtime(), have_wake_legs=True).only is False


def test_push_to_talk_only_is_the_single_derivation_its_consumers_read():
    """Pins only what `PushToTalk` itself computes: `.only` and `.sources`
    from the given runtime, at construction time, with no re-derivation on
    read."""
    from jasper.voice.push_to_talk import PushToTalk

    ptt = PushToTalk(_remote_runtime(), have_wake_legs=False)
    assert ptt.only is True
    assert list(ptt.sources) == ["wiim_remote_2"]

    # A speaker WITH a room mic reports the mode off.
    other = PushToTalk(_remote_runtime(), have_wake_legs=True)
    assert other.only is False


def test_ptt_keepalive_stays_inside_heartbeat_stale_threshold():
    """Load-bearing relationship: with no mic frames to bump the progress
    sentinel, the keepalive tick IS the liveness proof."""
    from jasper.voice.push_to_talk import PTT_KEEPALIVE_INTERVAL_SEC

    from jasper.voice.daemon_main import HEARTBEAT_STALE_THRESHOLD_SEC

    stale = HEARTBEAT_STALE_THRESHOLD_SEC
    assert PTT_KEEPALIVE_INTERVAL_SEC < stale, (
        f"keepalive {PTT_KEEPALIVE_INTERVAL_SEC}s must stay under the "
        f"{stale}s heartbeat stale threshold jasper-voice constructs with"
    )


def _shipped_idle_timeout_default() -> int:
    """The `JASPER_IDLE_TIMEOUT_SEC` default, taken from a real
    `Config.from_env` with the knob unset rather than restated here — a
    duplicated literal is exactly how the ordering these tests pin would
    silently stop holding.
    """
    import os
    from unittest import mock

    from jasper.voice.config import Config

    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"JASPER_IDLE_TIMEOUT_SEC", "JASPER_VOICE_PROVIDER"}
    }
    env["JASPER_VOICE_PROVIDER"] = "gemini"
    env.setdefault("GEMINI_API_KEY", "test-key")
    with mock.patch.dict(os.environ, env, clear=True):
        return Config.from_env().idle_timeout_sec


def test_at_the_shipped_default_the_hold_cap_beats_the_idle_watchdog():
    """The load-bearing ordering *at the shipped default*, read from the
    config rather than hardcoded.
    """
    from jasper.voice.push_to_talk import (
        PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC,
        PushToTalk,
    )

    shipped_idle_timeout = _shipped_idle_timeout_default()

    ptt = PushToTalk([], have_wake_legs=True)
    cap = ptt.input_cap_sec(shipped_idle_timeout)

    assert cap < shipped_idle_timeout, (
        f"push-to-talk hold cap {cap}s does not fire before the idle "
        f"watchdog at {shipped_idle_timeout}s; a long hold loses its answer"
    )
    assert shipped_idle_timeout - cap >= PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC


def test_hard_recording_cap_alone_would_lose_the_race():
    """Why the cap is derived rather than just HARD_RECORDING_CAP_SEC."""
    from jasper.voice.push_to_talk import HARD_RECORDING_CAP_SEC

    assert HARD_RECORDING_CAP_SEC > _shipped_idle_timeout_default()


_BOTH_CAP_EVENTS = {
    "manual_mic.hold_cap_unreachable", "manual_mic.idle_timeout_too_low",
}


@pytest.mark.parametrize(
    "idle_timeout_sec, expected_cap, expected_event, expected_fields",
    [
        pytest.param(
            3, PTT_MIN_INPUT_CAP_SEC, "manual_mic.hold_cap_unreachable",
            {
                "cap_sec": PTT_MIN_INPUT_CAP_SEC,
                "idle_timeout_sec": 3.0,
                "needs_sec": (
                    PTT_MIN_INPUT_CAP_SEC + PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC
                ),
            },
            id="unreachable_floor",
        ),
        pytest.param(
            # 5 is the crossing: the watchdog has walked down TO the floor,
            # so this is the last timeout at which the cap cannot fire.
            5, PTT_MIN_INPUT_CAP_SEC, "manual_mic.hold_cap_unreachable", None,
            id="unreachable_crossing",
        ),
        pytest.param(
            # 6 is the first at which it can — one second either side of the
            # boundary must not be reported as the same verdict.
            6, PTT_MIN_INPUT_CAP_SEC, "manual_mic.idle_timeout_too_low", None,
            id="too_low_just_past_crossing",
        ),
        pytest.param(
            # The floor still wins (5 s < 10 s) but leaves the model 5 s
            # where the allowance asks for 6 — a slow first chunk still
            # loses the answer, silently, unless this warns.
            10, PTT_MIN_INPUT_CAP_SEC, "manual_mic.idle_timeout_too_low",
            {
                "cap_sec": PTT_MIN_INPUT_CAP_SEC,
                "idle_timeout_sec": 10.0,
                "needs_sec": (
                    PTT_MIN_INPUT_CAP_SEC + PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC
                ),
            },
            id="too_low_squeezed",
        ),
        pytest.param(
            # 11 = floor + allowance: the full allowance is restored, silence.
            11, PTT_MIN_INPUT_CAP_SEC, None, None,
            id="silent_allowance_restored",
        ),
        pytest.param(
            _shipped_idle_timeout_default(),
            _shipped_idle_timeout_default() - PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC,
            None, None,
            id="silent_shipped_default",
        ),
        pytest.param(
            30, 30 - PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC, None, None,
            id="silent_above_default",
        ),
        pytest.param(
            # Retuning the idle timeout moves the cap with it, but never
            # past the absolute stuck-button ceiling.
            600, HARD_RECORDING_CAP_SEC, None, None,
            id="silent_hard_ceiling",
        ),
    ],
)
def test_hold_cap_bands_and_values(
    caplog, idle_timeout_sec, expected_cap, expected_event, expected_fields,
):
    """`input_cap_sec`'s full derivation, one `idle_timeout_sec` at a time:
    the cap value, which of the two degraded-band events (if any) it
    reports, and — at the two values the per-band cases originally checked
    exactly — the WARN's fields.
    """
    from jasper.voice.push_to_talk import PushToTalk

    ptt = PushToTalk([], have_wake_legs=True)

    with caplog.at_level(logging.WARNING, logger="jasper.voice_daemon"):
        cap = ptt.input_cap_sec(idle_timeout_sec)

    assert cap == expected_cap

    fired = {name for name in _BOTH_CAP_EVENTS if event_records(caplog, name)}
    assert fired == ({expected_event} if expected_event else set()), (
        f"idle_timeout_sec={idle_timeout_sec} should report "
        f"{expected_event or 'nothing'}, got {fired or 'nothing'}"
    )
    if expected_fields is not None:
        fields = event_fields(caplog, expected_event)
        assert float(fields["cap_sec"]) == expected_fields["cap_sec"]
        assert (
            float(fields["idle_timeout_sec"]) == expected_fields["idle_timeout_sec"]
        )
        assert float(fields["needs_sec"]) == expected_fields["needs_sec"]


@pytest.mark.parametrize(
    "idle_timeout_sec, event",
    [
        pytest.param(3, "manual_mic.hold_cap_unreachable", id="unreachable"),
        pytest.param(10, "manual_mic.idle_timeout_too_low", id="too_low"),
    ],
)
def test_hold_cap_warn_is_a_one_shot_latch(caplog, idle_timeout_sec, event):
    """`_cap_warned` is shared across both degraded bands and set on the
    first fire, so a button held — released, then held again — all night
    logs its verdict once per daemon lifetime, never once per turn."""
    from jasper.voice.push_to_talk import PushToTalk

    other = (_BOTH_CAP_EVENTS - {event}).pop()
    ptt = PushToTalk([], have_wake_legs=True)

    with caplog.at_level(logging.WARNING, logger="jasper.voice_daemon"):
        ptt.input_cap_sec(idle_timeout_sec)
        ptt.input_cap_sec(idle_timeout_sec)  # one-shot latch: no second WARN

    event_fields(caplog, event)  # asserts exactly one record fired
    assert event_records(caplog, other) == []
