# ADR-0475: The corner table prices the tune that the driver fit would make at each corner

- **Date:** 2026-12-11
- **Status:** Accepted
- **Amends:** [ADR-0469](0469-the-first-speaker-round-prices-the-crossover-corner.md) decision 1 (the trims of a
  row, and "no driver filter")

Part of the tuning toolbox rebuild (issue #6400).

## Context

`jts-tune fit topology` gives one row for each crossover corner
([ADR-0469](0469-the-first-speaker-round-prices-the-crossover-corner.md)). A row was "the tune that would play if
only the crossover changed": the base's trims, the base's timing and no driver filter.

Two walks with a fresh agent, on a first session, ended the same way: `flatness_db` was about 10 dB in every row,
and the agent chose the corner from the other columns. A read of the code at `56b239b4f` with a throw-away
prototype on the walk's round found the cause:

- In a first session the base is the declared tune. Its trims are datasheet and operator numbers
  ([ADR-0466](0466-driver-level-trims-have-one-solver-and-the-solver-never-writes.md) decision 4). Nothing has
  measured them. On the walk's round they were about 19 dB from the balance that the takes show. The step in
  level between the two drivers filled the column.
- The driver filters alone do not repair the column. On a copy of that round whose gated curves hold the
  round's crossover, as a real round's do, the default driver fit with the base's trims moved the column by
  0.1 to 0.5 dB.
- With the trims that the solver gives after that fit, the column on that copy went from 2.4 dB at the best
  corner to 6.9 dB at the worst.

So a row priced a tune that no engineer would save: a new corner with levels that nobody matched. Since
[ADR-0474](0474-the-driver-fit-fits-at-the-corner-the-tune-will-have.md) the driver fit can fit at any corner
from the same round, with its trims, by exact filter math.

A second test round, built apart with a woofer peak at 3 kHz and a base 15 dB off the takes' balance, gave the
same picture on the built code: 6.9 to 11.6 dB in the old column, 0.9 to 2.1 dB in the new one, flattest at the
corner where the base's timing puts the drivers in phase.

These numbers come from test rounds. The real rounds in the bank do not load under today's code (no backward
support), so no real round has confirmed them.

## Decision

1. **A row is the tune that `fit driver` would make at that corner.** The crossover at the row's corner; the
   driver filters of the default brief, fitted at that corner; the trims that the one solver gives after that
   fit; the base's timing. No delay is fitted for a row, as before.
2. **One owner.** The table calls the function that `fit driver` calls: the same brief defaults, the same judge
   (the protection floor's tests included), the same fit, the same trim solver. The filters reach the predicted
   sum through the one owner of a filter chain's response. There is no second fit, no second solver and no
   second sum.
3. **One take.** A row is fitted on the kept take whose curves the row sums. `fit driver` shows the trims over
   all kept takes with their spread; a row does not.
4. **A row that cannot be fitted or solved has null sum columns** and one advisory with the cause. It never
   falls back to the base's trims: one column holds one model.
5. **`error` does not change.** It is the model with the crossover, the trims and the timing that the timing take
   played, and no driver filter, against the measured sum.
6. **The trims stay the model's pin** (ADR-0466). The table reads the solved trims for its forecast and writes
   nothing. The default of `fit driver` stays `"keep"`. The ready call that `fit topology --out` prints for the
   driver fit carries `"trims":"solve"`, so that call makes the tune that the row priced. The model drops that
   brief to keep the base's trims, and the Skill says that the tune is then not the row's. (A walk on the built
   code, with a ready call that kept the trims, lost three calls there.)
7. **`reverse_null_db` says its sign and its scale** where the Skill explains it. It is the depth of the notch at
   the corner with the tweeter reversed, positive for a notch. With matched levels the depth is about
   −20·log10(sin(φ/2)) for a phase gap φ between the drivers: 10 dB and more means that the drivers add in phase
   (within about 40 degrees); about 3 dB means 90 degrees apart. The Skill also says that a low `flatness_db` is
   a flat sum.

## Why

- The question at this step is "what can each corner give". The answer needs matched levels and corrected
  drivers, because every tune that follows has both.
- Predict what is linear. The fit, the trims and the sum are linear and exact on the round's curves.
- One owner per concern. The table forecasts with the function that makes the tune, so the forecast and the
  next call cannot drift apart.

Not chosen:

- **A second flatness column with the base's trims.** Two models in one table. The difference between them is
  the trims, and `fit driver` shows the base's trim beside the solved one. A reasonable person might keep this
  column; it is cut.
- **A level fit inside the score.** It is a second trim solver (ADR-0466 decision 1).
- **The driver filters with the base's trims.** Measured: the column stays flat.

## Consequences

- `flatness_db` and `reverse_null_db` change their meaning. No record, digest or fingerprint stores them.
- The table costs one driver fit for each row. On a laptop a row costs about 37 ms more, so a ladder of 9 rows
  adds about 0.3 s; a Raspberry Pi 5 is about 1.8 times slower. The take's records are read once for the table.
- On a speaker with a tuned base, a row no longer says "only the crossover changed". It holds the solver's
  trims. On one real speaker those were 4 dB from the tuned trims and moved by 4.4 dB from take to take
  (ADR-0466). All rows share one take, so a comparison between rows holds; the absolute number carries that
  doubt. `error` still says how good the model is on the sum that played.
- A corner that the woofer's measured span does not reach gets null sum columns. Before, it got a number with
  the base's trims.
- In ADR-0469 these sentences no longer hold: in decision 1, "the base's trims" and "No trim is solved"; in the
  consequences, "The trims … of a row are the base's". The rest of ADR-0469 stands: the ladder, the door, the
  travel column, the model's error, no rank and no winner.
- The owed hardware check (#6407) compares a row with a played tune that has the solved trims pinned.
- Still a follow-up: `check --preview` from the first round, for a document's own trims and filters, through the
  same owner.
