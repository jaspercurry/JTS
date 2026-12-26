# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The level each take of a run plays at: the run's fader, a take's own probe, a branch take's probes, and retakes."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping, Sequence

from jasper.active_speaker.plan.programs import PoseLevel, run_level
from jasper.active_speaker.plan.spec import MeasureSpec, branch_probes
from jasper.active_speaker.plan.stimuli import probe_fader_db, run_fader_db
from jasper.active_speaker.refusals import TakeVerdict
from jasper.active_speaker.run.retakes import LEVEL_RETAKES
from jasper.active_speaker.run.schedule import run_probe_index
from jasper.audio_measurement.stimulus.program import KIND_SWEEP, ExcitationProgram

#: dB a branch take's sum plays under the lower of its branches' levels: two
#: branches in phase read at most 6 dB over the louder one alone (ADR-0403 §3).
BRANCH_SUM_MARGIN_DB = 6.0


@dataclass(frozen=True)
class Work:
    """One planned take, as the executor plays it."""

    spec: MeasureSpec
    stop: Mapping[str, Any]
    pose_index: int
    config: int
    size: int
    entry: Any
    #: The rule this take is levelled and graded by; ``None`` plays at the fader or carries its set's level.
    pose_level: PoseLevel | None
    #: The take whose landed level this take's set shares (``run.stops.level_sets``).
    level_set: int | None


def _first_play(spec: MeasureSpec) -> MeasureSpec:
    """A branch take that finds its level plays its first branch's probe first (ADR-0403 §3)."""
    return next(iter(branch_probes(spec)), spec)


def _relevelled(spec: MeasureSpec, played: ExcitationProgram, probes: Sequence[float], peak_db: float) -> MeasureSpec:
    """A branch take's level retake to the new peak its assessment names, from what
    each segment played (ADR-0407). A cut lowers every segment by what the peak
    moves, even one its ceiling held. A raise lifts each by that much, never over its
    own probe's level (the sum's: 6 dB under the lower), and lifts nothing when the
    peak played under what it asked, held at its ceiling."""
    alone = {segment.role: segment.gain_db for segment in played.stimulus_segments() if segment.kind == KIND_SWEEP}
    plays = [*(alone[target] for target in spec.branch_target_ids), played.segment("sweep_verify").gain_db]
    assert spec.level_dbfs is not None
    asked = [*spec.branch_levels_dbfs, spec.level_dbfs]
    loudest = max(range(len(plays)), key=plays.__getitem__)
    shift = peak_db - plays[loudest]
    if shift > 0.0:
        held = plays[loudest] < asked[loudest] - 1e-6
        tops = [*probes, min(probes) - BRANCH_SUM_MARGIN_DB]
        moved = [play if held else min(play + shift, top) for play, top in zip(plays, tops)]
    else:
        moved = [play + shift for play in plays]
    return replace(spec, level_dbfs=moved[-1], branch_levels_dbfs=tuple(moved[:-1]))


