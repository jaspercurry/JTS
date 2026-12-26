# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path

import pytest

from jasper.fanin import ring_conf
from jasper.route.settings import DEFAULT_OUTPUTD_DAC_BUFFER_FRAMES
from tests.status_socket_fixtures import JsonStatusSocket
from tests.test_ring_conf import SHIPPED_RING_CONF


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "deploy" / "bin" / "jasper-apply-airplay-mode"


NO_OUTPUTD_ENV = object()


def _outputd_env(dac_buffer_frames: int = 3072) -> str:
    return f"JASPER_OUTPUTD_DAC_BUFFER_FRAMES={dac_buffer_frames}\n"


def _render(
    tmp_path: Path,
    camilla_yaml: str,
    outputd_env: object = None,
    jasper_env_content: str = "",
    speaker_name_content: str = 'JASPER_SPEAKER_NAME="Unit Test"\n',
    grouping_airplay_content: str | None = None,
    fanin_status_socket: Path | None = None,
    outputd_status_socket: Path | None = None,
    ring_alsa_conf_content: str | None = None,
    extra_env: dict[str, str] | None = None,
    check: bool = True,
) -> tuple[str, subprocess.CompletedProcess[str]]:
    template = tmp_path / "shairport-sync.conf.template"
    target = tmp_path / "shairport-sync.conf"
    statefile = tmp_path / "statefile.yml"
    camilla = tmp_path / "camilla.yml"
    outputd_env_path = tmp_path / "outputd.env"
    jasper_env_path = tmp_path / "jasper.env"
    speaker_env = tmp_path / "speaker_name.env"
    grouping_airplay_env = tmp_path / "grouping-airplay.env"
    ring_alsa_conf = tmp_path / "60-jts-ring.conf"

    template.write_text(
        textwrap.dedent(
            """
            general = {
                name = "__AIRPLAY_NAME__";
                audio_backend_latency_offset_in_seconds = __AUDIO_BACKEND_LATENCY_OFFSET_SECONDS__;
            };
            alsa = {
                output_device = "__RENDERER_DEVICE__";
            };
            """
        ).lstrip()
    )
    camilla.write_text(textwrap.dedent(camilla_yaml).lstrip())
    statefile.write_text(f"config_path: {camilla}\n")
    jasper_env_path.write_text(jasper_env_content)
    speaker_env.write_text(speaker_name_content)

    # No file is the common case: a solo box or a follower.
    if grouping_airplay_content is not None:
        grouping_airplay_env.write_text(grouping_airplay_content)
    else:
        grouping_airplay_env = tmp_path / "no-grouping-airplay.env"

    # With no ring conf the script uses DEFAULT_RING_A/B_LATENCY_FRAMES, 512 and 128 frames.
    if ring_alsa_conf_content is not None:
        ring_alsa_conf.write_text(ring_alsa_conf_content)
    else:
        ring_alsa_conf = tmp_path / "no-ring-conf.conf"

    if outputd_env is NO_OUTPUTD_ENV:
        outputd_env_path = tmp_path / "no-outputd.env"
    else:
        content = outputd_env if isinstance(outputd_env, str) else _outputd_env()
        outputd_env_path.write_text(content)

    env = os.environ.copy()
    env.update(
        {
            "JASPER_SHAIRPORT_TEMPLATE": str(template),
            "JASPER_SHAIRPORT_CONF": str(target),
            "JASPER_OUTPUTD_ENV_FILE": str(outputd_env_path),
            "JASPER_ENV_FILE": str(jasper_env_path),
            "JASPER_SPEAKER_NAME_FILE": str(speaker_env),
            "JASPER_CAMILLA_STATEFILE": str(statefile),
            "JASPER_CAMILLA_DEFAULT_CONFIG": str(camilla),
            "JASPER_RING_ALSA_CONF": str(ring_alsa_conf),
            "JASPER_GROUPING_AIRPLAY_ENV_FILE": str(grouping_airplay_env),
            "JASPER_FANIN_STATUS_SOCKET": str(
                fanin_status_socket or tmp_path / "no-fanin-status.sock"
            ),
            "JASPER_OUTPUTD_STATUS_SOCKET": str(
                outputd_status_socket or tmp_path / "no-outputd-status.sock"
            ),
        }
    )
    if extra_env:
        env.update(extra_env)

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        # The script runs `python -` to import jasper.fanin.ring_conf. The bare python3 of a test
        # run finds that package only through the cwd.
        cwd=str(REPO),
        check=check,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return (target.read_text() if target.exists() else ""), result


