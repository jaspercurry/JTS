# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.usbsink.live_route import route_live_state_issues


def test_route_live_state_issues_detect_runtime_mismatches():
    identity = {
        "fanin_direct_config": {
            "lane": "usbsink",
            "source": "direct",
            "device": "hw:UAC2Gadget",
            "period_frames": 256,
            "min_buffer_frames": 768,
            "buffer_period_aligned": True,
            "negotiated_buffer_frames": 768,
        },
        "fanin_resampler_config": {
            "enabled": True,
            "lane": "usbsink",
            "target_frames": 512,
            "warmup_cushion_frames": 1536,
        },
    }

    assert (
        route_live_state_issues(
            identity,
            fanin_status={
                "inputs": [
                    {
                        "label": "usbsink",
                        "source": "direct",
                        "direct": {
                            "device": "hw:UAC2Gadget",
                            "health": "capturing",
                            "period_frames": 256,
                            "buffer_frames": 768,
                        },
                        "resampler": {
                            "locked": True,
                            "target_fill_frames": 2048,
                        },
                    }
                ]
            },
        )
        == ()
    )

    issues = route_live_state_issues(
        identity,
        fanin_status={
            "inputs": [
                {
                    "label": "usbsink",
                    "source": "aloop",
                    "direct": {
                        "device": "hw:Other",
                        "health": "broken",
                        "period_frames": 128,
                        "buffer_frames": 500,
                    },
                    "resampler": {
                        "locked": False,
                        "target_fill_frames": 1536,
                    },
                }
            ]
        },
    )

    assert "live_fanin_direct_mismatch:usbsink:source" in issues
    assert "live_fanin_direct_mismatch:usbsink:device" in issues
    assert "live_fanin_direct_unhealthy:usbsink:broken" in issues
    assert "live_fanin_direct_mismatch:usbsink:period_frames" in issues
    assert "live_fanin_direct_mismatch:usbsink:buffer_frames" in issues
    assert "live_fanin_direct_mismatch:usbsink:buffer_alignment" in issues
    assert "live_fanin_resampler_unlocked:usbsink" in issues
    assert "live_fanin_resampler_mismatch:usbsink:target_fill_frames" in issues


def test_route_live_state_requires_the_negotiated_direct_buffer():
    identity = {
        "fanin_direct_config": {
            "lane": "usbsink",
            "source": "direct",
            "device": "hw:UAC2Gadget",
            "period_frames": 256,
            "min_buffer_frames": 768,
            "buffer_period_aligned": True,
            "negotiated_buffer_frames": 768,
        },
    }

    def status(buffer_frames: int):
        return {
            "inputs": [
                {
                    "label": "usbsink",
                    "source": "direct",
                    "direct": {
                        "device": "hw:UAC2Gadget",
                        "health": "capturing",
                        "period_frames": 256,
                        "buffer_frames": buffer_frames,
                    },
                }
            ]
        }

    assert route_live_state_issues(identity, fanin_status=status(768)) == ()
    assert route_live_state_issues(identity, fanin_status=status(1024)) == (
        "live_fanin_direct_mismatch:usbsink:negotiated_buffer_frames",
    )


def test_route_live_state_issues_relaxes_only_on_an_explicitly_idle_lane():
    identity = {
        "fanin_direct_config": {
            "lane": "usbsink",
            "source": "direct",
            "device": "hw:UAC2Gadget",
            "period_frames": 256,
            "min_buffer_frames": 768,
            "buffer_period_aligned": True,
        },
        "fanin_resampler_config": {
            "enabled": True,
            "lane": "usbsink",
            "target_frames": 512,
            "warmup_cushion_frames": 1536,
        },
    }

    def status(health: str, *, target_fill_frames: int = 2048):
        return {
            "inputs": [
                {
                    "label": "usbsink",
                    "source": "direct",
                    "direct": {
                        "device": "hw:UAC2Gadget",
                        "health": health,
                        "period_frames": 256,
                        "buffer_frames": 768,
                    },
                    "resampler": {
                        "locked": False,
                        "target_fill_frames": target_fill_frames,
                    },
                }
            ]
        }

    # An explicitly idle lane relaxes the activity-dependent legs: an idle USB
    # host is not a broken route.
    assert route_live_state_issues(identity, fanin_status=status("idle")) == ()

    # Capturing is healthy but still requires the activity-dependent lock.
    assert route_live_state_issues(
        identity,
        fanin_status=status("capturing"),
    ) == ("live_fanin_resampler_unlocked:usbsink",)

    # Broken/unknown are neither healthy nor idle, so both failures remain.
    for health in ("broken", ""):
        assert route_live_state_issues(
            identity,
            fanin_status=status(health),
        ) == (
            f"live_fanin_direct_unhealthy:usbsink:{health or 'unknown'}",
            "live_fanin_resampler_unlocked:usbsink",
        )

    # The configured target is identity, not activity state, and must still
    # match while idle.
    assert route_live_state_issues(
        identity,
        fanin_status=status("idle", target_fill_frames=1536),
    ) == ("live_fanin_resampler_mismatch:usbsink:target_fill_frames",)
