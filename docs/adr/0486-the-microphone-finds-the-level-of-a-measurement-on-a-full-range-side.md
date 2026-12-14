# ADR-0486: The microphone finds the level of a measurement on a full-range side

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** the architect of the tuning toolbox rebuild (#6400). The figure is a code default for a cap
  that nobody declared; it is not on the closed list in `AGENTS.md`.
- **Supersedes (partial):** [ADR-0212](0212-way-1-reuses-the-existing-layers-it-does-not-fork-them.md), the
  level figure of `full_range` ("taking the stricter of the woofer/tweeter floor-test and level figures");
  [ADR-0382](0382-a-tweeters-cap-is-declared-or-derived-else-the-plan-refuses-by-name.md), the sentence
  "a full-range driver's is −65 dBFS"
- **Relates to:** [ADR-0328](0328-the-measurement-band-is-the-audio-band.md),
  [ADR-0485](0485-a-full-range-side-of-a-speaker-needs-no-driver-declaration.md)

Part of the tuning toolbox rebuild (issue #6400).

## Context

Four things bound the level of a measurement. None of them moves here.

- `devices.volume_limit` is 0.0 and the fader clamp holds the fader at 0 dB or under. So no measurement is
  louder than full-scale music at the top of the volume range.
- The fader of a run is the smaller of 0 dB and the cap. The stimulus of a take peaks 12 dB under that fader.
- The level probe starts at −60 dBFS at the output. It steps up 6 dB at a time until the microphone reads the
  target: 74 dB SPL at the seat, 2 dB each way.
- The SPL stop ends the run at 85 dB SPL. It needs the sensitivity of the microphone, and a run does not
  start without it.

The cap is the declared one. With none declared it is a class figure. For the role `full_range` the class
figure is −65 dBFS: ADR-0212 gave the role "the stricter of the woofer/tweeter floor-test and level figures",
and the tweeter's figure was sized for a naked driver tone with no protective high-pass. ADR-0382 restated it.

With that figure, a full-range side with no declared cap gets a probe of one burst at −77 dBFS, and takes
that peak at −77 dBFS. That is 77 dB under the level that music reaches at the same output. If the microphone
hears it depends on the amplifier. When it does not, the run stops with `level_unreachable`.

A full-range side is not a naked tweeter. It is a finished speaker, or one driver that plays whole music at
up to 0 dBFS every day. ADR-0328 records the owner's ruling for the band: a speaker asked to play a note
outside its range at measurement level does not play it, and nothing is damaged.

## Decision

1. The class figure of the role `full_range` is 0 dBFS, the figure of the low-frequency class. With no
   declared cap the fader of a run is 0 dB, the probe may step from −60 dBFS up to −12 dBFS, and a take peaks
   at −12 dBFS at most.
2. The microphone finds the level inside that range. The target, the SPL stop, `volume_limit` and the fader
   clamp do not change and stay as strong.
3. A declared cap still wins.
4. The tweeter class keeps ADR-0382.

## Consequences

- A normal speaker with nothing declared measures at 74 dB SPL at the seat when the range allows it,
  whatever the gain of its amplifier. When the range does not allow it, `level_unreachable` stops the run.
  When the microphone read a burst, the refusal gives that reading, the level of the room and the target.
- The probe of such a speaker can have nine bursts where it had one. The price of its room run rises from
  134 s to 153 s.
- When the microphone reads too low (a wrong calibration file, a covered capsule), the probe can step up to
  −12 dBFS before the run gives up. That burst is 12 dB under full-scale music at the top of the volume
  range.
- A reasonable person might keep a low default cap as a margin. It is cut: the margin made the tool
  unusable on the speaker that most people have, and the limits that protect hearing do not depend on it.
