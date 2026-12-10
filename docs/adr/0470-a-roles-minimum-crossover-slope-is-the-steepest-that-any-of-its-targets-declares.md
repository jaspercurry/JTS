# ADR-0470: A role's minimum crossover slope is the steepest that any of its targets declares

- **Date:** 2026-12-10
- **Status:** Accepted. Extends
  [ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md) (the declared minimum crossover slope is a
  hard limit) and follows rule 4 of
  [ADR-0462](0462-the-protection-floor-is-judged-on-what-the-boosts-do-below-it.md). The owner approved this
  change to a hard limit on 2026-12-10.

Part of the tuning toolbox rebuild (issue #6400).

## Context

A driver can declare a minimum crossover slope in dB per octave (the speaker page, one value for each driver
target). The topology door refuses a crossover order whose slope is below it
(`topology_slope_below_declared_requirement`). The door is the only place that enforces this limit: the emit
gate, the composition and `apply` check the crossover floor, not the slope.

A speaker with two sides has two tweeter targets, and one crossover drives both. The topology contract read
the slope through a dictionary keyed by role, so the LAST tweeter target's value won. With slopes of 24 and 12
dB per octave on the two sides, the contract printed 12 and the door admitted a second-order crossover for
both tweeters. With the two sides in the other order, the same speaker refused it. A run showed both.

The same contract read the advisory ceiling (the top of the lower driver's band) the same way.

## Decision

1. **Steepest wins.** A role's minimum crossover slope is the highest value that any of its targets declares.
   A target that declares none adds nothing. When no target declares one, the role has no minimum slope, as
   before.
2. **No reader takes the last target.** The topology contract reads each limit of a role across all of the
   role's targets: the minimum slope by rule 1, and the advisory ceiling from the owner of a role's band
   ([ADR-0462](0462-the-protection-floor-is-judged-on-what-the-boosts-do-below-it.md) rule 4): the lowest top
   edge of the woofer's targets, lowered to a declared low-pass. When the band of one woofer target cannot be
   read there is no ceiling, and the section stays available
   ([ADR-0468](0468-the-contract-that-schema-prints-is-the-contract-that-check-judges.md) rule 4).
3. **This only adds refusals.** No order that was refused is now admitted. For a role with one target, or with
   targets that declare the same slope, no refusal changes. The ceiling is an advisory and refuses nothing: it
   can start lower than before, also for one target, when the woofer declares a low-pass below the top of its
   band.
4. **Where it is enforced does not change.** The door refuses, with both numbers, as before. The emit gate and
   `apply` do not read the slope, as before. A tune that already plays a shallower order on such a speaker keeps
   playing; the limit meets it when a document next writes the `topology` section.

## Consequences

- On a speaker whose two sides declare different slopes, `schema topology` prints the steeper one, and a
  document with a shallower order is refused where the order of the two sides once decided.
- The base's own crossover is the example that `schema` prints
  ([ADR-0468](0468-the-contract-that-schema-prints-is-the-contract-that-check-judges.md) rule 3). On such a
  speaker with a shallower order applied, that example is refused by the door, which names both numbers.
