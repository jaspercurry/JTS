# ADR-0476: The protection floor judges a tune's boosts with today's declared floor, at the desk and again before sound

- **Status:** Accepted
- **Date:** 2026-12-11
- **Deciders:** the owner (go given in session, 2026-12-11), the architect of the tuning toolbox rebuild (#6400)
- **Amends:** [ADR-0471](0471-the-crossover-floor-is-the-hard-limit-the-tweeters-band-edge-is-an-advisory.md)
  rule 1 (the crossover floor at the door: today's declaration now counts there too) and rule 5,
  [ADR-0472](0472-a-boost-below-a-drivers-band-edge-is-an-advisory.md) rule 6 ("`apply` … do not change"),
  [ADR-0462](0462-the-protection-floor-is-judged-on-what-the-boosts-do-below-it.md) rule 7 (where the door gets
  the floors)
- **Relates to:** [ADR-0473](0473-the-protection-floors-gain-test-measures-from-the-declared-floor.md) (the two
  tests on boosts; their numbers do not change),
  [ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md),
  [ADR-0371](0371-a-rounds-evidence-packet-is-built-once-when-it-is-banked.md)

Part of the tuning toolbox rebuild (issue #6400).

## Context

A driver's declared protection floor has two tests on a tune's boosts (ADR-0462, ADR-0472, ADR-0473) and one
test on its crossover corner (ADR-0471).

A speaker round banks a copy of the driver data as it was when the round was measured. `schema`, `fit`,
`check` and `save` took the floors for the two boost tests from that copy alone. `apply` and a take with a
tune read today's declaration. They judged the corner with today's floor (ADR-0471 rule 1). They did not
judge boosts against a floor: the emitter checks the shape of a tune's driver filters only.

So the two could part. A person raises a driver's floor on the setup page after a round was banked: a new
tweeter, or a corrected data-sheet number. A document on the older round with a boost between the old floor
and the new one passed `check` and `save`. When the tune's corner met today's floor, the boost reached the
compiled graph.

A read of the code at `5eb2c64c7`, with runs on a copy of a test store, showed it: floor 2500 Hz in the
round's copy, 3500 Hz today; a peak of +3 dB at 3200 Hz, Q 2, on the tweeter. `check` exit 0, `save` exit 0,
and every step of `apply` before the graph load passed. Judged with today's floor, that filter breaks both
tests: it is centred below the floor, and it gains 1.41 dB where the limit is 0.5 dB, below 2475 Hz. No graph
was loaded and no sound played.

For the corner, the refusal before sound was there. With a named older base it came late: at `apply`, after
`check` and `save` had passed.

## Decision

1. **At the desk, a role's protection floor is the higher of two records:** the round's copy and today's
   declaration. A role counts when either record declares a floor for it. The contract reads that floor in
   one place. `schema` prints it, and `fit`, `check` and `save` judge with it: the two boost tests, and the
   crossover floor of ADR-0471 rule 1, which is now the highest of three records.
2. **Before sound, today's floor judges the boosts.** The one function that compiles a tune into a graph with
   today's declaration judges the tune's driver filters with both boost tests and today's floors. `apply`, a
   take or a trial with a tune, the carrier of the preference EQ, the re-emit and the bond all build their
   graph there. The filters are the ones the graph will hold: the document's own, or the ones a document with
   no driver section takes over from its base. Today's floor for a role is the highest that today's
   declaration gives across the role's targets, from the owner function that the desk reads: the two doors
   cannot read two numbers.
3. **The two boost tests have one function.** It takes the filters and the floors (ADR-0473 rule 3) and holds
   both tests. The desk's judge and the compile step call it. There is no second copy of either test.
4. **A breach before sound is a refusal for a hard limit** (ADR-0461). It is typed, with the same code as at
   the desk, and it carries the role, the value, the limit and the frequency.
5. **The tests do not change.** The same two tests, the same 0.5 dB, the same floor ÷ √2 (ADR-0473).
6. **The round's record does not change.** Its banked contracts, their digests and `contract_current` come from
   the round's banked inputs, as before (ADR-0371). Today's floor is read at the door. It is no part of the
   round.
7. **Nothing else is added.** No advisory, no mark on the round, no new field.

## Why

- A protection floor is a fact about the driver as it is today. A measured round is a fact about what played
  then. Evidence does not go out of date. A limit that is read from the older record can.
- One rule at two doors: the desk, so that the refusal comes before the work, and the one step that builds
  every graph for sound, so that no path goes around it.
- The limit only gets stronger. With an unchanged setup the two records are equal, and no result changes.

Not chosen:

- **Today's floor alone at the desk.** A lowered floor would then weaken the limit on an older round. The
  owner's go covers a stronger limit only. A reasonable person might want a lowered floor to count at once;
  a new round gives that.
- **Refuse an older round when its driver data differs from today's.** It parks good evidence for a setup
  edit that may not touch a floor.
- **Write today's floor into the round's copy.** The copy is evidence. A record that is edited after the
  bank no longer matches what was measured.
- **The check before sound alone.** The refusal would come after all the desk work.
- **The check inside the emitter's floor gate,** beside the corner's. The rule's module cannot be imported
  there without an import cycle, and the base tune's own preset also reaches that gate at the desk. The
  compile step with today's declaration is the one place that every graph for sound passes.
- **A desk judge for the driver filters that a document takes over from its base.** A third place that calls
  the rule, for a case that the compile step refuses with the number. A reasonable person might keep it; it
  is cut.

## Consequences

- With an unchanged setup no result changes, at the desk or before sound: a tune that the desk admitted holds
  no boost that the compile step refuses.
- After a raised floor, a document on an older round is refused at `check` and at `save` when a boost breaks a
  boost test at today's floor, or when its corner is below today's floor. The corner case on a named older
  base was refused before, late, at `apply`; it is now refused at `check`.
- After a raised floor, a tune that was saved before is refused at `apply` when its driver filters break a
  boost test at today's floor. So is a document with no driver section on such a base. These refusals come
  late, with the number.
- A tune that plays when the person raises the floor keeps playing. At start the speaker loads its stored
  graph as it is; no floor is read there. This is the corner's behaviour too (ADR-0471), and this record does
  not change it. The next `apply`, the next edit of the preference EQ and the next trial are refused with the
  number until the speaker stage is tuned again or reset.
- A tune with driver filters from before ADR-0462 that break a boost test is refused at the compile step even
  with an unchanged setup. Such a tune breaks the limit as it stands today.
- A lowered floor does not lower the limit on an older round at the desk. The compile step judges with
  today's floor alone; before this record it did not judge boosts.
- The corner's test before sound does not change here. It reads a role's floor from the bound preset, which
  keeps the first of the role's front targets. For `apply`, the carrier of the preference EQ and the re-emit
  that is the role's floor: the loader of today's declaration first refuses a tweeter whose targets declare
  different floors, or a floor on one side only.
- The opening of a measurement session does not pass that refusal for different floors (it refuses a floor
  on one side only). It reads one target of a role for the protective sections and the bound preset for the
  rest. The strict check of this change found that, on a stereo declaration with 2500 Hz on one side and
  3500 Hz on the other: one of the two readings was the higher floor each way, and the check saw no exposure
  there. It did not prove that there is none, and it ran no real session. The code before this change does
  the same. It is an open call for the owner; this record does not change it.
- In the older records these sentences no longer hold as written: in ADR-0471 rule 1, "Two records in the
  door's reach" and "the higher of the two" (three records; the highest); in ADR-0471 rule 5 and ADR-0472
  rule 6, that `apply` does not change (its compile step now judges boosts); in ADR-0462 rule 7, that the
  door's floors are the round's declared protection alone.
