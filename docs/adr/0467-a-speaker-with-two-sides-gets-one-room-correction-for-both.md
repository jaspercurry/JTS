# ADR-0467: A speaker with two sides gets one room correction for both

- **Date:** 2026-12-10
- **Status:** Accepted. Narrows
  [ADR-0258](0258-the-topology-vocabulary-is-sides-by-driver-roles-and-cardioid-is-a-variant-of-the-bass-role.md)
  (rule 3 and its consequence "per-side room emission"): supersedes (partial). Part of the tuning
  toolbox rebuild (issue #6400).

## Context

ADR-0258 gave a speaker layout its sides (left, right) and attached the room filter set to a side. Per-side
emission was left for later. Until then a bound refused every room correction on a layout with two sides, also
when both lists were equal. No incident stood behind the bound, and no later plan built per-side emission.

The room program is offered to every topology. So on every stereo speaker a person could measure the room, and
then every call that composes a tune refused: `fit room`, `check`, `save`. A test rig for the first session found
this dead end.

What the code already does:

- The room measurement plays both sides together. The seats give one curve, with no side axis.
- The fit writes the same list for each side. The check judges each side against that one curve.
- The emitter puts one list on both input channels, before the split. It reaches every side.
- The room band ends at a few hundred hertz (350 Hz by default).

So the fit, the check and the emitter already act as one list for both sides. Only the bound stood in the way.
And the physics agree: at these frequencies the room acts on the sound of the whole speaker, and the measurement
is of both sides together. A different filter for each side has no measurement behind it.

## Decision

1. **One list.** On a layout with more than one side, the room correction is one list. It plays on every side.
2. **The shape stays.** A document and a banked tune keep the per-side shape of ADR-0258. The lists of all sides
   must be equal. Unequal lists are refused: the emitter plays one list, so an unequal record would not match
   what plays.
3. **The bound goes.** A room correction on a layout with two sides is no longer refused for having two sides.
4. **No per-side room correction.** It is not built and not planned. A speaker that needs it needs its own
   measurement first (each side alone, at the seats), and a new decision.

## Consequences

- Every stereo speaker gets a room tune from the measurement it already takes. The person does nothing different.
- The emitter does not change. Every tune still passes the same graph proofs before it reaches the DSP.
- The hard limits do not move: `volume_limit` stays 0.0 in every graph, and the room filters keep their bounds
  and their headroom charge.
- A document edited by hand to different lists per side is refused, with the sides named.
