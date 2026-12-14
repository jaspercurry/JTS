# ADR-0485: A full-range side of a speaker needs no driver declaration

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** the owner (said in session, 2026-12-14: driver data does not apply to a normal speaker, and
  the pick between a normal speaker and an active speaker must be plain), the architect of the tuning toolbox
  rebuild (#6400)
- **Supersedes (partial):** [ADR-0323](0323-speaker-setup-binds-by-driver-computes-on-read.md) §2, for a
  target with the role `full_range` only
- **Relates to:** [ADR-0212](0212-way-1-reuses-the-existing-layers-it-does-not-fork-them.md),
  [ADR-0328](0328-the-measurement-band-is-the-audio-band.md),
  [ADR-0461](0461-tuning-code-refuses-for-three-reasons-only.md),
  [ADR-0477](0477-a-measurement-session-does-not-open-when-one-roles-outputs-differ-in-protection-numbers.md),
  [ADR-0478](0478-the-admission-of-a-whole-speaker-take-judges-each-output-against-its-own-numbers.md),
  [ADR-0486](0486-the-microphone-finds-the-level-of-a-measurement-on-a-full-range-side.md)

Part of the tuning toolbox rebuild (issue #6400).

## Context

JTS drives two kinds of speaker.

- A **normal speaker** is a finished speaker: passive on an amplifier, or powered. JTS sends it the whole
  signal. The setup stores it as `full_range_passive`. Each side is one target with the role `full_range`.
- An **active speaker** has no crossover of its own. JTS is the crossover, and each driver has its own output.

Since ADR-0323 §2 a measurement starts only when every target declares a model, a hard excitation band, a
measurement band and a longest sweep. That rule names no kind of speaker, so it also binds a full-range side.

A read of the code at `a315eac91`, with runs in process and nothing played, showed what those four values do
on a full-range side:

- The model is checked for presence only.
- The hard excitation band does not bound the sweep. The sweep is 20 Hz to 20 kHz whatever is typed
  (ADR-0328).
- The room fit and the bass fit do not read the measurement band.
- A longest sweep of 6 s or more changes nothing, because the protocol's sweep for this role is 6 s.

So on this role the four values are presence checks. A person with a finished speaker has none of them: no
datasheet names the drivers inside a bookshelf speaker. Today that person meets a setup page with driver
cards and a warning that lists no issue, and `jts-tune plan` refuses `program_measurement_inputs_invalid`
with an empty list of driver issues. The only way past is to type invented numbers as JSON.

The rule reached the full-range side in 2026-09 (issue #3507), when a passive speaker was to get the
per-driver linearization loop. That loop is not offered on a normal speaker with no subwoofer today: its
programs are `bass` and `room`.

## Decision

Items 1 to 4 and 6 are one change to the measurement inputs. Item 5 is built by two changes of its own: the
setup page and the Skill.

1. A target with the role `full_range` needs no declared value. The door of a measurement session and the
   admission at play time pass it with none.
2. With no value declared, a measurement on that target uses what the code already plays for the role: the
   band 20 Hz to 20 kHz, the sweep length of the protocol, and no protective filter. Its level cap is the
   class figure (ADR-0486).
3. A declared value still acts as it does today: a declared level cap, a declared longest sweep and a declared
   minimum crossover. Declared caps stay respected (the closed list in `AGENTS.md`, item 2).
4. What the code fills is not stored as a declaration: a run writes no draft. With no saved draft,
   `jts-tune status` lists no declared driver. A side that a saved draft lists shows the cap that the run
   uses, and `--detail` names its source as `class_default` when nobody declared it.
5. The setup page asks a normal speaker for its layout and for nothing else. The pick reads "Normal speaker"
   or "Active speaker". The Skill names the two kinds and sends a normal speaker to the room program.
6. Every other role keeps every demand. No other role passes anything that it did not pass before.

## Consequences

- A normal speaker with a registered measurement microphone can plan and run the room program with no typing.
- With nothing declared, the two sides of a speaker have the same numbers, so ADR-0477 passes. ADR-0478 and
  ADR-0484 judge each output as before.
- A speaker with no saved draft now gets the computed profile, where it got none. So it gives the refusal
  codes that a speaker with an empty saved draft gave before. For an active speaker the door of a measurement
  session refuses with the same code as before. Other refusals now name the first missing value: for
  example, the loader of the tuning declaration gives `tweeter:required_highpass_missing` where it gave
  `driver_protection_invalid`.
- With item 5 built, the setup page offers a normal speaker no field for a level cap, a longest sweep or a
  minimum crossover. A value that the store already holds is respected.
- A reasonable person might keep an optional protective high-pass field for a small full-range driver with no
  crossover. It is cut: such a driver plays whole music every day, and a measurement is quieter than that
  music (ADR-0486).
