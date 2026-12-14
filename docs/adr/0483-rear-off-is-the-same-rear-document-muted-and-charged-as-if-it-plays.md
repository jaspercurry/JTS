# ADR-0483: Rear off is the same rear document, muted, and it is charged as if it plays

- **Date:** 2026-12-14
- **Status:** Accepted. Amends [ADR-0385](0385-the-program-charge-is-the-emitted-graphs-peak-with-one-margin.md)
  (the charge of a graph whose rear stage is muted). Relates to
  [ADR-0480](0480-the-rear-document-holds-only-what-the-stage-plays.md) and
  [ADR-0481](0481-one-rear-document-drives-the-rear-stage-of-every-side.md).

Part of the cardioid plan (issue #6464).

## Context

"Rear off" is needed in three places: the seat trial's rear-off reference, the timing take, and the
On/Off listening switch on the page. Each made it its own way: one edited the document, one edited
the applied graph's YAML, and the readers asked "is the rear silent" with their own tests.

Rear off is a reference for a comparison. A reference must differ from the tune in the rear woofer
only. It did not: the headroom charge read the muted graph's true peak. For a rear stage whose
branch sum peaks over unity, the emitted "on" graph was charged and the emitted "off" graph was
not. Measured on the emitted mono graph:

| Document | On headroom gain | Off headroom gain, before |
| --- | --- | --- |
| Recipe branches, each with a +3 dB shelf at 16 kHz | -4.0 dB | 0.0 dB |
| Both branches full band, 0 dB, in phase, undelayed | -7.02 dB | 0.0 dB |

So "off" played the front woofer and the tweeter 4 to 7 dB louder than "on": a hidden confound in
every comparison against it. The listening switch did not have this fault, because it edits the
applied graph in place and keeps its headroom gain.

## Decision

1. **Rear off is the same rear document with `rear_muted: true`.** The stage stays in the graph and
   the direct path keeps its all-pass sections; only the rear outputs mute, on every side.
   `rear_calibration.rear_off` is the one function that makes it, and
   `rear_calibration.rear_is_silent` is the one predicate that reads it (`rear_muted`, or both
   branches muted).
2. **"No rear tune yet" is a different state.** A tune with no rear document has no stage; the base
   emitter keeps the unfitted rear output muted. Nothing here merges the two.
3. **The charge reads a muted rear stage as if it plays.** `program_headroom.program_peak` opens
   every rear stage's output gain (`rear_stage_gain_name(i, "output")`) before it evaluates. A muted
   branch stays muted: the document says that branch never plays. Every other mute stays as it is.
   The emitted "off" graph now has the "on" graph's headroom gain: -4.0 dB and -7.02 dB in the
   table above, where it was 0.0 dB.
4. **The listening switch edits the applied graph in place**, so On is the applied bytes and the
   switch needs no re-emit. A test holds its Off equal to the emitted Off of the same document.

## Consequences

- On and off of one document differ in one thing: the rear woofers' sound.
- The direction is the safe one: a muted rear never plays louder than before; the charge only goes
  up.
- The charge of a peaking rear-off graph moves, so its emitted bytes move. No speaker holds one.
- An applied rear-off tune plays at the level of the same tune with the rear on. Turning the rear
  back on changes no level.
- The timing take charges its muted rear stage as if it plays too, and the take composer's scope
  gain plays the front drivers at the tune's level. The recipe's document peaks under 0 dB, so its
  timing graph does not move. A hand-written stage that peaks again once the take drops the other
  layers makes the timing graph quieter (-2.07 dB on the woofer and -2.53 dB on the tweeter for the
  full-band test document, where they were +0.54 and +0.08 dB). That costs a little signal-to-noise;
  one rule with no exception is worth more.