def test_env_file_values_are_data_never_shell(tmp_path: Path):
    """This renderer runs as root from shairport-sync's `ExecStartPre=+`."""
    marker = tmp_path / "marker"
    rendered, result = _render(
        tmp_path,
        """
        devices:
          samplerate: 48000
          chunksize: 1024
          target_level: 4096
        """,
        jasper_env_content=f"JASPER_SOMETHING=$(touch {marker})\n",
        speaker_name_content="JASPER_SPEAKER_NAME=Kitchen #1 Speaker\n",
    )

    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert 'name = "Kitchen #1 Speaker";' in rendered


def test_render_refuses_when_the_env_lib_is_absent(tmp_path: Path):
    """Without the lib every read takes its default, so a named box would advertise as JTS."""
    rendered, result = _render(
        tmp_path,
        """
        devices:
          samplerate: 48000
          chunksize: 1024
          target_level: 4096
        """,
        speaker_name_content="JASPER_SPEAKER_NAME=Configured Name\n",
        extra_env={"JASPER_ENV_FILE_LIB": str(tmp_path / "absent-lib.sh")},
        check=False,
    )

    assert result.returncode == 66
    assert rendered == ""


def test_speaker_name_is_escaped_for_the_libconfig_lexer(tmp_path: Path):
    rendered, result = _render(
        tmp_path,
        """
        devices:
          samplerate: 48000
          chunksize: 1024
          target_level: 4096
        """,
        speaker_name_content='JASPER_SPEAKER_NAME=Say "Hi" a\\b\n',
    )

    assert result.returncode == 0, result.stderr
    assert 'name = "Say \\"Hi\\" a\\\\b";' in rendered


def test_airplay_renderer_derives_latency_offset_from_camilla_target(tmp_path: Path):
    # Lane 1100, Camilla (4096 - 1024) + 1024, Ring A 512, Ring B 128, DAC 3072: 8908 / 48000.
    rendered, result = _render(
        tmp_path,
        """
        devices:
          samplerate: 48000
          chunksize: 1024
          queuelimit: 4
          target_level: 4096
        """,
    )

    assert 'name = "Unit Test";' in rendered
    assert 'output_device = "shairport_substream";' in rendered
    assert "audio_backend_latency_offset_in_seconds = -0.185583;" in rendered
    assert "__AUDIO_BACKEND_LATENCY_OFFSET_SECONDS__" not in rendered
    assert "renderer device 'shairport_substream'" in result.stderr
    assert "latency offset -0.185583s" in result.stderr


def test_airplay_renderer_updates_offset_when_target_level_changes(tmp_path: Path):
    # Lane 1100, Camilla (2048 - 1024) + 1024, Ring A 512, Ring B 128, DAC 3072: 6860 / 48000.
    rendered, _ = _render(
        tmp_path,
        """
        devices:
          samplerate: 48000
          chunksize: 1024
          queuelimit: 4
          target_level: 2048
        """,
    )

    assert "audio_backend_latency_offset_in_seconds = -0.142917;" in rendered


def test_airplay_renderer_missing_target_level_matches_camilla_default(tmp_path: Path):
    # target_level defaults to chunksize, so the Camilla term is one chunk of 1024.
    # Lane 1100, Ring A 512, Ring B 128, DAC 3072: 5836 frames / 48000.
    rendered, _ = _render(
        tmp_path,
        """
        devices:
          samplerate: 48000
          chunksize: 1024
          queuelimit: 4
        """,
    )

    assert "audio_backend_latency_offset_in_seconds = -0.121583;" in rendered