class TakeLevels:
    """What each take of ``work`` plays next (``playing``), and the ``fader`` it plays at.

    A run finds its fader with a probe of its first summed take that plays at the run's fader (``probe_at``),
    before the first take of that take's placement, banked as that take's attempts. Until then only takes that
    level themselves play, at the probe fader; no plan places a take at its fader first. The fader held is the
    one the probe solves, never above the level the plan states (ADR-0403 §4, ADR-0432). ``run`` is the
    manifest's own level row: this class writes in it the fader held and where that came from.
    """

    def __init__(self, work: Sequence[Work], *, caps_dbfs: Mapping[str, float] | None, level_db: float | None,
                 run: dict[str, Any]) -> None:
        self._work, self._caps, self._asked, self._run = work, caps_dbfs, level_db, run
        self.fader = level_db
        self.playing = [_first_play(item.spec) for item in work]
        #: Takes of a set that found no level: they play at none, never at the run's fader (ADR-0361 §3).
        self.unlevelled: set[int] = set()
        self.probe_at: int | None = None
        self._probe_start: int | None = None
        #: Each branch take's probe answers so far, each branch set's probe levels, and a branch
        #: take's next levels after its own level retake.
        self._branches: dict[int, list[float]] = {}
        self._set_probes: dict[int | None, tuple[float, ...]] = {}
        self._relevelled: dict[int, MeasureSpec] = {}
        if not caps_dbfs:
            return
        self._hold(probe_fader_db(caps_dbfs), "probe_fader")
        run["probe_fader_db"] = self.fader
        self.probe_at = run_probe_index([(item.spec.graph_scope, item.level_set is not None) for item in work])
        if self.probe_at is not None:
            pose = work[self.probe_at].pose_index
            self._probe_start = next(index for index, item in enumerate(work) if item.pose_index == pose)
            self.playing[self.probe_at] = replace(work[self.probe_at].spec, level_probe=True)
            run["level_db"] = None

    def _hold(self, found_db: float, source: str) -> None:
        self.fader = found_db if self._asked is None else min(found_db, self._asked)
        self._run.update(level_db=self.fader, source=source if self.fader == found_db else self._run["level_source"])

    def _rest_of_set(self, offset: int) -> Iterable[int]:
        return (index for index in range(offset + 1, len(self._work))
                if self._work[index].level_set == self._work[offset].level_set)

    def first(self, offset: int) -> int:
        """The take to play at ``offset``: the run's probe before the first take of its placement."""
        return self.probe_at if self.probe_at is not None and offset == self._probe_start else offset

    def placed(self, offset: int) -> int:
        """The take whose placement ``offset`` plays at: the run's probe takes the first of its own."""
        return self._probe_start if self._probe_start is not None and offset == self.probe_at else offset

    def rule(self, offset: int) -> PoseLevel | None:
        """The rule the next play of ``offset`` is levelled and graded by."""
        item = self._work[offset]
        return run_level(item.stop["pose"]["kind"]) if offset == self.probe_at else item.pose_level

    def new_placement(self, pose_index: int) -> None:
        """Each take there that levels itself starts at its probe again (ADR-0365)."""
        for index, item in enumerate(self._work):
            if item.pose_index == pose_index and item.pose_level is not None:
                self.playing[index] = _first_play(item.spec)
                self._branches.pop(index, None)
                self._relevelled.pop(index, None)

    def retake(self, offset: int, peak_db: float) -> None:
        self.playing[offset] = (self._relevelled.pop(offset) if offset in self._relevelled
                                else replace(self.playing[offset], level_dbfs=peak_db))

    def found_fader(self, probe: ExcitationProgram, peak_db: float) -> int:
        """Hold the fader the probe found; the take the run plays from is the first of its placement (ADR-0403 §4)."""
        assert self._caps is not None and self.probe_at is not None and self._probe_start is not None
        solved = run_fader_db(probe, peak_db, self._caps)
        self._hold(solved, "probe")
        self._run["probe_level_db"] = solved
        self.playing[self.probe_at], self.probe_at = self._work[self.probe_at].spec, None
        return self._probe_start

    def answered(self, offset: int, record: Mapping[str, Any], verdict: TakeVerdict) -> TakeVerdict:
        """The retry a refused take asks for. A branch take probes each branch alone, then plays each alone at
        its own level and their sum under the lower one by what two in phase add; its own level retake then
        names the take's new peak (ADR-0407)."""
        if verdict.next not in LEVEL_RETAKES or verdict.next_gain_db is None:
            return verdict
        item, spec = self._work[offset], self.playing[offset]
        probes = branch_probes(item.spec)
        if spec in probes:
            found = self._branches.setdefault(offset, [])
            found.append(verdict.next_gain_db)
            if len(found) < len(probes):
                self.playing[offset] = probes[len(found)]
                return replace(verdict, next="retake_same", next_gain_db=None)
            self._set_probes[item.level_set] = tuple(found)
            self.playing[offset] = replace(item.spec, branch_levels_dbfs=tuple(found))
            self._relevelled.pop(offset, None)
            return replace(verdict, next_gain_db=min(found) - BRANCH_SUM_MARGIN_DB)
        if spec.branch_levels_dbfs:
            played = ExcitationProgram.from_dict(record["program"])
            moved = _relevelled(spec, played, self._set_probes[item.level_set], verdict.next_gain_db)
            self._relevelled[offset] = moved
            return replace(verdict, next_gain_db=moved.level_dbfs)
        return verdict

    def landed(self, offset: int) -> None:
        """The rest of an accepted take's set plays at the level it landed (ADR-0361, ADR-0403)."""
        if self._work[offset].pose_level is None:
            return
        played = self.playing[offset]
        for index in self._rest_of_set(offset):
            self.playing[index] = replace(self._work[index].spec, level_dbfs=played.level_dbfs,
                                          branch_levels_dbfs=played.branch_levels_dbfs)
            self.unlevelled.discard(index)

    def give_up(self, offset: int, spent: TakeVerdict) -> None:
        """The rest of the set of a take that spent its retries plays only at the last level solved for it, each
        branch alone at its own (ADR-0407), or not at all (ADR-0361 §3, ADR-0403)."""
        item, played = self._work[offset], self.playing[offset]
        pending = self._relevelled.pop(offset, played)
        if item.pose_level is None:
            return
        level = self._solved(offset, spent)
        for index in self._rest_of_set(offset):
            if level is None:
                self.unlevelled.add(index)
            else:
                self.playing[index] = replace(
                    self._work[index].spec, level_dbfs=level,
                    branch_levels_dbfs=tuple(map(min, played.branch_levels_dbfs, pending.branch_levels_dbfs)))

    def _solved(self, offset: int, spent: TakeVerdict) -> float | None:
        """The last level solved for a take that levels itself, never above the last it
        played; a branch take's needs both its branches' levels (ADR-0403 §3)."""
        probes, found = branch_probes(self._work[offset].spec), self._branches.get(offset, [])
        if len(found) < len(probes):
            return None
        solved = [self.playing[offset].level_dbfs, min(found) - BRANCH_SUM_MARGIN_DB if probes else None,
                  spent.next_gain_db if spent.next in LEVEL_RETAKES else None]
        return min((level for level in solved if level is not None), default=None)
