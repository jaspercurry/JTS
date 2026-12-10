# Speaker stage: crossover, timing, trims, linearization

All of this stage reads gated takes at the mark. A gated take is the only way
to split the speaker from the room. Judge the end result at the seat.

## Order: structure before response

1. Crossover corner and slope.
2. Timing, polarity and trims.
3. Linearization filters, last.

Put the structure and the trims in one document. Filters fitted against another
alignment or crossover are void: refit them. Near the crossover a delay error
looks like a response error, and EQ fitted to the old timing hides it.

## Crossover

- The target is the acoustic slope: driver times filter. A fourth-order
  Linkwitz-Riley pair is in phase and 6 dB down each at the corner.
- No source gives a number for the corner. It is a trade: a lower corner
  strains the tweeter; a higher corner lets the woofer beam (narrow its
  coverage) before the hand-over. That trade is yours, with the person.
- The forecast for each corner and order shows what code can predict, at
  least the flatness of the sum. Judge the rest (null depth, beaming, tweeter
  strain, headroom) from the facts and the takes. Use the forecast to make a
  shortlist. Distortion is not linear: measure 2 or 3 finalists at a real level.
- A corner above the woofer's declared band asks the woofer to play where it
  beams and may break up (its cone stops moving as one piece). The answer shows
  the number and says whether code accepts it. A tweeter corner or slope below
  the declared one is refused.
- Do not make the sound power flat because the on-axis target is flat. A
  speaker's coverage narrows with frequency, so the two curves differ.
- Missing vertical spots cannot show vertical behaviour.

## Timing and polarity

Timing is geometry. Measure it once with confidence and keep it. Measure again
only after a driver moves or is replaced, the cabinet changes, or the crossover
moves far enough to need it. Leave timing out of a document unless the person
asked for a new reading or a value; the saved timing carries forward.

- `facts --stage speaker` shows `timing`: the timing saved when that round was
  banked (its delay, polarity and provenance), not the timing applied now.
  `status` and the `apply` answer show the applied tune. `verification` is the
  status of this round's check of it. `timing.next_action`, when present, is a
  label, not a call.
- Code commits the delay when the polarity margin is larger than the spread.
  Override only with a reason you can state.
- A geometric estimate from driver spacing is a first guess, not a measured
  delay.
- The null repeats once per period at the corner. Pick the one the geometry
  allows. A delay one period away can give a similar null.
- A low-passed impulse peaks late. Do not read the woofer's arrival from its
  peak.
- A deep reverse null proves a match at one frequency only. Check the sum over
  the whole crossover band.
- A shallow reverse null with a large level gap between the drivers is a level
  ceiling, not a timing error. The answer shows the null ceiling the gap allows.
  Read the gap before you blame timing.
- When the predicted sum and the measured sum differ, report it. Do not call a
  predicted delay confirmed.
- Never infer a summed delay or a polarity from driver magnitudes. Only the
  complex sum counts: equal magnitudes can still sum differently.

## Trims

- A trim from the maker's sensitivity is a first guess. It may describe the
  maker's cabinet or waveguide, not this one.
- Read whether a trim was measured, declared or pinned. A pin is carried
  intent, not a measurement.
- A filter chain carried from another round was shaped at that round's trim.
  Pin that trim, or refit the chain.
- A trim changes level. Filters change shape. Do not fix one with the other.

## Linearization

Speaker resonances are minimum phase, so a matched cut fixes both the level and
the ringing. Correct the driver, not the room or the take. Read only above the
trusted floor.

**Cut peaks. Leave dips.** A boost must be wide; a cut may be narrow. A broad,
low-Q peak can be heard at about a quarter of a dB. A narrow, high-Q peak can
need about 10 dB before it is heard. Both depend on the music. Cuts cost nothing. A boost spends headroom, which is
maximum loudness.

| What you see | What it likely is | What to do |
|---|---|---|
| Feature moves with the spot or the gate | Interference or a reflection | Leave it, or compare at another spot |
| Broad peak, stable at every spot, little excess group delay | The driver | Cut it |
| Deep dip with excess group delay, or it changes with the spot | Cancellation | Leave it; a boost spends headroom and gains little |
| Droop at every spot | The driver | A correction target; spend boost only here |
| Boost at one spot into a dip other spots lack | One spot's interference | Leave it; it harms the other spots |
| Measured gain smaller than the predicted boost | Level effect, limiter, or wrong frame | Check the level and the layers that played |
| Correction smaller than the repeat spread | Noise | Widen it, drop it, or take a repeat |

Use the views that classify features and sweep the gate before you write the
filters. An unclassified feature is unknown, not harmless.

Code places the driver filters; you write the brief and judge the result.
Start from `jts-tune fit driver --round <id>`. The answer prints the whole
brief it used: those fields are the knobs. Decide the brief from the facts:

- Where to leave the curve alone, and why: a feature that moves with the spot,
  or a cancellation. Put it in `leave_hz`.
- How much boost to allow. Spend boost only on a droop every spot shows.
- When to stop: a correction smaller than the repeat spread is noise.

Read the answer before the filters:

- `trust` shows the fit of each kept take. Do not sign a fit whose filters
  swing from take to take: take one more take first. With no spread, one
  sweep cannot show the noise.
- `uncorrected_hz` is where the fit left the curve alone, and why. It is not
  an error.
- `held` lists each filter that was shrunk or dropped, and its code.

You may edit the section by hand before `check`. Then review it with `check`:

- A filter that sits on its boost limit was sized by the limit, not by the
  speaker. Question it.
- Drop a filter whose effect is inside the repeat spread.
- A deficit in the summed crossover band cannot tell you which driver to boost.
  Fix each driver on its own curve.
- If a filter did what was predicted and the target is still missed, pushing it
  harder does not help. Look for another cause.
- Spread across spots near 1 dB or less over the crossover octave is a working
  cue for a sound crossover, not a pass mark.

To start the speaker stage over: `apply --reset speaker` (the person says yes
first). A speaker reset empties the driver filters, the blend and the timing;
the crossover corner and slope and the applied trims stay. Without
`--keep-timing` the saved timing is gone; only `apply --undo` brings it back.
The person hears the driver and blend corrections go off, and the driver
timing go back to the declared crossover's own values.

A saved speaker tune can be applied with no trial (the person says yes first).
Play a trial only when a measured comparison could change your choice; then
play the finalists in one round and apply the winner (the person says yes
before each). Re-do the room stage after the speaker tune changes.
