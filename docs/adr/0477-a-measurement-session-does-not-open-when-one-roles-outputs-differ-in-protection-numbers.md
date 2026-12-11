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
4. **It is a refusal for a hard limit** (ADR-0461). It is typed. It carries the role, the name of the
   number, and each output with its value. It comes before the session's bundle opens and before a sound
   plays.
5. **Nothing else changes.** The session still keeps one set of numbers for a role. No number is merged from
   two outputs. The numbers, the filters and the admission at play time are as they were.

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

## Consequences

- A speaker with one output for each role sees no change. A speaker whose outputs of a role give the
  session the same numbers sees no change.
- A speaker whose outputs of a role differ in one of these numbers gets the refusal, with the values, each
  time a context is asked for. The person makes the two outputs equal in the declaration. When the two
  drivers are not the same part, the stricter number for both is the safe entry.
- A declaration that was admitted before only because the stricter output was the last in the list is now
  refused too. The refusal does not depend on the order of the outputs.
- In ADR-0476 this sentence no longer holds as written: that the opening of a measurement session does not
  pass the refusal for different floors.
