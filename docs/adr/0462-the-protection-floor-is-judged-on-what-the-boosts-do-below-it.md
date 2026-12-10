# ADR-0462: The protection floor is judged on what the boosts do below it

- **Date:** 2026-12-09
- **Status:** Accepted. Extends
  [ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md): the driver door's hard limit
  gets a second test. The owner approved this change to a hard limit on 2026-12-09.

## Context

A driver with a protective high-pass (on a two-way speaker: the tweeter) has a declared floor. The
hard limit says: no boost below that floor. The driver door enforced it with one test: a boosting
filter whose corner frequency is below the floor is refused.

The strict check of the driver-door change found that this test has a gap. It looks at where a
filter is centred. It does not look at what the filter does. A filter centred at or above the
floor still lifts the range below it:

| Tweeter chain (floor 1600 Hz) | Gain below the floor |
|---|---|
| Low shelf at 1600 Hz, +30 dB | +30 dB at 20 Hz |
| Bell at 1600 Hz, Q 0.1, +30 dB | +30 dB at the floor, and wide below it |
| High shelf at 1600 Hz, +30 dB | +15 dB at the floor |

The door accepted all three, before and after the driver-door change. The protective high-pass
still attenuates, but with the low shelf the tweeter's filters add +25.3 dB at 800 Hz. The program
headroom charge takes back only a part of that (6.5 dB on the test speaker with its tweeter trim
of -3.5 dB; 10 dB with no trim). The charge does not close the gap: it is one attenuation for the
whole program, it follows the loudest channel, and the person turns the volume up again.

The second strict check found one more hole, in the first test itself. The test read the band of
the last target of a role. With a left and a right tweeter that declare different floors, a boost
below the stricter floor passed.

Three facts set the rule:

- Real tweeter chains are far from the gap. In the banked data of one speaker (18 different
  tweeter chains, 4 with a boost) the largest gain half an octave below the floor is +0.002 dB.
- The fit engine already obeys a rule for this. It refuses its own filter set when the gain of its
  boosts is above 0.5 dB anywhere outside the driver's band widened by half an octave
  (`SIGNIFICANT_GAIN_DB`, `STOPBAND_GAIN_MARGIN_OCTAVES`).
- A woofer with no declared protective high-pass uses a low shelf for ordinary work (baffle-step
  compensation). One banked woofer chain does exactly that.

## Decision

1. **The floor has two tests, and both refuse.** For a role with a declared protection floor:
   - (unchanged) a boosting filter whose corner frequency is below the floor is refused;
   - (new) the gain of the role's boosting filters together must not be above **0.5 dB** anywhere
     below **the floor ÷ √2** (half an octave below it). Cuts do not count.
2. **The new test needs no sampling grid.** Below the limit frequency, a bell centred above it and
   a high shelf only rise with frequency, and a low shelf only falls. So the door takes an upper
   bound from the ends of the range: the gain of each bell and high shelf at the limit frequency,
   plus the full gain of each low shelf. A bell centred below the limit frequency counts with its
   full gain: the first test refuses such a bell, and the second test does not rely on that. The
   door refuses when the sum is above 0.5 dB.
3. **The numbers are the fit engine's numbers.** The door reads the same two constants, and it
   judges boosts alone, as the fit engine does. One rule has one owner.
4. **A role's band is the band that all its targets share.** The first test now reads, for each
   role, the highest lower edge and the lowest upper edge across the role's targets. One filter
   chain drives all of them, so a boost must be inside every target's band. When one target's
   band cannot be read, or the targets share no band, the role has no band, and a boost on it is
   refused (`driver_passband_unavailable`).
5. **Both changes only add refusals.** No document that was refused is now accepted. The first
   test's code and its test rows do not change. For a role with one target, or with targets that
   declare the same band, its result does not change either.
6. **The refusal names the number.** It carries the role, the bound in dB, the limit (0.5 dB) and
   the frequency below which the limit holds. The document rules (`schema`) show the bound, so the
   model can keep clear of it before it writes.
7. **Scope: roles with a declared protection floor.** A role with no declared protective high-pass
   keeps today's rule. The door gets the floors from the declared protection, and the caller must
   pass them: there is no default that skips the test.

## Rejected

- **The composed chain, with cuts.** A first build judged boosts and cuts together on a set of
  sample points. A deep, narrow cut placed exactly on a sample point hides the gain beside it: the
  strict check built a chain that passed with +1.15 dB. More sample points move that gap; they do
  not close it. A test on the boosts alone has nothing to hide behind.
- **"Below the floor, the chain never rises above its gain at the floor."** It passes a wide bell
  centred on the floor, and it refuses most ordinary cut-only chains (a cut above the floor is
  more negative at the floor than far below it).
- **A test after the program headroom charge.** The charge is not a protection (see Context), it
  depends on the other channels, and it does not exist at the door.
- **No half-octave margin.** A +3 dB bell with Q 1, one octave above the floor, lifts the floor by
  0.9 dB. That is ordinary work, and the tweeter is already driven in that half octave by design.
- **The same test for every role.** It would refuse the woofer's low shelf.

## Consequences

- A tweeter boost that is wide and close to the floor is now refused: for example +6 dB with Q 2
  a third of an octave above the floor (+0.9 dB half an octave below it). The same boost with
  Q 4 passes. The model narrows the bell or lowers the gain; the refusal gives it the number.
- A boost and a cut that cancel below the floor are refused, because the cut does not count. In a
  test on random documents this was about one in eight of the tweeter documents that the old test
  accepted. No real chain and no fit result is among them. This is the price of a test with no
  gap, and it is on the safe side.
- The driver section of the document rules gets one more bound, so its digest moves. A banked
  round then reads `contract_current: false`; nothing gates on that field.
- A tune that was saved before this change is not judged again when it is loaded. (A tune in the
  old candidate format does not load at all.) Every path that saves a new tweeter chain goes
  through this door.
- Kept as it is, and named so that a reader can disagree: a narrow, large boost centred exactly on
  the floor still passes when its gain half an octave below is at most 0.5 dB (for example +10 dB
  with Q 8). The existing rule allows a boost at the floor, and this decision does not move that
  line.
