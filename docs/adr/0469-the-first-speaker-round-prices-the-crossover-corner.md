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

- Each driver's banked curve is complex (magnitude and phase), with the round's crossover composed in by exact
  filter math: `S = M·C_round/P` (the measured response, the crossover that the round was run with, the
  protection filter that played). `C_round` carries the polarity of the round's own tune. It can differ from
  the crossover of the base that a later document builds on.
- Both drivers are segments of one recording. The round banks the gap between their arrivals
  (`anchor_delay_us`) and, when the timing fit is committed, one delay and one polarity
  ([ADR-0464](0464-driver-timing-has-one-estimator.md)).
- The pieces that compose a sum are pure functions that exist: the exact crossover response, the branch sum,
  the overlap band, the transfer of the chain that a take played.

A replay on one real round (numbers only) predicted the timing take's measured sum from the driver curves of the
same round, with the crossover, the trims and the timing that the timing take played (the delay in whole
samples, as the speaker plays it): over the overlap band the error was 0.19 dB median, 0.36 dB at the 90th
percentile and 0.50 dB at most (one sixth octave, after one level offset, ungated curves, a take with no
timeline slip). Two takes that the record marks as slipped were wrong by up to 8.4 dB (a slipped take is never
kept, so no fit reads one). Curves with a separate gate per driver were wrong by 5 to 10 dB. With the trims that
the solver gives for that take in place of the played trims (4 dB apart on that round), the same prediction was
much further from the measured sum (2.6 dB at the 90th percentile in one run): the model is right about the sum
that played, and a solved trim is a different tune. No measured sum at a second corner exists yet, so the
forecast for another corner rests on the filter math, which is exact, and on nothing measured.

An older automatic corner chooser (`fc_selector.py`) was deleted in 2026-08 because the corner is the
engineer's decision. This ADR does not bring it back.

## Decision

1. **A table, from the first round.** `jts-tune fit topology --round <id>` gives one row for each crossover
   corner on a ladder (and each order asked for). A row is the tune that would play if only the crossover
   changed, predicted on the round's own driver curves:
   - each curve is moved to the row's corner by exact filter math, `S·C_row/C_round`. Both transfers come from
     the one owner of a tune's crossover, each with its own tune's polarity. `C_round` is compiled from the
     design draft that the round ran with (a banked round: its own banked copy; a round that is still open: the
     current draft), never from the base;
   - the level trims and the timing are the ones the composition would use for a document that changes only
     the `topology` section: the base's trims, and the timing that carries forward, with the delay as the
     speaker plays it (whole samples).

   No trim is solved and no delay is fitted for a row.
2. **Metrics, no rank, no winner.** A row carries numbers only: the flatness of the predicted sum over the
   corner's overlap band, the depth of the predicted reverse null at the corner, the tweeter's cone travel for
   the same loudness against the base crossover (filter math: travel falls 12 dB per octave above the tweeter's
   resonance, and the number holds only above that resonance). A metric with no measured data under it is
   null. Code does not order the rows by merit, does not mark a best row and does not recommend. The model
   picks; `check` judges the section as before. The level balance is not a column: the driver fit shows the
   solved trim against the base's trim, and a trim changes only by the model's pin
   ([ADR-0466](0466-driver-level-trims-have-one-solver-and-the-solver-never-writes.md)).
3. **The table shows its own error, and never guesses.** The answer carries how far the table's own model, on
   the same curves as the rows, is from the measured sum of this round's timing take, with the crossover, the
   trims and the timing that the take played.
   - With no timing take that banked a sum, the error is null and one advisory names the cause.
   - With no banked gap between the drivers' arrivals, a sum cannot be predicted: the rows keep the travel
     only, and one advisory names the cause.
   - With no kept driver take the call refuses as the driver fit does.
   - When that draft is missing, cannot be read or holds no crossover, the call refuses; it never guesses.
4. **Linear, one spot, on axis.** The table predicts what is linear at the microphone's spot. It says nothing
   about distortion, power handling or the response off axis. Those are measured for the finalists
   (`branches/express`), as before. `check --preview` stays the measured forecast and is not changed here.
5. **The door is not changed.** The ladder starts at the crossover floor that `check` enforces
   ([ADR-0468](0468-the-contract-that-schema-prints-is-the-contract-that-check-judges.md)) and ends at the
   advisory ceiling or, with no declared ceiling, at the lower top edge of the two drivers' measured bands. The
   base's own corner is always a row, also when it is below the floor: it is the
   reference, not a choice, and the door does not judge it. A corner that the brief asks for goes through the
   door: below the floor it is refused by the door's own code; above the advisory ceiling it is a row with the
   advisory.
6. **`fit topology --brief '{"fc_hz": …}' --out <document>` writes the `topology` section.** It is the same
   section that a hand-written document holds, and the same door judges it.

## Consequences

- The first round answers "what does each corner cost" with no extra microphone move.
- A corner far from the round's corner is predicted through a part of a driver's band where the round's
  crossover was steep. The math is exact, but the measurement there has less signal. A corner that the brief
  asks for outside the band where both drivers were measured gets null metrics.
- The trims and the timing of a row are the base's. A tune at a new corner needs a round at that corner before
  its trims and its timing are fitted.
- One hardware check is owed and is listed for the owner's session (#6407): play a saved tune at a second
  corner, measure the sum, and compare it with the row that the table gave before.
- Follow-ups, not in this decision: the driver fit follows the document's corner; `check --preview` from the
  first round through the same owner; measured distortion near the corner as a column.
