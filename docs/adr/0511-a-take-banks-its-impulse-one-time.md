# ADR-0511: A take banks its impulse one time

- **Date:** 2026-12-25
- **Status:** Accepted

## Context

ADR-0354 keeps each take's impulses in one `.npz` beside the recording. A branch
take (one side alone, the other side alone, then their sum) also banked the same
impulses as number lists in its record, under `branch_diagnostic`. That is the
form ADR-0354 rejected as large and slow to parse. The lists were 97 % of a
branch take's record: 1.2 MB of 1.24 MB. Each reader of a round reads each
record, so each of them parsed the lists, whether it used them or not. ADR-0397
decision 1 named the lists as the second source for a role's impulse.

## Decision

1. The `.npz` is the one home of a take's impulses. `branch_diagnostic` keeps the
   facts that time them (the start sample, the clock shift, the band and the gate
   of each response) and no samples.
2. `round_captures` and the front/rear pair read the kept impulses only. The pair
   reads the same span as before: 5 ms before the front woofer's scheduled start
   to 0.1 s after a solo's own start.
3. A pair take whose impulses were not written refuses `take_curves_not_banked`
   with `field: impulses`, as each other view does (ADR-0397 decision 3).
4. A capture's fingerprint binds the hash of its kept impulses, not the branch
   block.

## Consequences

- This amends ADR-0397 decision 1: a role's impulse is the one its take kept.
- A branch take's record goes from about 1.24 MB to about 33 KB. The pair figures
  do not change: the kept samples are 32-bit, so a spectrum moves by about
  1 part in 10^8.
- The fingerprint of a new preview prediction differs from the fingerprint of the
  same prediction made before.
- A pair round banked before takes kept their impulses (ADR-0354) no longer gives
  a cabinet or a rear preview. Measuring again gives one (ADR-0002).
- When the write of the `.npz` fails, a branch take has no second copy.
