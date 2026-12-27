# ADR-0534: The placement gate holds the time limit of a run

- **Date:** 2026-12-27
- **Status:** Accepted. Amends [ADR-0008](0008-every-begin-is-gated-no-release-order-coupling.md):
  the sentence that the ceiling of a run is not measured at the hold.
- **Context:** A hold heard that the time of its run was over only from a status read, so with no page
  open a run waited past its limit. A placement that was released before did not ask at all.
- **Decision:** The placement gate holds the end time of the run and checks it before each take, also
  at a placement that was released before. The volume plan keeps its own durable ceiling. That one is
  for a fader that a dead run left, and it starts again with each level, so it does not bound a run.
- **Consequences:** A run past its limit ends by name with or without a page. No status read ends one.
