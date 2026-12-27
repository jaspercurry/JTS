# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What a banked round holds to price a crossover corner with (ADR-0469)."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import numpy as np

from jasper.active_speaker.crossover.analysis_priors import configured_crossover_transfers
from jasper.active_speaker.crossover.corner_rank import BankedPair, Corner, model_error_db
from jasper.active_speaker.crossover.summed_alignment import reference_from_graph
from jasper.active_speaker.declaration.commission_preset import resolve_commission_preset
from jasper.active_speaker.declaration.crossover_preview import build_crossover_preview
from jasper.active_speaker.declaration.draft import design_draft_view
from jasper.active_speaker.drivers.round_fit import kept_driver_takes
from jasper.active_speaker.takes.curves import parse_curve_complex, take_curve
from jasper.active_speaker.takes.manifest import view_sets
from jasper.active_speaker.takes.pose_curve import WINDOW_UNGATED
from jasper.active_speaker.takes.round_inputs import default_take
from jasper.active_speaker.tune.section_rules import advise
from jasper.audio_measurement.response.series_stats import magnitude_db
from jasper.output.topology import OutputTopology

#: The round kept no timing take with a banked sum to score the table's model against.
TABLE_NO_MEASURED_SUM = "corner_table_no_measured_sum"


class RoundTuneUnreadable(Exception):
    """The design draft that the round banked compiles no crossover."""


class NoCornerTake(Exception):
    """No kept driver take holds both ungated curves: ``kept`` of the driver sets' ``takes`` kept."""

    def __init__(self, kept: int, takes: int) -> None:
        super().__init__(kept, takes)
        self.kept, self.takes = kept, takes


def round_preset(draft: Mapping[str, Any]) -> tuple[Any, Corner]:
    """The preset MEASURE composed into the round's driver curves: the crossover compiled from the design draft the
    round banked, by the function the measurement used (``plan.speaker_inputs.resolve_conductor_context``)."""
    try:
        topology = OutputTopology.from_mapping(draft.get("topology"))
        preset = resolve_commission_preset(topology, build_crossover_preview(
            design_draft_view(draft, topology=topology)))
        region, = preset.crossover_regions
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise RoundTuneUnreadable(str(exc)) from exc
    return preset, Corner(float(region.fc_hz), int(region.order))


def corner_evidence(manifest: Mapping[str, Any], draft: Mapping[str, Any], set_id: str | None,
                    ) -> tuple[dict[str, tuple[Any, Any]], Mapping[str, Any], Any, Corner]:
    """Whether a round can price a corner, and what from: each kept driver take's ungated woofer and tweeter curves
    by take id, the default take of those, and :func:`round_preset` of the round's ``draft``. ``manifest`` is read
    with its records. Raises :class:`NoCornerTake` or :class:`RoundTuneUnreadable`."""
    kept, takes, _ = kept_driver_takes(manifest, set_id)
    held = {take["take_id"]: take for group in view_sets(manifest) for take in group["takes"] if take["take_id"] in kept}
    curves = {take_id: (w, t) for take_id, take in held.items()
              if (w := parse_curve_complex(take_curve(take, "woofer", WINDOW_UNGATED) or {})) is not None
              and (t := parse_curve_complex(take_curve(take, "tweeter", WINDOW_UNGATED) or {})) is not None}
    chosen = default_take(held[take_id] for take_id in curves)
    if chosen is None:
        raise NoCornerTake(len(held), takes)
    return curves, chosen, *round_preset(draft)


def model_error(manifest: Mapping[str, Any], pair: BankedPair, measured_fc_hz: float, anchor_us: float | None,
                preset: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The table's model against the measured sum of the round's kept timing take, through the chain it played."""
    take = default_take(take for group in manifest.get("sets", ()) if group.get("capture_basis", {}).get("graph_scope") == "timing"
                        for take in group["takes"] if take.get("selected") and take_curve(take, "summed", WINDOW_UNGATED))
    graph = ((take or {}).get("provenance") or {}).get("graph", {}).get("config")
    parsed = parse_curve_complex(take_curve(take, "summed", WINDOW_UNGATED, required=True)) if take and graph else None
    configured, polarity = configured_crossover_transfers(preset)
    played = None if parsed is None else reference_from_graph(
        parsed[0], magnitude_db(parsed[1]), graph,
        output_channels=preset.channel_map.primary_index_by_role, configured_response_by_role=configured,
        configured_polarity_by_role=polarity, band_hz=(parsed[2][0], np.inf), played=True)
    if take is None or played is None:
        return {"sum_rms_db": None}, [advise("topology", TABLE_NO_MEASURED_SUM, {"take": (take or {}).get("take_id")},
                                             0, 1, "takes").to_dict()]
    if anchor_us is None:
        return {"sum_rms_db": None}, []
    return {"sum_rms_db": round(model_error_db(pair, measured_fc_hz, anchor_us, played), 2), "take": take["take_id"]}, []
