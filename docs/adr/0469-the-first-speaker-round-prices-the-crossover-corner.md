# ADR-0469: The first speaker round prices the crossover corner

- **Date:** 2026-12-10
- **Status:** Accepted

Part of the tuning toolbox rebuild (issue #6400).

## Context

On the first speaker round (`speaker/mark`: each driver measured alone, then one timing take of the sum) the
agent must choose the crossover corner and order. A fresh agent that walked this with only the Skill and the CLI
reported: "Nothing gave a number for the crossover corner." It chose a corner from the floor and from the shape
of one driver's curve. The only forecast (`check --preview`) reads a take that holds each driver and the sum on
one clock, played through a saved tune. That take exists only after a second run.

A read of the code at `38c0a42e5` found that the first round already holds what a forecast of the sum needs:

- Each driver's banked curve is complex (magnitude and phase), with the base's crossover composed in by exact
  filter math: `S = M·C_base/P` (the measured response, the base crossover, the protection filter that played).
- Both drivers are segments of one recording. The round banks the gap between their arrivals
  (`anchor_delay_us`) and, when the timing fit is committed, one delay and one polarity
  ([ADR-0464](0464-driver-timing-has-one-estimator.md)).
- The pieces that compose a sum are pure functions that exist: the exact crossover response, the branch sum,
  the trim solver ([ADR-0466](0466-driver-level-trims-have-one-solver-and-the-solver-never-writes.md)), the overlap band.

A replay on one real round (numbers only) predicted the timing take's measured sum from the driver curves of the
same round, at the base corner, with the trims and the timing that the timing take played: over the overlap
band the error was 0.18 dB median, 0.85 dB at the 90th percentile and 0.98 dB at most (one sixth octave, after
one level offset, ungated curves, a take with no timeline slip). Two takes that the record marks as slipped
were wrong by up to 8.7 dB (a slipped take is never kept, so no fit reads one). Curves with a separate gate per
driver were wrong by 5 to 10 dB. With the trims that the solver gives for that take in place of the played
trims (4 dB apart on that round), the same prediction is 2.6 dB from the measured sum at the 90th percentile:
the model is right about the sum that played, and a solved trim is a different tune. No measured sum at a second corner exists yet, so the forecast for
another corner rests on the filter math, which is exact, and on nothing measured.

An older automatic corner chooser (`fc_selector.py`) was deleted in 2026-08 because the corner is the
engineer's decision. This ADR does not bring it back.

## Decision

1. **A table, from the first round.** `jts-tune fit topology --round <id>` gives one row for each crossover
   corner on a ladder (and each order asked for). A row is the tune that would play if only the crossover
   changed, predicted on the round's own driver curves: each curve is moved to the row's corner by exact filter
   math (`S·C_row/C_round`, where `C_round` is the crossover that the round composed into its curves); the
   level trims and the timing are the ones the composition would use for a document that changes only the
   `topology` section (the base's trims, and the timing that carries forward). No trim is solved and no delay is
   fitted for a row.
2. **Metrics, no rank, no winner.** A row carries numbers only: the flatness of the predicted sum over the
   corner's overlap band, the depth of the predicted reverse null at the corner, the tweeter's cone travel for
   the same loudness against the base crossover (filter math: travel falls 12 dB per octave above the tweeter's
   resonance). Code does not order the rows by merit, does not mark a best row and does not recommend. The
   model picks; `check` judges the section as before. The level balance is not a column: the driver fit shows
   the solved trim against the base's trim, and a trim changes only by the model's pin
   ([ADR-0466](0466-driver-level-trims-have-one-solver-and-the-solver-never-writes.md)).
3. **The table shows its own error.** The answer carries how far the table's own model, on the same curves as
   the rows, is from the measured sum of this round's timing take, with the crossover, the trims and the timing
   that the take played. With no timing take that banked a sum, the error is absent and one advisory names the
   cause. With no kept driver take the call refuses as the driver fit does. Code does not fall back to a guess.
4. **Linear, one spot, on axis.** The table predicts what is linear at the microphone's spot. It says nothing
   about distortion, power handling or the response off axis. Those are measured for the finalists
   (`branches/express`), as before. `check --preview` stays the measured forecast and is not changed here.
5. **The door is not changed.** The ladder starts at the crossover floor that `check` enforces
   ([ADR-0468](0468-the-contract-that-schema-prints-is-the-contract-that-check-judges.md)). A corner below the
   floor is refused by the door's own code. A corner above the advisory ceiling is a row with the advisory.
6. **`fit topology --brief '{"fc_hz": …}' --out <document>` writes the `topology` section.** It is the same
   section that a hand-written document holds.

## Consequences

- The first round answers "what does each corner cost" with no extra microphone move.
- A corner far from the base corner is predicted through a part of a driver's band where the base crossover
  was steep. The math is exact, but the measurement there has less signal. The ladder stays inside the band
  where both drivers were measured.
- One hardware check is owed and is listed for the owner's session (#6407): play a saved tune at a second
  corner, measure the sum, and compare it with the row that the table gave before.
- Follow-ups, not in this decision: the driver fit follows the document's corner; `check --preview` from the
  first round through the same owner; measured distortion near the corner as a column.
