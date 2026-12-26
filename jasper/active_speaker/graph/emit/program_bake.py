# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError
from jasper.active_speaker.graph.emit.flat import SOUND_CONFIG_SOURCE, emit_sound_config
from jasper.camilla.config_contract import DEFAULT_CAPTURE_DEVICE, DEFAULT_CAPTURE_FORMAT
from jasper.grouping.snapfifo import SNAPFIFO
from jasper.platform.biquad import PeqFilter
from jasper.sound.profile import SoundProfile

# The classifier recognises a program bake by this marker, but the exemption's SAFETY keys on ``devices.playback.type
# == File``, never on this string.
ACTIVE_PROGRAM_BAKE_SOURCE = (
    "jasper.active_speaker.camilla_yaml.emit_active_speaker_program_bake_config"
)


def mark_program_bake(sound_config: str) -> str:
    """``sound_config`` with the bake's ``# Source:`` line in place of the sound emitter's. A missing line is refused:
    the verifier could not route that bake to the flat program path.
    """
    sound_line = f"# Source: {SOUND_CONFIG_SOURCE}"
    if sound_line not in sound_config:
        raise ActiveSpeakerConfigError("the program bake has no sound source line to replace")
    return sound_config.replace(sound_line, f"# Source: {ACTIVE_PROGRAM_BAKE_SOURCE}", 1)


def emit_active_speaker_program_bake_config(
    profile: SoundProfile,
    *,
    room_peqs: list[PeqFilter] | None = None,
    output_trim_db: float = 0.0,
    capture_device: str = DEFAULT_CAPTURE_DEVICE,
    capture_format: str = DEFAULT_CAPTURE_FORMAT,
    profile_id: str | None = None,
) -> str:
    """Build the active LEADER's camilla#1 bake: the **program** domain only (Layer B room correction, Layer C
    preference EQ and program headroom) to a ``File`` sink feeding the snapserver pipe, so the followers receive a
    corrected stereo wire. The **driver** half (Layer A) lives in camilla#2.

    Safety is BY CONSTRUCTION: the playback is a pipe, not a DAC, so no driver can be over-driven regardless of the
    saved topology. The runtime verifier's exemption keys on ``devices.playback.type == File``, so an ALSA-sink
    program graph reaching the DAC stays blocked under a roleful topology.
    """

    return mark_program_bake(emit_sound_config(
        profile,
        room_peqs=room_peqs,
        capture_device=capture_device,
        capture_format=capture_format,
        profile_id=profile_id,
        output_trim_db=output_trim_db,
        playback_pipe_path=SNAPFIFO,
    ))
