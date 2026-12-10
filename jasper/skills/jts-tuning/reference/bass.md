# Bass extension

The boost is a Linkwitz transform: it cancels the box's own corner and Q and
sets a new, lower corner and Q. A compressor on the boost path lets the boost
give way near clipping, and a limiter sits after it. The boost is designed with
the room fit, on the same seat takes. The room fit sits on top of the boost, so
choose the bass target before you accept a room fit.

## The one trade: how low against how loud

- For the same loudness, cone travel rises 4 times per octave down (12 dB per
  octave). Each step lower costs travel, amplifier voltage and headroom.
- Ask the person what they play and how loud. Deep bass at low volume and
  clean bass at party volume are different tunes.
- Bass depends on level. A take at one level shows that level only. Predict the
  boost shape; measure loud (the person says yes first), and have the person
  listen, for the limits.
- The person listens for pumping (the level breathing with the beat) on loud
  music with deep bass. Pumping means the boost gives way too often at that
  level: trade some depth (a higher target corner) for loudness.

## The box: where the source corner and Q come from

- The transform is a sealed-box tool. Check the declared box type
  (`enclosure_kind` in `facts --stage bass`) with the person. Below its port
  tuning a vented box's cone is unloaded; a sealed-box transform does not fit
  it, and a high-pass below the tuning is normal there. A box not declared
  sealed gets the advisory `bass_fit_assumes_sealed`: its fit is a shape, not
  a corner to cancel.
- `facts --stage bass` gives each take's `fit` (corner `source_hz`, `source_q`,
  `residual_db`, `band_hz`), the `spread` of the fits, and `limit` when a Q
  stands above the transform's bound.
- Every fit in a bass round is made on an in-room take: the room and the box
  together, and a room mode can show as a high Q. Seat fits have scattered
  widely between runs at one spot (corner 96 to 102 Hz, Q 1.03 to 1.88) where
  the near-field fit read 84 to 86 Hz at Q about 1.0. Prefer the box alone:
  a near-field take of a reference round (`nearfield/each`), fitted by
  `jts-tune view bass-alignment --round <round-id>`, given to `fit bass` as
  `"source": {"hz": ..., "q": ...}`.
- Read each fit's band and its error before you trust its corner and Q.
- After a new cabinet, fit the new box: new near-field takes, or the new seat
  base. An old near-field round never goes stale by itself, so it still looks
  current.

## The fit: what the engineer decides

`jts-tune fit bass --round <id>` prints the price list: the source corner and
Q, and the boost and reserve of each target a third of an octave apart. Pick
the target with the person (how deep against how loud) and the threshold from
the recipe below; the fit makes the section from both. Distrust a source from
a seat fit when the spread is wide or a Q is high: measure the box near field.

- Move `delta_highpass_hz` nearer the target to drive the cone less below
  20 Hz, at a little depth.
- Lower `detector_lowpass_hz` only where the chain already cuts above it.
- Read each take's diagnostics before you compare curves.

## Recipe: the compressor threshold

The threshold is where the boost starts to give way, in dBFS at the front
woofer output. Set it from the amplifier, not by ear.

1. Start from the lower of the limiter level (−1 dBFS) and the amplifier's
   clip point, both in dBFS.
2. Subtract the rear path's excess over the front in the deep bass, on a
   speaker with a rear woofer (the detector reads the front).
3. Subtract a margin for the envelope and the compressor's slope.
4. Check by a time-domain run of the bass block.

The number goes into the brief as `threshold_dbfs`.

Reference points from one build at 36 V: a bridged board (two amplifier chips)
started at about −15 dBFS; a single-ended board (one chip, clipping near
−6.5 dBFS) at about −21 dBFS. A new amplifier or supply changes only this
number.

To tell the boards apart, the person switches the power off and measures
between the "−" terminals of two channels: open means bridged, 0 ohm means
single-ended.

## Done

Play the bass finalists at the seat in the same visit as the room finalists.
Keep the tune when the person hears depth without pumping at their loudest
normal level.
