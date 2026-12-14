# ADR-0473: The protection floor's gain test measures from the declared floor

- **Status:** Accepted
- **Date:** 2026-12-10
- **Deciders:** the owner (go given in session, 2026-12-10), the architect of the tuning toolbox rebuild (#6400)
- **Relates to:** [ADR-0462](0462-the-protection-floor-is-judged-on-what-the-boosts-do-below-it.md) (its
  second test, put into code as written), [ADR-0472](0472-a-boost-below-a-drivers-band-edge-is-an-advisory.md)
  (this record replaces the sentence of its rule 3 that names the limit frequency),
  [ADR-0471](0471-the-crossover-floor-is-the-hard-limit-the-tweeters-band-edge-is-an-advisory.md),
  [ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md)

## Context

ADR-0462 gave a driver's declared protection floor two tests. The second one bounds the gain of the role's
boosting filters together: at most 0.5 dB anywhere below **the floor ÷ √2**.

The code measured from another frequency: the low edge of the role's band, raised to the floor, ÷ √2. A
role's band starts at the data-sheet edge or at the declared floor, whichever is higher. So for a role whose
data-sheet band starts at or below its declared floor, the two frequencies are the same number. For a role
whose data-sheet band starts above its declared floor, the code's limit frequency was higher than the
decision's.

ADR-0471 and ADR-0472 then settled what the two numbers are. The declared floor is the hard limit. The
data-sheet edge is advice, shown with its number. ADR-0472 admitted a boost between the floor and the band's
edge with an advisory, wrote down the code's limit frequency as it was (its rule 3), and left this line to
the owner. Its strict check showed the effect: on a protected role, most boosts between the floor and the
band's edge were still refused, by the second test, because that test measured from the band's edge.

## Decision

1. **The second test's limit frequency is the role's declared protection floor ÷ √2** (the floor moved down
   by `STOPBAND_GAIN_MARGIN_OCTAVES`). It does not read the band. This is ADR-0462's decision 1 as written.
2. **Nothing else of the two tests changes.** The bound stays 0.5 dB (`SIGNIFICANT_GAIN_DB`). The bound is
   taken as ADR-0462's decision 2 says, on boosts alone. The floor is the highest declared floor across the
   role's targets, from the one owner function. The first test stays: a boosting filter centred below the
   floor is refused (ADR-0472). A role with no declared protection floor has no second test.
3. **The test takes the filters and the floors, and no band.** With no band argument, a band cannot move the
   limit frequency again. Both callers pass the same two things: the document door and the driver fit's judge.
4. **The printed rule and the refusal name the same frequency that the door uses.** The document rules
   (`schema`) and the refusal say "declared protection floor", not "the band's lower edge".

## Alternatives considered

- **Keep the band's edge.** The zone that ADR-0472 opened would stay mostly closed on a protected role, and
  a data-sheet number would act as a hard limit through a second door. The owner chose the declared floor.
- **Measure from the lower of the band's edge and the floor.** For every declaration that the speaker's own
  records can produce, the band's edge is never below the floor, so this is the same number as the floor. For
  a hand-made input with a band edge below its floor it would be weaker than the floor. Not taken.

## Consequences

- Against the door before this change, one kind of document changes its result, from refused to admitted: a
  document on a protected role whose band's low edge is above its declared floor, where the role's boosts
  together gain more than 0.5 dB somewhere between floor ÷ √2 and band edge ÷ √2, and at most 0.5 dB
  everywhere below floor ÷ √2. No document that was admitted is now refused. For a role whose band's low
  edge equals its declared floor, no result changes.
- A boost centred between the floor and the band's edge still gets ADR-0472's advisory with its numbers.
- The driver fit judges its own filters with this same test (one rule, one owner): it lowers a boost's gain
  until the door admits it. So on a role whose band's low edge is above its declared floor, a fitted boost
  can keep more gain than before. The fit engine's own rule does not change (it refuses its own filter set
  when the set gains more than 0.5 dB outside the driver's band widened by half an octave). For a role whose
  band's low edge equals its declared floor, a fitted result does not change.
- Below the declared floor the driver keeps three protections: the protective high-pass that the emitter
  compiles from the declaration, the first test, and this test below floor ÷ √2.
- The printed rule now names the declared protection floor, for every speaker, so the driver section's
  digest moves. The document rules print the floors and the two constants, and no frequency of their own, so
  no printed number changes. A banked round then reads `contract_current: false`; nothing gates on that field.
