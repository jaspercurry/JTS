# ADR-0478: The admission of a take that plays the whole speaker judges each output against its own numbers

- **Status:** Accepted
- **Date:** 2026-12-13
- **Deciders:** the owner (go given in session, 2026-12-13), the architect of the tuning toolbox rebuild (#6400)
- **Relates to:** [ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md),
  [ADR-0467](0467-a-speaker-with-two-sides-gets-one-room-correction-for-both.md),
  [ADR-0477](0477-a-measurement-session-does-not-open-when-one-roles-outputs-differ-in-protection-numbers.md)

Part of the tuning toolbox rebuild (issue #6400).

## Context

Some takes play the whole speaker: the timing take, the take of a tune (a room take, a bass take, a trial),
and the take that plays the branches of a tune. Before such a take plays, the admission at play time judges
it. The admission is a hard limit: it proves that the take's graph and the take's audio stay inside the
declared numbers of the drivers.

The session gives the admission a map with one entry for each driver role. A speaker with two sides has two
physical outputs for each entry. The entry names one of them: the last one in the list, which is the right
side.

Since 2026-09-17 the admission of such a take wants one entry for each physical output of the speaker. The
reason at that time was good: a map that names one side must not be read as if it covered both sides. But
nothing made the session give an entry for each output. So on a speaker with two sides every such take is
refused with `program_target_not_mapped`, before the graph and the audio are read.

A read of the code at `ef5291118`, with the graph and the audio built for each take on test declarations,
showed it. Nothing played.

- An active two-way speaker with two sides: the first speaker run stops at the first thing that it plays,
  the level probe of the timing take.
- A full-range speaker with two sides: every room take is refused.
- An active two-way speaker with one side and the same numbers: 26 of 26 takes are admitted.

The list of programs, the preflight and the opening of a session all pass a speaker with two sides, and the
setup page offers it. So a person can set up such a speaker and plan a session, but no take that plays the
whole speaker can play. A speaker with two sides gets one room correction for both (ADR-0467); without a
room take it cannot get one.

## Decision

1. **Each output, its own numbers.** The admission of a take that plays the whole speaker judges every
   physical output of the speaker. Each output is judged against the numbers of its own driver data (its
   protective filter, its band, its level cap, its limit on sweep length) and at its own place in the
   graph.
2. **The map names roles; the admission finds the outputs.** The session's map does not change: it has one
   entry for each driver role. The admission is complete when every physical output of the speaker has a
   role that the map names, and every entry of the map names a physical output of the speaker under that
   output's own role. If not, the take is refused with `program_target_not_mapped`.
3. **One output fails, the take is refused,** with the code that this fault has today. No output is judged
   with the numbers of another output. One test is for the whole take, as before: the level of the take's
   audio is held under the lowest level cap of the outputs that the take plays.
4. **Nothing else changes.** The admission of a take that plays one driver role, the session's map, the
   list of programs, the preflight, the opening of a session, the graph door and the hearing limit are as
   they were.
5. **It holds for every speaker with two sides,** also for one with a rear driver. The method code of the
   cardioid is not changed.

## Why

- The rule of 2026-09-17 protects one thing: no output is admitted on the entry of another output. This
  decision keeps that. It removes only the dead end: the admission now looks at each output itself.
- A declared limit belongs to one driver. The admission is the last test before sound, so it reads the
  limit of the driver that it admits. It does not rely on the test at the opening of a session (ADR-0477)
  for that.
- A speaker with one output for each role gets the same answer as before, for every map that a session
  makes.

Not chosen:

- **A map with one entry for each physical output** (issue #5697, item 3). It also corrects the admission
  of a take that plays one driver role. It changes the session's context and every reader of it: about
  80 to 150 lines in five files or more. A reasonable person might want it; it is cut here. This decision
  does not block it.
- **Refuse a speaker with two sides when the session is planned.** It is small and honest, but the speaker
  still cannot be measured.
- **Compare role names only, and judge each role one time.** It is a few lines. An output would then be
  admitted with the numbers of the other output of its role, which is what the rule of 2026-09-17 refuses.

## Consequences

- A speaker with one output for each role sees no change with a map that a session makes: the answer and
  the admission's record are as before.
- Decision 2 moves results for maps that no session makes; each one moves to a refusal. An entry with a
  wrong role name that stands before the correct entry for the same output: before, a take that is not a
  branches take was admitted (the output was judged two times) and a branches take was refused with
  `program_graph_not_proven`; now both are refused with `program_target_not_mapped`, as they are when the
  wrong entry stands after the correct one. An entry that names no physical output gave an untyped error
  before; it is now refused with `program_target_not_mapped`.
- On a speaker with two sides the admission's record names each output of a role by its physical name. The
  record's shape does not change.
- On a speaker with two sides, a take that plays the whole speaker can now be admitted. Before, each such
  take was refused. This is a change to what a hard limit admits; the owner gave the go.
- On a speaker with two sides, a take in which one output does not stay inside its own numbers, or does not
  have its own protective filter in the graph, is refused.
- A take that plays one driver role on a speaker with two sides is still judged with the numbers of one
  output of the role (issue #5697). ADR-0477 makes sure that the two outputs give the session the same
  numbers when the session opens.
- No test took a speaker with two sides to such a take before. A test now composes every such take of a
  speaker with two sides and admits it, in process.
- Not proved on a speaker. The first session on a speaker with two sides is in issue #6407.
