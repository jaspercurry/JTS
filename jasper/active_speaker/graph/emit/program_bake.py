# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path

from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError
from jasper.active_speaker.graph.emit.document import _write_graph, logger
from jasper.active_speaker.graph.emit.flat import emit_sound_config
from jasper.camilla.config_contract import DEFAULT_CAPTURE_DEVICE, DEFAULT_CAPTURE_FORMAT, DEFAULT_SAMPLE_RATE
from jasper.grouping.snapfifo import SNAPFIFO
from jasper.platform.biquad import PeqFilter
from jasper.sound.profile import SoundProfile

# The classifier recognises a program bake by this marker, but the exemption's SAFETY keys on ``devices.playback.type
# == File``, never on this string.
ACTIVE_PROGRAM_BAKE_SOURCE = (
    "jasper.active_speaker.camilla_yaml.emit_active_speaker_program_bake_config"
)


# The exact ``# Source:`` line emit_sound_config stamps, swapped below for the bake's own marker.
_SOUND_SOURCE_LINE = "# Source: jasper.sound.camilla_yaml.emit_sound_config"

_PROGRAM_BAKE_SOURCE_LINE = f"# Source: {ACTIVE_PROGRAM_BAKE_SOURCE}"


def emit_active_speaker_program_bake_config(
    profile: SoundProfile,
    *,
    room_peqs: list[PeqFilter] | None = None,
    output_trim_db: float = 0.0,
    capture_device: str = DEFAULT_CAPTURE_DEVICE,
    capture_format: str = DEFAULT_CAPTURE_FORMAT,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    chunksize: int | None = None,
    target_level: int | None = None,
    out_path: str | Path | None = None,
    profile_id: str | None = None,
) -> str:
    """Build the active LEADER's camilla#1 bake: the **program** domain only (Layer B room correction, Layer C
    preference EQ and program headroom) to a ``File`` sink feeding the snapserver pipe, so the followers receive a
    corrected stereo wire. The **driver** half (Layer A) lives in camilla#2.

    Safety is BY CONSTRUCTION: the playback is a pipe, not a DAC, so no driver can be over-driven regardless of the
    saved topology. The runtime verifier's exemption keys on ``devices.playback.type == File``, so an ALSA-sink
    program graph reaching the DAC stays blocked under a roleful topology.
    """

    program_yaml = emit_sound_config(
        profile,
        room_peqs=room_peqs,
        capture_device=capture_device,
        capture_format=capture_format,
        sample_rate=sample_rate,
        chunksize=chunksize,
        target_level=target_level,
        profile_id=profile_id,
        output_trim_db=output_trim_db,
        playback_pipe_path=SNAPFIFO,
    )

    # Fail loud if the upstream marker changes shape: a silent miss would ship a bake the verifier cannot route to the
    # flat program path.
    if _SOUND_SOURCE_LINE not in program_yaml:
        raise ActiveSpeakerConfigError(
            "program bake could not re-stamp the source marker: "
            "emit_sound_config no longer emits the expected '# Source:' line"
        )
    yaml = program_yaml.replace(_SOUND_SOURCE_LINE, _PROGRAM_BAKE_SOURCE_LINE, 1)

    if out_path is not None:
        _write_graph(out_path, yaml)
        logger.info(
            "event=active_speaker_program_bake_config_written path=%s pipe=%s "
            "room_peqs=%d output_trim=%.3f",
            out_path,
            SNAPFIFO,
            len(room_peqs or []),
            output_trim_db,
        )
    return yaml
