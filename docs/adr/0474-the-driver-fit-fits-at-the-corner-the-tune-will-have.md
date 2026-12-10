# ADR-0474: The driver fit fits at the corner the tune will have

- **Status:** Accepted
- **Date:** 2026-12-10
- **Deciders:** the architect of the tuning toolbox rebuild (#6400)
- **Relates to:** [ADR-0469](0469-the-first-speaker-round-prices-the-crossover-corner.md) (the corner table, which already moves the corner in the same
  curves), [ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md)

## Context

A speaker round measures each driver alone, through a neutral graph: no crossover, no trims, only the
confirmed protection. The driver is swept over its declared band, not over the band of a crossover. The
analysis then puts the round's crossover into each driver's curve by computation (the measured response,
times the crossover's transfer function, divided by the protection's). So the curve that the driver fit
reads holds the round's crossover, and that crossover divides out exactly.

The corner table (`fit topology`, ADR-0469) uses this: it divides the round's crossover out and puts each
candidate corner in. The driver fit did not. It fitted each driver in the band of the crossover that the
round was measured with, whatever corner the document held. A wider `band_hz` in the brief changed nothing,
because a brief's band can only narrow the fit. No answer said so.

In a walk with a fresh agent, the agent chose a new corner from the corner table (2500 Hz to 3150 Hz) and
ran the driver fit on the same document. The fit stopped at the old band's top (2825 Hz). The woofer now
plays to about 3570 Hz, and a peak of the woofer sat in the gap, with no filter and no word. The Skill page
said that a wider band needs a new round. That stated a limit of the code as a limit of the evidence.

## Decision

1. **The driver fit fits at the corner the tune will have.** When the document that `fit driver` writes into
   (`--out`) holds a topology section, the fit uses that corner and order. When it holds none, the fit uses
   the same source as before.
2. **The curve moves with the corner.** When the corner that the fit uses is not the corner that the round's
   analysis put into the curves, the fit divides the round's crossover out of each driver's curve and puts
   the new one in. It uses the same function as the corner table. One computation has one owner.
3. **Same corner, same answer.** When the two corners are equal, the fit's answer does not change by one
   byte.
4. **The evidence still limits the fit.** The fit's band follows the new corner, and it still ends where
   the driver's curve falls away or the sweep ends. A brief's `band_hz` still only narrows.
5. **The answer names the corner when it moved.** When the fit used a corner that is not the round's
   measured one, the answer says which (`fitted_at`).
6. **The doors do not change.** A corner below the crossover floor, a boost below a protection floor and
   every other rule are judged as before, on the document.

## Alternatives considered

- **An advisory only** ("the fit used the measured corner; the document's corner asks for a wider band").
  It tells the model about a gap that the code can close with the evidence it has. Rejected: predict what is
  linear.
- **A new round after each corner change.** The person moves the microphone again for a number that the
  round already holds. Rejected for the same reason.
- **A corner in the fit's brief.** Two places could then name the corner. The document is the prescription;
  the fit reads the corner from it.

## Consequences

- The model can choose a corner from the corner table and fit the drivers for it in the same sitting, with
  no new measurement. The first play of the new tune still gets its check by a take, as before.
- A fit for a moved corner is a prediction: the crossover's filters are exact, and the driver's own response
  is the measured one. Where a driver was not swept, or its curve has fallen away, the fit does not reach.
- For a corner moved down, the tweeter's curve below its protective high-pass is noise divided by a small
  number. The fit does not use it: its band ends with the evidence, and the doors refuse a boost below the
  floor.
- The level trims that the fit proposes are solved at the corner the fit used.
