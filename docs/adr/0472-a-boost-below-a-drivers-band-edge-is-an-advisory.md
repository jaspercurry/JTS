# ADR-0472: A boost below a driver's band edge is an advisory; below a declared protection floor it is refused

- **Date:** 2026-12-10
- **Status:** Accepted. Amends
  [ADR-0462](0462-the-protection-floor-is-judged-on-what-the-boosts-do-below-it.md): its first test now reads
  the declared protection floor, not the band's low edge. Completes
  [ADR-0471](0471-the-crossover-floor-is-the-hard-limit-the-tweeters-band-edge-is-an-advisory.md) for the driver
  door. The owner approved this change beside a hard limit on 2026-12-10.

## Context

The driver door refuses a boosting filter whose centre frequency is below the low edge of its role's band
(`driver_filter_outside_passband`). That low edge is the higher of two numbers: the low edge of the driver's
data-sheet response range, and the declared protection floor (the typed minimum of a driver with a protective
high-pass).

So one refusal holds two rules:

- **A hard limit:** no boost centred below a declared protection floor.
- **A soft rule:** no boost centred between the floor and the data-sheet edge; and, for a role with no declared
  floor (the woofer of a two-way speaker), no boost centred below the data-sheet edge.

[ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md) says that code refuses for a bad shape, a hard
limit, or a record that does not match its evidence, and that every other rule is an advisory with its number.
ADR-0471 split the same two numbers for the crossover corner. The final sweep of every refusal that `jts-tune`
can print found that the driver door still refuses on the soft half. One example: the door refuses a woofer
boost at 39 Hz when the data sheet starts at 40 Hz, while the bass section may boost far below that with
advisories only.

## Decision

1. **Below a declared protection floor, a boost is refused, as before.** For a role with a declared protection
   floor, a boosting filter centred below the floor is refused with the same code, and the refusal carries the
   centre frequency and the floor. The floor is the one that ADR-0462's second test reads (the highest across
   the role's targets). It comes from the same owner, called, not copied.
2. **Below the band's low edge, a boost is admitted with an advisory.** This holds for a boosting filter
   centred at or above the floor, and for every boosting filter on a role with no declared floor. The advisory
   carries the centre frequency and the band's low edge.
3. **ADR-0462's second test does not change.** The gain of a role's boosting filters together stays at or
   below 0.5 dB everywhere below its limit frequency. In code that limit frequency is the band's low edge,
   raised to the floor (the floor alone when the role has no band), ÷ √2. So on a protected role a boost
   between the floor and the band's edge is admitted only when the role's boosts together stay at or below
   0.5 dB half an octave below the band's edge.
4. **A role whose band cannot be read still refuses a boost** (`driver_passband_unavailable`, ADR-0462 rule 4).
   A declaration that gives a driver no band is a malformed input, not a soft rule, and on a protected role it
   can mean that the protection itself is not readable.
5. **The document rules show both numbers.** For each role the contract prints the floor that refuses (or none)
   and the band, so the model knows the line before it writes.
6. **Nothing else is judged differently.** Cuts are never judged by this rule. A boost above the band's top is
   already an advisory. The crossover floor, the emit gate, `apply` and the measurement paths do not change.
   The fit does not change: by default it fits inside the band.

## Why

- The data-sheet range says where the driver's response was measured. It is not a cap that the person declared.
  The declared protection floor is.
- The same split as ADR-0471: the number the person typed is the limit; the data-sheet edge is information.
- One act had two answers: the bass section admits a woofer boost below the data-sheet edge, and the driver
  section refused it.

## Rejected

- **Keep the refusal as a named exception.** The owner chose the advisory.
- **Make `driver_passband_unavailable` an advisory too.** With no band there is no number to show, and for a
  protected role a missing band can mean a broken declaration. It stays closed.
- **Widen the fit's default band.** The fit aims at flat inside the band. A boost outside it is the engineer's
  decision, typed in the document or in the brief.

## Consequences

- Against the door before this change, exactly two kinds of document change their result, both from refused
  to admitted with the advisory, unless ADR-0462's second test refuses them: a boost centred at or above the
  declared floor and below the band's low edge, and a boost centred below the band's low edge on a role with
  no declared floor. No boost centred below a declared floor is admitted. For every declaration that the
  speaker's own records can produce, no document that was admitted is now refused. (A hand-made input whose
  band edge is below its floor was admitted below the floor before; it is refused now.)
- On a protected role the second test still closes most of the zone between the floor and the band's edge,
  because it measures from the band's edge. Whether it should measure from the declared floor alone is a
  separate question for the owner; this decision does not move that line.
- A woofer boost below its data-sheet low edge is now possible in the driver section. The limits that do not
  read the band still apply (the program headroom; on a protected role both tests of ADR-0462).
- The driver section of the document rules gains the floor beside the band, so its digest moves. A banked
  round then reads `contract_current: false`; nothing gates on that field.
