# Room stage

The room is measured where it is heard: at the seat (the listening place),
with the microphone at several seat spots around it, ungated, with the applied
speaker tune playing and bass and room off. The room fit and the bass boost are
designed together on the same seat takes. The room fit sits on top of the bass
boost, so choose the bass target before you accept a room fit.

## What a room can and cannot fix

- In a small room the room takes over from the speaker at about 200 to 300 Hz.
  Below that, modes (standing waves) make peaks and dips that EQ can treat.
  Above it, peaks and dips come from reflections and are not minimum phase: EQ
  cannot fix them, and EQ cannot fix the speaker's coverage.
- The room layer stops at a ceiling that code sets from the applied speaker
  tune's trusted floor. Above it the speaker stage owns the curve. The answer
  shows the ceiling and where it came from.
- The target is flat. "Boomy" or "thin" after the room stage is taste: it goes
  to the preference EQ, unless the facts show a mode the room fit left.

## Reading the seat facts

- The seat curve is the median, in dB, over the seat spots. It resists one odd
  spot. It is a trend, never a target for one spot.
- `facts` lists the features of the curve that `fit room` fits: each peak and
  dip at least 3 dB from its 0 dB, largest first. `db` is signed (a dip is
  negative), `width_octaves` is the half-depth width (0 is one bin), and
  `seats` of `n_seats` is how many spots show it.
- A feature most seat spots share is the room's. A feature one spot shows is
  that spot's.
- A large spread between seat spots supports less correction.
- Three seat spots make a noisy spread. With 0.3 m between them they act almost
  as one point below about 150 Hz.
- Near the low edge of the sweep, where the level is 10 to 15 dB down, one take
  can swing by about 4 dB.
- A long decay in one band marks a mode that rings. Late energy at a seat spot
  describes that modal decay, not early arrivals.

## Peaks: cut them

Room correction is mostly cuts. A boost must be wide; a cut may be narrow.

- Shape the cut to the feature. Read its band and width first.
- A peak wider than about half an octave is usually several modes side by side.
  One bell wide enough to cover it also takes 1 to 3 dB from the half octave on
  each side. Fit again with a narrower `q_range` so two or three bells share
  the band, check both, and compare the residual inside the band and in the half
  octave on each side. On one test cabinet two narrow bells cut a 47 to 67 Hz
  peak as deep as one wide bell, and the shoulders lost 0 to 1 dB instead of
  1 to 3 dB.
- A bell's skirt is electrical, so it is the same at every seat spot. A change
  next to the feature that differs between spots is noise or the room, not the
  filter.
- Filters that overlap add. Check the whole composed response.
- Let the correction fade toward the ceiling. Do not end it at a sharp edge.

## Dips: usually leave them

- A narrow or deep dip is a null: two paths cancel. No amount of boost fills
  it; the boost only spends headroom and harms the seat spots where the dip is
  absent. Each dip's `boost` cell is the boost rule's verdict: admitted, or
  the `reason` with its `value` against its `limit`. `dip_too_deep` and
  `dip_too_narrow` mark a likely null.
- A dip near the frequency the wall prior names comes from the wall behind the
  speaker. Boost does not fill it. A cardioid rear stage can. A seat dip is a
  front-wall dip only when the wall geometry is declared.
- Boost only a wide, moderate dip that every seat spot shows at about the same
  depth. Products disagree here: some add wide boosts at 100 to 300 Hz, some
  never boost. Above about 300 Hz, fix only broad trends.
- When in doubt, put the dip in the brief's `leave_hz` rather than boost into it.
- A boost into a dip that changes from spot to spot is a mistake even when the
  median looks good.

## The fit loop and a good result

Code places the filters; you write the brief and judge the result. Do not type
filters from the seat curves.

1. `jts-tune fit room --round <id>` fits with the default brief. The answer
   prints the whole brief it used: those fields are the knobs.
2. Read `predicted`, `advisories` and `notes`. Judge each filter against the
   facts on this page: a cut on a mode, no boost into a null.
3. Change the brief (`band_hz`, `boost`, `leave_hz`, `max_filters`, `q_range`,
   the caps) and fit again, or edit a filter in the document by hand.
4. `--out <file>` writes the whole document; `save` judges it and banks it.

The default brief cuts only. Ask for `"boost": "admitted"` only with a
`band_hz` that starts where the speaker plays: a dip below the speaker's own
low corner is its roll-off, which every seat shares, and it belongs to the bass
stage, not the room.

A good room result, predicted and then measured:

- The median residual is below the spread between seat spots.
- No boost goes into a dip that changes from spot to spot.
- Nothing is corrected above the ceiling.

A prediction can choose which document to play. It cannot prove the sound.
Play the base and the finalists at the same seat spots in one visit (the person
says yes first), then let the person listen.

## When the room must be redone

Refit the room after any speaker or cardioid change. An old room cut can
over-correct once a rear stage works: on one test cabinet a 6 dB cut at 106 Hz,
fitted before the cardioid, dug a 19 dB notch after the cardioid had already
flattened that peak. Cuts on a true room mode kept their value.
