# Speaker stage: crossover, timing, trims, linearization

All of this stage reads gated takes at the mark. A gated take is the only way
to split the speaker from the room. Judge the end result at the seat.

## Order: structure before response

1. Crossover corner and slope (section `topology`).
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

- `facts --stage speaker` shows `timing`: the fit of the measured sum, the
  timing saved when that round was banked (not the timing applied now), their
  difference, and the verdict with its reason. `status` and the `apply` answer
  show the applied tune. `timing.next_action`, when present, is a hint, not a
  call and not a gate.

Start the timing from `fit alignment --round <id>`. It writes the `alignment`
section and says where its delay comes from: the saved timing, else a fit the
commit rule passes, else the base. The rule: the fit's polarity `margin_db` must
be above its repeat `spread_db` (the two polarities differ by more than the
takes differ from each other), and the fit must stay in the seed's lobe. `held`
names the number that failed. A margin near the spread means the takes cannot
tell the two polarities apart: take one more speaker round at the mark before
you choose. Brief `{"use": "fit"}` takes the fit anyway; `check` then shows the
margin against the spread. A pin more than `spread_us` from the fit is an
advisory with both numbers. The delay-landscape view's axis is an offset in
each driver's own-peak frame, not a DSP delay: never pin its number.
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

Use the views that classify features and sweep the gate before you write the
brief. An unclassified feature is unknown, not harmless.

Start the driver filters from `fit driver --round <id>`. Its brief: `leave_hz`
for a feature that moves or cancels, `stop_at_db` at the repeat spread. If the
`trust` takes swing, take one more. `uncorrected_hz`: no filter is centred
there, and why. A neighbour still changes a left band by `left[].changed_db`;
if too much, edit that filter by hand. `held`: each filter cut short. Keep the
base's trims unless each `trim` spreads little against the change;
`"trims":"solve"` pins the solved pair. Review with `check`:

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
