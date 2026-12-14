# ADR-0482: A take can name one side

- **Date:** 2026-12-14
- **Status:** Accepted. Amends
  [ADR-0360](0360-near-field-driver-takes-are-reference-evidence-one-driver-per-pose.md), the consequence
  "A stereo pair is not offered one until #5697".

Part of the cardioid plan (issue #6464). Issue #5697.

## Context

A measurement target id names a driver role (`woofer`, `woofer:rear`, `tweeter`), not a side. On a speaker
with two sides, a take that plays `woofer` plays the woofer of both cabinets. So a stereo pair had no
one-driver pose: the list of programs did not offer one, and the preflight refused it. The pair take of a
stereo cardioid speaker (`rear/pair`, ADR-0316, ADR-0481) played both cabinets at once. For a seat that is
right. For a reading of one cabinet (the pair model, and the open-space take of ADR-0479 decision 9) it is
wrong: the sound of the other cabinet lands in the window.

The side vocabulary exists: `left` and `right`, or `mono` (ADR-0258). Each output of the preset has a
side, and each topology group has the same word as its kind.

## Decision

1. **A pose may name a side.** `Pose.side` is empty (every side) or one side of the speaker. A run passes
   it as `--side` (`RunRequest.side`), as it passes `--driver`. Only a pose that plays one driver, or a
   branch pair, names a side. The take's spec carries it (`MeasureSpec.side`).
2. **One mechanism parks.** The role-routed mixer that routes a take's targets and parks the rest now
   also parks every output of another side. The drivers graph and the branch pair's graph both use it.
   A side that has no output refuses when the graph is made.
3. **The admission judges the outputs that play, with their own numbers.** A one-driver take of one side
   is judged with that side's driver data, and the graph it admits must route exactly the outputs it
   judged; a preset whose sides disagree with the topology is refused. A branch take of one side judges that side's outputs (ADR-0478)
   and requires that every other output carries no source. A side that does not hold every target of the
   take is refused as `program_target_not_mapped`.
4. **The record banks the side.** A take of one side banks it in the record's `side` field and in its
   pose. The pose key adds the side, and the near-field view groups by driver and side, so a reader that
   pools takes (the pair readers, the near-field view and its fit) never pools a left take with a right
   take. A take of every side keys as before.
5. **What is offered.** `near_field_drivers(topology, side)` offers the drivers of the side named. On a
   stereo pair with no side it offers none, so a one-driver pose with no side is still refused, and the
   refusal's evidence lists the sides to name. A pose that names a side the speaker does not have is
   refused in the preflight, and so is a side on a speaker with one side (`mono` included), so its pose
   key never forks. Both are shape.
6. **The pair take does not need the cabinet's size.** The preflight no longer stops a pair take while the
   cabinet's width, height, depth or toe-in is undeclared. The take measures the path that those numbers
   only predict. The round's rear recipe still says which input is missing (ADR-0479).

## Why

- A stereo cardioid speaker is two cabinets. A model of one cabinet needs a take of one cabinet.
- Parking is already a decision the graph makes and the admission proves. A side is one more reason to
  park, through the same mixer and the same proof.
- A declared limit belongs to one driver. The take of one side is judged with that driver's limit, not
  with the limit of the role's other output.
- The cabinet-size gate served no take: the take plays the same graph with or without those numbers. It
  was a refusal for a missing advisory input (ADR-0461).

Not chosen:

- **A side in the target id** (`left:woofer` as a program key). Every reader of the role vocabulary would
  change. ADR-0258 keeps side and role as two keys.
- **A side for a summed take.** A summed take plays the household mixer, which routes by side bus. Parking
  a side there is a second mechanism. No program asks for it.
- **A session map with one entry for each output** (issue #5697, item 3). The session still keeps one set
  of numbers for a role (ADR-0477); the admission of a take of one side reads the side's own outputs.

## Consequences

- On a stereo cardioid speaker, `jts-tune measure --program rear/pair --side left` plays the left front
  and rear woofer alone; every other output is parked. The take is admitted on those two outputs' numbers.
- `jts-tune measure --program nearfield/each --side right` plays each woofer of the right cabinet alone.
- The measure page offers no near-field row on a stereo pair: it states no side.
- A mono speaker, and a take with no side, see no change: the graphs are byte-for-byte the same, and the
  pose keys, the run parameters and the records do not move.
- A take of one side keys its pose with the side (`..._left`), a new key.
- Issue #5697's second point (one entry per role) stays as ADR-0477 and ADR-0478 left it: equal numbers are
  required when the session opens. A take of one side no longer depends on that equality for its own
  admission.
