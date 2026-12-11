# ADR-0477: A measurement session does not open when the outputs of one driver role would be played with different protection numbers

- **Status:** Accepted
- **Date:** 2026-12-11
- **Deciders:** the owner (go given in session, 2026-12-11), the architect of the tuning toolbox rebuild (#6400)
- **Amends:** [ADR-0476](0476-the-protection-floor-judges-boosts-with-todays-declared-floor.md), the
  consequence that the opening of a measurement session "does not pass that refusal for different floors"
- **Relates to:** [ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md)

Part of the tuning toolbox rebuild (issue #6400).

## Context

A measurement session reads the driver data of today's declaration when it opens. For each driver role it
keeps one set of protection numbers: the protective filter (the floor and its type), the band of the
driver's takes, the level cap, and the limit on the length of a sweep. A driver take plays every output of
the role behind one filter, with one band and one cap.

A speaker with two sides has two outputs of each role, and the declaration holds the driver data of each
output. The session kept the numbers of one output of a role: the last one in the list, which is the right
side. It did not read the numbers of the other output.

A read of the code at `d9c094b83`, with the graphs built for each take on a test declaration, showed it:

- Left tweeter floor 3500 Hz, right 2500 Hz. Every driver take plays both tweeters behind a high-pass at
  2500 Hz, with a band that starts at 2500 Hz. The admission at play time admits it. The left tweeter is
  played 1000 Hz below its declared floor.
- The same floors the other way round: both tweeters are played behind 3500 Hz.
- Equal floors, left level cap -40 dBFS, right -30 dBFS, left sweep limit 2 s, right 6 s: the session uses
  -30 dBFS and 4 s.

No session ran on a speaker and no sound played.

`apply` does not have this gap for the floor. The loader of today's declaration refuses a tweeter whose
outputs declare different floors (ADR-0476, consequences). The opening of a session did not pass that
refusal.

## Decision

1. **One role, one set of numbers.** When the context of a measurement session is made from today's
   declaration, the numbers that the session reads for a driver role must be the same from every output of
   that role: the protective filter (the floor and its type), the band of the driver's takes, the level cap,
   and the limit on sweep length. If one of them differs, no context is made, and the session does not open.
2. **The test compares what the session reads,** through the functions that the session reads it with. It
   does not compare the typed fields. Two outputs whose typed data differ, but which give the session the
   same numbers, open as before.
3. **One place.** The test is in the one function that makes the session's context from today's
   declaration. Every door that asks for that context gets the same answer.
4. **It is a refusal for a hard limit** (ADR-0461). It is typed, and it comes before the session's bundle
   opens and before a sound plays. The refusal that the function raises holds the role, the name of the
   number, and each output with its value. `jts-tune plan` and the preflight give these to the agent. The
   web doors (the opening of a session and the measurement page) give the code and its sentence without
   the values.
5. **Every output of such a role is read.** To compare the outputs, the function reads the numbers of each
   one. An output whose numbers cannot be read is refused there, with the code of the reader that failed.
6. **The session's design does not change.** The session still keeps one set of numbers for a role. No
   number is merged from two outputs. The numbers, the filters and the admission at play time are as they
   were.

## Why

- A declared limit belongs to one driver. A take that plays a driver behind the limit of another driver
  does not respect the declaration.
- With equal numbers it does not matter which output the session reads. So the session's design, one set of
  numbers for a role, is correct when the numbers are equal. The test makes that condition explicit at the
  one place where the numbers come in. No reader of the numbers has to change.
- The limit only gets stronger. Nothing that was refused before is admitted now.

Not chosen:

- **Play both outputs with the stricter number** (the higher floor, the lower cap, the shorter sweep). It
  needs one rule for each number. For the floor it also ends in a dead end: `apply` refuses different
  floors, so the session would make a tune that cannot be applied. A reasonable person might keep it for
  the cap and the sweep length; it is cut.
- **Keep the numbers for each output,** with a filter step and a take for each side. That is a session for
  a speaker whose two sides are not the same. It is a larger design, and no speaker asks for it today.
- **The floor's test alone, at the place where the protective filters are made.** One line. It lets a
  different cap and a different sweep limit through.
- **The values on the web doors.** The web answer has no field for them, and the page that its sentence
  points to marks no fault for this case: the person compares the numbers of the two outputs there. A
  reasonable person might want the values on the page; it is cut. The agent's doors give them.

## Consequences

- A speaker with one output for each role sees no change. A speaker whose outputs of a role give the
  session the same numbers sees no change.
- A speaker whose outputs of a role differ in one of these numbers gets the refusal each time a context is
  asked for: at `jts-tune plan`, at the preflight, at the opening of a session and on the measurement page.
  The person makes the two outputs equal in the declaration. When the two drivers are not the same part,
  the stricter number for both is the safe entry.
- A declaration that was admitted before only because the stricter output was the last in the list is now
  refused too. The refusal does not depend on the order of the outputs.
- Decision 5 moves two results on a role with more than one output. A level cap that is declared on one
  output only was admitted before when that output was the last in the list; it is now refused in both
  orders, with the code for a level cap that is not declared. A protective filter that cannot be made was
  refused before at the opening of a session; it is now refused each time a context is asked for.
- A session that is open keeps the numbers that it read when it opened. Nothing reads the declaration again
  before a take. A change of the declaration counts from the next session. This record does not change
  that.
- One field of the context, the measurement band of a role, is still read from the last output and is not
  compared. No code reads that field.
- In ADR-0476 this sentence no longer holds as written: that the opening of a measurement session does not
  pass the refusal for different floors.