def test_airplay_default_dac_buffer_matches_the_runtime_plan(tmp_path: Path):
    import re

    match = re.search(
        r"^DEFAULT_OUTPUTD_DAC_BUFFER_FRAMES=(\d+)$",
        SCRIPT.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert match is not None
    assert int(match.group(1)) == DEFAULT_OUTPUTD_DAC_BUFFER_FRAMES

    rendered, _ = _render(
        tmp_path,
        """
        devices:
          samplerate: 48000
          chunksize: 1024
          queuelimit: 4
          target_level: 4096
        """,
        outputd_env=NO_OUTPUTD_ENV,
    )

    # Lane 1100 + Ring A 512 + Camilla 4096 + Ring B 128 + the packaged DAC default.
    expected = -(1100 + 512 + 4096 + 128 + DEFAULT_OUTPUTD_DAC_BUFFER_FRAMES) / 48000
    assert f"audio_backend_latency_offset_in_seconds = {expected:.6f};" in rendered


def test_airplay_renderer_picks_up_alternate_outputd_dac_buffer_size(tmp_path: Path):
    rendered, _ = _render(
        tmp_path,
        """
        devices:
          samplerate: 48000
          chunksize: 1024
          queuelimit: 4
          target_level: 4096
        """,
        outputd_env=_outputd_env(dac_buffer_frames=1024),
    )

    # Lane 1100 + Ring A 512 + Camilla 4096 + Ring B 128 + DAC 1024 = 6860 frames.
    assert "audio_backend_latency_offset_in_seconds = -0.142917;" in rendered


def test_airplay_renderer_prefers_live_outputd_dac_delay(tmp_path: Path):
    outputd_socket = JsonStatusSocket(
        {"dac": {"snd_pcm_delay_frames": 1024}},
        name="outputd.sock",
    )
    with outputd_socket as outputd_status:
        rendered, _ = _render(
            tmp_path,
            """
            devices:
              samplerate: 48000
              chunksize: 1024
              queuelimit: 4
              target_level: 2048
            """,
            outputd_env=_outputd_env(dac_buffer_frames=512),
            outputd_status_socket=outputd_status,
        )

    # Lane 1100 + Camilla 2048 + Ring A 512 + Ring B 128 + live DAC 1024 = 4812 frames / 48000.
    assert "audio_backend_latency_offset_in_seconds = -0.100250;" in rendered
    # One STATUS reply has Ring B's fields and the DAC's, so one connect is enough.
    assert len(outputd_socket.requests) == 1


def test_airplay_renderer_follows_jasper_env(
    tmp_path: Path,
):
    """jasper.env is the operator's seam for outputd's DAC buffer (ADR-0100)."""
    rendered, _ = _render(
        tmp_path,
        """
        devices:
          samplerate: 48000
          chunksize: 1024
          queuelimit: 4
          target_level: 2048
        """,
        outputd_env="",
        jasper_env_content="JASPER_OUTPUTD_DAC_BUFFER_FRAMES=1024\n",
    )

    # Lane 1100 + Ring A 512 + Camilla 2048 + Ring B 128 + DAC 1024 = 4812 frames / 48000.
    assert "audio_backend_latency_offset_in_seconds = -0.100250;" in rendered


@pytest.mark.parametrize(
    ("outputd_env", "jasper_env", "expected"),
    [
        # The LAST assignment in a file wins, as it does for systemd.
        (
            "JASPER_OUTPUTD_DAC_BUFFER_FRAMES=3072\n"
            "JASPER_OUTPUTD_DAC_BUFFER_FRAMES=1024\n",
            "",
            "-0.100250",
        ),
        # An empty key in the higher layer is terminal: the daemon falls to its own default,
        # not to jasper.env's value.
        (
            "JASPER_OUTPUTD_DAC_BUFFER_FRAMES=\n",
            "JASPER_OUTPUTD_DAC_BUFFER_FRAMES=1024\n",
            "-0.142917",
        ),
    ],
)
def test_airplay_dac_buffer_layers_resolve_as_systemd_does(
    tmp_path: Path, outputd_env: str, jasper_env: str, expected: str
):
    rendered, _ = _render(
        tmp_path,
        _PROD_CAMILLA,
        outputd_env=outputd_env,
        jasper_env_content=jasper_env,
    )
    assert f"audio_backend_latency_offset_in_seconds = {expected};" in rendered


def test_airplay_renderer_falls_back_on_invalid_outputd_dac_buffer(tmp_path: Path):
    rendered, _ = _render(
        tmp_path,
        """
        devices:
          samplerate: 48000
          chunksize: 1024
          queuelimit: 4
          target_level: 4096
        """,
        outputd_env='JASPER_OUTPUTD_DAC_BUFFER_FRAMES="not-a-number"\n',
    )

    assert "audio_backend_latency_offset_in_seconds = -0.185583;" in rendered


_PROD_CAMILLA = """
devices:
  samplerate: 48000
  chunksize: 1024
  queuelimit: 4
  target_level: 2048
"""


def test_airplay_solo_offset_unchanged_without_grouping_env(tmp_path: Path):
    # The bonded Snapcast term must never reach a solo speaker's AirPlay timing.
    # Lane 1100 + Ring A 512 + Camilla 2048 + Ring B 128 + DAC 3072 = 6860 frames / 48000.
    rendered, _ = _render(tmp_path, _PROD_CAMILLA)
    assert "audio_backend_latency_offset_in_seconds = -0.142917;" in rendered


def test_airplay_bonded_leader_adds_snapcast_buffer(tmp_path: Path):
    # The solo 0.143 s plus the Snapcast playout buffer of 0.400 s puts the leader's own output
    # back on the AirPlay anchor.
    rendered, result = _render(
        tmp_path,
        _PROD_CAMILLA,
        grouping_airplay_content="JASPER_AIRPLAY_BONDED_EXTRA_DELAY_SEC=0.400000\n",
    )
    assert "audio_backend_latency_offset_in_seconds = -0.542917;" in rendered
    assert "latency offset -0.542917s" in result.stderr


def test_airplay_empty_grouping_env_is_solo(tmp_path: Path):
    # The reconciler writes an empty file when a pair is unbonded.
    rendered, _ = _render(tmp_path, _PROD_CAMILLA, grouping_airplay_content="")
    assert "audio_backend_latency_offset_in_seconds = -0.142917;" in rendered


def test_airplay_blank_bonded_delay_value_is_solo(tmp_path: Path):
    rendered, _ = _render(
        tmp_path,
        _PROD_CAMILLA,
        grouping_airplay_content="JASPER_AIRPLAY_BONDED_EXTRA_DELAY_SEC=\n",
    )
    assert "audio_backend_latency_offset_in_seconds = -0.142917;" in rendered


def test_airplay_ignores_garbage_bonded_delay(tmp_path: Path):
    # A bad value must never move playout ahead of the anchor: that is worse than a lag.
    for bad in ("not-a-number", "-0.4", "1e3", "0.4 0.4"):
        rendered, _ = _render(
            tmp_path,
            _PROD_CAMILLA,
            grouping_airplay_content=(
                f"JASPER_AIRPLAY_BONDED_EXTRA_DELAY_SEC={bad}\n"
            ),
        )
        assert (
            "audio_backend_latency_offset_in_seconds = -0.142917;" in rendered
        ), f"garbage value {bad!r} should fall back to the solo offset"


def test_airplay_renderer_pins_ring_topology_offset_formula(tmp_path: Path):
    """chunksize = target_level = 128, as in deploy/camilladsp/outputd-cutover.yml, so the
    Camilla term is one chunk (ADR-0100)."""
    dac_live = 248
    with JsonStatusSocket(
        {"dac": {"snd_pcm_delay_frames": dac_live}}, name="outputd.sock"
    ) as outputd_status:
        rendered, _ = _render(
            tmp_path,
            """
            devices:
              samplerate: 48000
              chunksize: 128
              queuelimit: 1
              target_level: 128
            """,
            outputd_status_socket=outputd_status,
        )

    expected = -(1100 + 512 + 128 + 128 + dac_live) / 48000
    assert f"audio_backend_latency_offset_in_seconds = {expected:.6f};" in rendered


_PARSED_TIER_CAMILLA = """
devices:
  samplerate: 48000
  chunksize: 1024
  queuelimit: 4
  target_level: 2048
"""


def test_airplay_ring_conf_geometry_propagates(tmp_path: Path):
    """The geometry is parsed at render time, so a ring retune needs no code change."""
    ring_conf = textwrap.dedent(
        """
        pcm.jts_ring_capture {
            type jts_ring
            path "/dev/shm/jts-ring/program.ring"
            period_frames 256
            n_slots 3
            format S32_LE
        }

        pcm.jts_ring_playback {
            type jts_ring
            path "/dev/shm/jts-ring/content.ring"
            period_frames 256
            n_slots 2
            format S32_LE
        }
        """
    ).lstrip()

    rendered, result = _render(
        tmp_path,
        _PARSED_TIER_CAMILLA,
        ring_alsa_conf_content=ring_conf,
    )

    assert "ring_a tier=parsed frames=768" in result.stderr
    assert "ring_b tier=parsed frames=256" in result.stderr
    # Lane 1100, Ring A 256 x 3, Camilla 2048, Ring B 256 x 1, DAC 3072: 7244 frames / 48000.
    assert "audio_backend_latency_offset_in_seconds = -0.150917;" in rendered


def test_airplay_renderer_torn_ring_conf_falls_back_to_default(tmp_path: Path):
    """The two blocks disagree on period_frames, so the parser gives no answer and both rings use
    their default."""
    ring_conf = textwrap.dedent(
        """
        pcm.jts_ring_capture {
            type jts_ring
            path "/dev/shm/jts-ring/program.ring"
            period_frames 256
            n_slots 3
            format S32_LE
        }

        pcm.jts_ring_playback {
            type jts_ring
            path "/dev/shm/jts-ring/content.ring"
            period_frames 64
            n_slots 2
            format S32_LE
        }
        """
    ).lstrip()

    rendered, result = _render(
        tmp_path,
        _PARSED_TIER_CAMILLA,
        ring_alsa_conf_content=ring_conf,
    )

    assert "ring_a tier=default frames=512" in result.stderr
    assert "ring_b tier=default frames=128" in result.stderr
    # 1100 + 512 + 2048 + 128 + 3072 = 6860 frames, the same total as with no ring conf.
    assert "audio_backend_latency_offset_in_seconds = -0.142917;" in rendered


def test_airplay_renderer_prefers_live_ring_a_occupancy(tmp_path: Path):
    """fanin's ``occupancy`` is a count of slots, each 128 frames (ADR-0100, ADR-0266)."""
    fanin_socket = JsonStatusSocket(
        {"output": {"period_frames": 100, "ring": {"occupancy": 3}}},
        name="fanin.sock",
    )
    with fanin_socket as fanin_status:
        rendered, result = _render(
            tmp_path, _PARSED_TIER_CAMILLA, fanin_status_socket=fanin_status
        )

    # `output.period_frames` is a decoy: it is fan-in's render period, not the slot size, and
    # would give 300 frames.
    assert "ring_a tier=live-status occupancy=3 slot_frames=128 frames=384" in (
        result.stderr
    )
    # Lane 1100, Ring A 3 x 128, Camilla 2048, Ring B 128, DAC 3072: 6732 frames / 48000.
    assert "audio_backend_latency_offset_in_seconds = -0.140250;" in rendered
    # One STATUS reply has both of Ring A's fields, so one connect is enough.
    assert len(fanin_socket.requests) == 1


def test_airplay_renderer_prefers_live_ring_b_occupancy(tmp_path: Path):
    """outputd refreshes ``occupancy`` on each DAC period."""
    with JsonStatusSocket(
        {"shm_ring": {"occupancy": 1, "slot_frames": 200}},
        name="outputd.sock",
    ) as outputd_status:
        rendered, result = _render(
            tmp_path, _PARSED_TIER_CAMILLA, outputd_status_socket=outputd_status
        )

    assert "ring_b tier=live-status occupancy=1 slot_frames=200" in result.stderr
    # Lane 1100, Ring A 512, Camilla 2048, Ring B 1 x 200, DAC 3072: 6932 frames / 48000.
    assert "audio_backend_latency_offset_in_seconds = -0.144417;" in rendered


def test_ring_a_and_ring_b_defaults_match_shipped_conf_via_ring_conf():
    """The script's last-tier constants must equal the geometry of the shipped conf."""

    conf = str(SHIPPED_RING_CONF)
    period = ring_conf.ring_conf_period_frames(conf)
    ring_a_slots = ring_conf.ring_conf_n_slots(ring_conf.RING_A_CONF_PCM, conf)

    assert period is not None and ring_a_slots is not None
    assert period * ring_a_slots == 512  # DEFAULT_RING_A_LATENCY_FRAMES
    assert period == 128  # DEFAULT_RING_B_LATENCY_FRAMES (one slot, no x n_slots)
