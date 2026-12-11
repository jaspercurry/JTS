# Speaker stage: crossover, timing, trims, linearization

This stage reads takes at the mark; the driver fit gates them to split the
speaker from the room. Judge the end result at the seat.

## Order: structure before response

1. Crossover corner and slope (section `topology`).
2. Timing, polarity and trims.
3. Linearization filters, last.

Put the structure and the trims in one document. `fit driver` fits each driver
alone, in the band of the document's crossover (else the round's); `band_hz`
only narrows.

## Crossover

- The target is the acoustic slope: driver times filter. A fourth-order
  Linkwitz-Riley pair is in phase and 6 dB down each at the corner.
- No source picks the corner. It is a trade, yours with the person: a lower
  corner strains the tweeter; a higher corner lets the woofer beam (narrow its
  coverage) before the hand-over.
- `fit topology` prices each corner from the first round. A row is the tune
  `fit driver` makes there (default brief, solved trims) with the base's
  timing. Its ready call pins those trims (`"trims":"solve"`); with the
  base's trims it is not the row's tune. `fit driver` shows `base_db` (the
  tune's; on a new speaker, the datasheet's guess) beside `solved_db` (from the
  takes). Solved trims are relative (the louder driver cut to the quieter, none
  above 0 dB): 0.0 is the anchor, not a clip. Low `flatness_db` is a flat sum.
  `reverse_null_db` is the notch with the tweeter reversed: 10 dB or more means
  the drivers add in phase; about 3 dB, 90 degrees apart. `tweeter_travel_db`
  is tweeter strain; `error`: the model against the measured sum. Linear,
  one spot, on axis: measure 2 or 3 finalists (`branches/express`) at a real
  level.
- A corner above the woofer's declared band asks the woofer to play where it
  beams and may break up (its cone stops moving as one piece). A tweeter corner
  or slope below the declared one is refused. `status` shows today's driver
  data; `schema`, `fit` and `check`, the round's banked copy. After a setup
  change, measure a new round.
- Do not make the sound power flat because the on-axis target is flat. A
  speaker's coverage narrows with frequency, so the two curves differ.

## Timing and polarity

Timing is geometry. Measure it once with confidence and keep it. Measure again
only after a driver or the cabinet changes, or the crossover moves far. Leave
timing out of a document unless the person asked for a new reading or a value;
the saved timing carries forward.

- `facts --stage speaker` shows `timing`: the fit, the timing saved at banking
  (`status` shows the applied one), their difference, and the verdict and why.
  `timing.next_action` is a hint, not a call.
- Start timing from `fit alignment --round <id>`; `held` says why the rule holds
  a fit. A margin near the spread cannot tell the polarities apart: measure
  again at the mark before you pin with `{"use": "fit"}`. The delay-landscape
  axis is an offset, not a DSP delay.
- A geometric estimate from driver spacing is a guess, not a measured
  delay.
- The null repeats once per period at the corner. Pick the one the geometry
  allows. A delay one period away can give a similar null.
- A low-passed impulse peaks late. Do not read the woofer's arrival from its
  peak.
- A deep reverse null proves a match at one frequency only. Check the sum over
  the crossover band.
- A shallow reverse null with a large level gap between the drivers is a level
  ceiling, not a timing error. The answer shows the null ceiling the gap allows.
  Read the gap before you blame timing.
- When the predicted and measured sums differ, report it. Do not call a
  predicted delay confirmed.
- Never infer a summed delay or a polarity from driver magnitudes. Only the
  complex sum counts: equal magnitudes can still sum differently.

## Trims

- Read whether a trim was measured, declared or pinned. A pin is carried
  intent, not a measurement.
- A filter chain carried from another round was shaped at that round's trim.
  Pin that trim, or refit the chain.
- A trim changes level. Filters change shape. Do not fix one with the other.

## Linearization

Speaker resonances are minimum phase, so a matched cut fixes the level and
the ringing. Correct the driver, not the room or the take. Read only above the
trusted floor.

**Cut peaks. Leave dips.** A boost must be wide; a cut may be narrow. A broad,
low-Q peak can be heard at about a quarter of a dB. A narrow, high-Q peak can
need about 10 dB. Both depend on the music. Cuts cost nothing. A boost spends
headroom, which is maximum loudness.

| What you see | What it likely is | What to do |
|---|---|---|
| Feature moves with the spot or the gate | Interference or a reflection | Leave it, or compare at another spot |
| Broad peak, stable at every spot, little excess group delay | The driver | Cut it |
| Deep dip with excess group delay, or it changes with the spot | Cancellation | Leave it; a boost gains little |
| Droop at every spot | The driver | A correction target; spend boost only here |
| Boost at one spot into a dip other spots lack | One spot's interference | Leave it; it harms the other spots |
| Measured gain smaller than the predicted boost | Level effect, limiter, or wrong frame | Check the level and the layers that played |

`view classify-features` needs trial or lateral takes; `view sweep`, two spots.
Unclassified features are unknown, not harmless.

Start the driver filters from `fit driver --round <id>`. Its brief: `leave_hz`
for a feature that moves or cancels, `stop_at_db` at the repeat spread. If the
`trust` takes swing, take one more. `uncorrected_hz`: no filter is centred
there, and why. A neighbour still changes a left band by `left[].changed_db`;
if too much, edit that filter by hand. `held`: each filter cut short. Keep the
base's trims unless each `trim` spreads little against the change. Review
with `check`:

- A deficit in the summed crossover band cannot say which driver to boost.
  Fix each driver on its own curve.
- If a filter did what was predicted and the target is still missed, more of
  it does not help. Look for another cause.
- Spread across spots near 1 dB or less over the crossover octave is a
  cue for a sound crossover, not a pass mark.

To start the speaker stage over: `apply --reset speaker`. A speaker reset
empties the driver filters, the blend and the timing; the crossover corner
and slope and the applied trims stay. Without `--keep-timing` the saved timing
is gone; only `apply --undo` brings it back.
The person hears the driver and blend corrections go off and the timing
return to the declared crossover's.

A saved speaker tune can be applied with no trial. Play a trial only when it
could change your choice; then play the finalists in one round and apply the
winner. The person says yes before each sound and apply. Redo the room stage
after the speaker tune changes.
