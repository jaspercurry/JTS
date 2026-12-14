# ADR-0484: A take's side resolves to physical outputs from the topology alone

- **Date:** 2026-12-14
- **Status:** Accepted. Amends [ADR-0482](0482-a-take-can-name-one-side.md) (decision 2's last
  sentence, and the clause of decision 3 about a preset whose sides disagree with the topology).

Follow-up of the cardioid plan (issue #6464), noted on issue #5697.

## Context

ADR-0482 lets a take name one side. After it, two places answered the same question, "which outputs
does this side hold?":

- The graph emitter read the preset: the `side` word of each output.
- The admission, the preflight and the list of offered drivers read the topology:
  `active_driver_targets(topology, side)`.

The two agreed, because the preset is built from the topology. The admission's proof (the graph must
route exactly the outputs it judged) refused a take when they did not. So it was safe. But it was two
answers to one question, and the emitter held a refusal of its own for a side with no output.

## Decision

1. **The topology answers.** `active_driver_targets(topology, side)` is the one mapping from a side to
   physical outputs. No other code compares a side word to decide what a take plays.
2. **The play path speaks in output indexes.** The role-routed mixer takes the set of physical output
   indexes that may play, and it parks every other output. It does not read the preset's `side`.
   `measurement_emit` resolves the take's side to that set from the profile's topology. The pose, the
   session and the record keep the word `side`.
3. **A side with no output is refused where it was already refused:** in the preflight (ADR-0482
   decision 5) and by the admission (`program_target_not_mapped`). The emitter's own refusal is gone.
   The mixer parks what it is not told to play.
4. **The admission's proof stays.** The graph that a take of one side admits must route exactly the
   outputs the admission judged. A preset whose `side` words differ from the topology no longer
   changes what a take plays, so that case is no longer a refusal.

## Why

- One question gets one answer. The physical output index is the key that the emitter, the admission
  and the driver data already share.
- The preset's `side` goes back to its one job: the left and right bus of the household mixer.

Not chosen:

- **Resolve the side once at the top and pass the set through the session.** The session engine does
  not know the topology. Its seams (`select_scope`, the door, the session graph) would carry a resolved
  set for no gain. `side` stays the session's word, and each place that holds the topology resolves it
  with the same function.
- **A session map with one entry for each output** (issue #5697, item 3). Unchanged from ADR-0482: no
  speaker has different numbers for each side, and ADR-0477 refuses them when the session opens.

## Consequences

- No emitted graph changes. Every take's graph is byte-for-byte the same on every layout whose preset
  agrees with its topology, and the binding makes no other kind.
- A hand-made preset whose sides are swapped against the topology: a one-driver take of `right` now
  plays the topology's right outputs and is admitted on their numbers. Before, it was refused as
  `program_graph_not_proven`. A pair take on such a preset still stops earlier, on the candidate's
  speaker identity.
- `_emit_role_routed_mixer` and `emit_active_speaker_program_config` take `outputs` in place of `side`.
