# ADR-0471: The crossover floor is the hard limit; the tweeter's band edge is an advisory

- **Date:** 2026-12-10
- **Status:** Accepted. Supersedes rule 2 of
  [ADR-0468](0468-the-contract-that-schema-prints-is-the-contract-that-check-judges.md) for a tweeter with a
  declared minimum crossover, and closes the question that ADR-0468 left open for the owner. The owner decided
  on 2026-12-10.

Part of the tuning toolbox rebuild (issue #6400).

## Context

The person types a "minimum crossover" for the tweeter on the speaker page. That number is the hard limit: the
emit gate and `apply` refuse a crossover below it. The tweeter's data sheet also gives a band, and the low edge
of that band can be higher than the number the person typed.

After ADR-0468 the topology door refused a crossover below the HIGHER of the two numbers. So there was a range,
from the typed minimum up to the band edge, where the door refused and the hard limit did not. The speaker page
and `apply` admitted a crossover there; `check` did not. A run showed it: band edge 2000 Hz, minimum 1500 Hz:
the door refused 1750 Hz and 1500 Hz, the emit gate and `apply` accepted both.

[ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md) says code refuses for three reasons only. A
refusal in that range is none of them: the hard limit holds, the shape is good, the records match. The person
typed the lower number on purpose. It is a soft rule, and a soft rule is an advisory with its number.

## Decision

1. **With a declared minimum crossover, the floor is that number.** Two records in the door's reach can carry
   a typed minimum: the base tune's stored preset (the emit gate reads the floor of the preset it is given) and
   the round's own declaration of its tweeter targets. Each is read through the owner that already reads it,
   called, not copied. The crossover floor that the contract prints and the door refuses below is the higher
   of the two. When the round's declaration types a higher minimum than the base tune carries, the door refuses
   below the higher number: a typed minimum is never an advisory. `apply` reads the speaker's live declaration
   and refuses below its typed minimum, whatever the door admitted. When the three records agree, which is the
   normal case, the door, the emit gate and `apply` refuse at the same number.
2. **The band edge becomes an advisory.** A crossover at or above the floor and below the low edge of the
   tweeter's band (the band that all the role's targets share,
   [ADR-0462](0462-the-protection-floor-is-judged-on-what-the-boosts-do-below-it.md) rule 4) is admitted with
   the advisory `below_upper_driver_band`. It carries the corner, the band edge and the unit, in the advisory
   shape of ADR-0461. The contract prints the band edge with the other advisory thresholds, so the model sees
   it before it writes.
3. **With no declared minimum crossover, nothing changes.** The band edge is then the only declared number
   that protects the tweeter, and the door refuses below it, as ADR-0468 says.
4. **A band that cannot be read still leaves the section unavailable,** as before. This ADR does not make
   that case available.
5. **Only the corner is judged differently.** The driver door (boosts and the band, ADR-0462), the band that a
   sweep plays, the protective high-pass of a measurement and the emit gate do not change.

## Why

- One limit. The number the person typed is the limit; when the records agree, the door, the emit gate and
  `apply` refuse at the same number.
- The engineer owns the prescription. A corner near the bottom of a tweeter's band is a judgement about
  distortion and excursion. The model can make it when it sees the number; the crossover corner
  table ([ADR-0469](0469-the-first-speaker-round-prices-the-crossover-corner.md)) shows what a lower corner costs.
- Within one declaration a tweeter's band is always at or above its typed minimum (the declaration raises
  the band to it). The base tune can carry an older declaration than the round does, so the floor takes the
  higher typed minimum of the two. The floor can only move down to a typed minimum, never below one.

## Consequences

- On a speaker whose tweeter band edge is above its typed minimum, `schema topology` prints a lower floor, and
  a corner between the two numbers passes `check` with an advisory where it was refused. This loosens a soft
  rule. It does not loosen the hard limit.
- On a speaker where the two numbers are equal, or the band edge is lower, nothing changes.
- When the round's declaration types a higher minimum crossover than the base tune carries, the door refuses
  below the higher number, as it did before this ADR.
- These sentences of ADR-0468 are superseded where a minimum crossover is declared: rule 2 ("It is the higher
  of two numbers"), "The floor of rule 2 still refuses" in rule 4 as far as it means the band edge, and "The
  door refuses earlier, never less".
