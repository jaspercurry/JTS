# ADR-0468: The contract that `schema` prints is the contract that `check` judges

- **Date:** 2026-12-10
- **Status:** Accepted

Part of the tuning toolbox rebuild (issue #6400).

## Context

The agent reads `jts-tune schema <stage> --round <id>` to learn the fields and the bounds of one section. It
writes the section, and `check` judges it. A fresh agent on a test rig found that the two did not agree for the
crossover (the `topology` section). A read of the code found why.

- **Two builds.** `schema` built the contract on the round's own banked tune. `check` built it on the base
  ([ADR-0465](0465-a-tuning-calls-base-is-the-applied-tune-else-the-declared-tune.md)). When the two tunes
  differ, `schema` printed bounds that `check` did not use. On the test round `schema alignment` printed a
  crossover of 2400 Hz, and `check` judged at 2500 Hz.
- **Two sources for the crossover floor.** The contract, and the door of `check` that read it, used the low edge
  of the tweeter's declared band, from the declaration that the round banked. The emit gate (the hard limit)
  uses the tweeter's declared protection floor, on the preset of the tune itself. On the test round `schema`
  printed a floor of 1500 Hz and the hard limit was 2500 Hz. A document at 2000 Hz passed the door. Then the
  composition refused it with a sentence, and its next call was `status`.
- **No base in the contract.** The contract did not show the crossover of the base. The agent could not see what
  it would change from. No answer on the walk printed the order.
- **An advisory number gated the section.** With no declared band for the woofer the section was unavailable,
  though that band gives an advisory only.
- **Four keys told the agent nothing:** `fc_rejection_rule` (the name of a module that no longer exists),
  `fc_rejection` (it restated "below the floor is refused"), `declared_fc_refusal` (it judged the round's own
  corner against the band edge) and `slope_db_per_octave_by_order` (order times 6, which the field text says).

The hard limit held in every case: the emit gate runs inside `check`. The fault was in what the agent was told.

On the one real speaker in reach (four declarations) the two sources give the same floor. The person types one
"minimum crossover" on the speaker page, and both numbers are derived from it.

## Decision

1. **One build, on the base.** `schema` and `check` build a section's contract with one function, on the base
   of ADR-0465. `schema` takes `--base`, as `fit` does, so a document that names a base has a contract that can
   be printed. When the base cannot be read, `schema` refuses as `check` does, with the same next call.
2. **The crossover floor in the contract is the number the door refuses below, and it is never below the emit
   gate's floor.** It is the higher of two numbers:
   - the protection floor that the emit gate reads from the base's preset: the gate's own function is called,
     not copied. A tweeter with no declared protection floor has no such number;
   - the low edge of the tweeter's declared band, the strictest across the role's targets
     ([ADR-0462](0462-the-protection-floor-is-judged-on-what-the-boosts-do-below-it.md), rule 4). This number
     must exist: when the band of a tweeter target cannot be read, the section stays unavailable, as before.

   No corner that the door refused before is admitted now, with the one exception of rule 4.
3. **The contract shows the base's crossover:** `fc_hz` and `order`. The example in the contract is the base's
   crossover, so an example that is not edited changes nothing. One case differs: the person raised the
   tweeter's limit after the base was made, and the base's own corner is now below the floor. The example is
   still the truth about the base. The door refuses it like any corner below the floor, and the refusal names
   the floor.
4. **An advisory number does not gate the section.** With no declared band for the woofer there is no ceiling
   advisory, and the section is available. Before, the door refused every corner in that case. The floor of
   rule 2 still refuses.
5. **The four keys go,** with the function that only they used.

## Why

- The agent's walk is: read the contract, write the section, check it. A bound that `check` does not use costs a
  refusal and a guess.
- One owner per number. The number of a hard limit is printed from the owner of that hard limit.
- A refusal gives the number that failed and the next call
  ([ADR-0460](0460-the-agent-reaches-tuning-through-one-cli-and-one-skill.md)). The door's refusal carries the
  value and the limit. The composition's sentence did not.

## Consequences

- The hard limit does not change. The emit gate, the check at `apply` and the check on the speaker page read
  what they read before.
- The door refuses earlier, never less. The composition refused a corner between the old printed floor and the
  gate's floor; the door now refuses it as `below_declared_floor`, with the value and the limit.
- `schema alignment` prints the bounds of the base's crossover. They are the bounds that `check` already used.
- The digest of the served contract can differ from the digest that a round banked, when the base is not the
  round's own tune. Nothing refuses on that digest. `status` still shows if a round's banked contract is current
  ([ADR-0371](0371-a-rounds-evidence-packet-is-built-once-when-it-is-banked.md) names that reading).
- **Open, for the owner.** The low edge of the tweeter's band is a refusal in this door only. The speaker page
  and `apply` admit a corner between the protection floor and that edge.
  [ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md) would make it an advisory. It is the only floor
  for a tweeter with no declared protection floor, so this ADR keeps the refusal. The owner decides.
