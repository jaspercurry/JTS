# ADR-0466: Driver level trims have one solver, and the solver never writes

- **Date:** 2026-12-10
- **Status:** Accepted

Part of the tuning toolbox rebuild (issue #6400).

## Context

A level trim sets how loud one driver plays against the other. Two pieces of code solved it from a take:

- in the take's analysis: the branch solver, then a "ripple polish" on top of it. The result was stored with the
  take (`analysis.trim_db`) and used for the forecast and for display;
- after the driver fit: the same branch solver, applied to the corrected drivers. The result was stored in the
  round's packet (`fits[].resolved_trim_db`).

For one take the two gave different numbers. Neither reached the speaker: a trim enters a tune only as a pin in
the document's `driver` section. So the agent saw two measured trims, could not tell which to trust, and had to
copy one by hand.

On the real rounds of one speaker the solved tweeter trim moved by 4.4 dB from take to take. A single number
with no spread hides that.

## Decision

1. **One solver.** The branch solver, applied after the driver fit, is the only measured trim that code shows.
2. **The ripple polish goes**, with the take's `analysis.trim_db`. Where the take's analysis needs a level
   between the drivers for its own forecast, it reads the one solver.
3. **The solver proposes; it never writes.** A trim reaches a tune only as the model's pin in the `driver`
   section. `jts-tune fit driver` shows the solved trim for each role with its take-to-take spread. It puts the
   pins into the ready section only when the brief asks for it (`trims: "solve"`). The default (`"keep"`) keeps
   the base's trims.
4. **Declared gains stay the seed.** The datasheet and operator gains still make the declared tune of a new speaker.

## Why

- One owner per concern. Two solvers for one number is one too many.
- The model is the sound engineer. It decides whether a solved trim with a 4 dB spread is evidence or noise.
  Code gives it the number and the spread.

## Consequences

- The take's analysis and the live run page show one trim, or none where they showed the polished one.
- Forecast numbers that used the polished trim move. The change says by how much on the fixture rounds.
- The hard limits do not move: a trim stays within −60 to 0 dB at the candidate and at the pin, and the emitter
  refuses a positive gain. The polish's own bound goes with the polish.
- An empty `driver` section keeps the trims (PR #6421).
- Rounds banked before this change keep their old field; nothing reads it (no backward support).
