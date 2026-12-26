# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The existing file renderer, with an explicit Main value."""

from __future__ import annotations

import argparse
import json
import wave
from pathlib import Path

from jasper.active_speaker.declaration.preset_file import load_active_speaker_preset
from jasper.active_speaker.diagnosis.replay.levels import replay_graph, replay_levels
from jasper.active_speaker.diagnosis.replay.render import RenderError
from jasper.active_speaker.diagnosis.view_catalog import ARTIFACT_BY_VIEW
from jasper.cli._refusal import EXIT_UNREADABLE, answer, stage
from jasper.cli._report import output_path
from jasper.cli.round_views._common import _ROUND_TOOL_ERRORS, _write


def _cmd_replay(args: argparse.Namespace) -> int:
    def replay():
        if args.bass_descriptor is not None:
            from jasper.active_speaker.diagnosis.replay.bass import replay_bass  # lazy: native bass attribution
            return replay_bass(args.graph, args.stimulus, args.out, main_db=args.main_db,
                descriptor=json.loads(args.bass_descriptor.read_text()), channels=tuple(args.bass_channels),
                preset=load_active_speaker_preset(args.preset) if args.preset is not None else None)
        if args.bass_channels:
            raise ValueError('bass_replay_descriptor_required')
        return replay_graph(args.graph, args.stimulus, args.out, main_db=args.main_db)
    payload = stage(EXIT_UNREADABLE, (*_ROUND_TOOL_ERRORS, RenderError, wave.Error), replay)
    spec = ARTIFACT_BY_VIEW[args.command]
    written = _write(payload, None, args.out / spec.artifact, schema=spec.schema)
    return answer(args.command, schema=spec.schema, subject={},
                  parameters={"main_db": args.main_db},
                  out=written, output=payload["output"], line=f"dsp-replay -> {written}")


def add_parser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("dsp-replay", help="render a graph and PCM16 WAV through the installed native DSP; no audio devices")
    parser.add_argument("graph", type=Path, metavar="<graph.yml>", help="the CamillaDSP graph to render")
    parser.add_argument("stimulus", type=Path, metavar="<stimulus.wav>", help="the PCM16 WAV it plays")
    parser.add_argument("--main-db", type=float, required=True, metavar="DB", help="the Main volume, in dB")
    parser.add_argument("--out", type=Path, required=True, help="render directory; use pi-run-diagnostic.sh on the Pi")
    parser.add_argument("--bass-descriptor", type=Path, help="also render bass off and full boost from this descriptor (graphs with the ADR-0359 block)")
    parser.add_argument("--bass-channels", type=int, nargs="+", default=[], help="bass output indices; validated against the graph and descriptor")
    parser.add_argument("--preset", type=Path, help="active-speaker preset JSON for shared cardioid bass detection")
    parser.set_defaults(func=_cmd_replay)
    levels = sub.add_parser("dsp-levels", help="read digital bass-band levels from an exact native render (laptop)")
    levels.add_argument("manifest", type=Path, metavar="<dsp_replay.json>", help="the manifest dsp-replay wrote beside its render")
    levels.add_argument("--raw", type=Path, required=True, help="copied output.f64le")
    levels.add_argument("--window-s", type=float, nargs=2, required=True, metavar=("START", "STOP"),
                        help="the window to read, in seconds of the render")
    levels.add_argument("--out", type=output_path, help="artifact path; stdout (-) is retired (ADR-0356)")
    levels.set_defaults(func=_cmd_levels)


def _cmd_levels(args: argparse.Namespace) -> int:
    def levels():
        manifest = json.loads(args.manifest.read_text())
        if 'bass_attribution' in manifest:
            from jasper.active_speaker.diagnosis.replay.bass import bass_replay_levels  # lazy: laptop native bass comparison
            return bass_replay_levels(manifest, args.raw, tuple(args.window_s))
        return replay_levels(manifest, args.raw, tuple(args.window_s))
    payload = stage(EXIT_UNREADABLE, _ROUND_TOOL_ERRORS, levels)
    spec = ARTIFACT_BY_VIEW[args.command]
    written = _write(payload, args.out, args.manifest.parent / spec.artifact, schema=spec.schema)
    return answer(args.command, schema=spec.schema, subject={}, parameters={"window_s": payload["window_s"]},
                  out=written, channels=payload["channels"], line=f"dsp-levels -> {written}")
