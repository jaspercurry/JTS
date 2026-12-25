# ADR-0510: One owner holds the fader and the graph during a measurement

- **Date:** 2026-12-25
- **Status:** Accepted

## Context

Two layers held the same two lifetimes. The measurement door
(`crossover_v2/door.py`) took the fader claim, loaded the measurement graph and
gave both back. `TuningSession` then took the same claim again, proved the same
graph again, and gave the claim back a second time as it closed. The second
claim and the second release did nothing: the claim is one claim, and its second
release finds nothing held. The session's graph restore was already an empty
method. ADR-0179 and ADR-0198 describe that session, with `open`, `measure` and
`close`.

## Decision

1. The door is the one owner. `isolation_hold` owns the household graph and the
   voice pause for the whole run (ADR-0305). `level_window` owns the fader: the
   volume plan takes the claim and confirms the fader by a read-back before any
   measurement graph loads.
2. The give-back order stays: the claim, then the volume plan's own restore, then
   the household graph, then the voice pause. Each step runs even after an
   earlier one fails, completes before a cancellation goes on, and the first
   failure is the one raised (ADR-0179).
3. `TuningSession` keeps `measure` only, and holds nothing. Before each stimulus
   it proves the graph and the fader. It no longer opens, closes, or refuses a
   second open.

## Consequences

- This amends ADR-0179 (the release sites it names in `session.py` are gone; the
  rule stays, at the door) and ADR-0198 (`TuningSession` keeps `measure` only).
- Each level window does one less graph proof (one normalize and one read).
- A front end that measures must go through the door. A session with no door in
  front of it proves no fader, so it banks nothing.
