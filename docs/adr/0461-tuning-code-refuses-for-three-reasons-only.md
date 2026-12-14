# ADR-0461: Tuning code refuses for three reasons only

- **Date:** 2026-12-09
- **Status:** Accepted. Supersedes (partial)
  [ADR-0343](0343-the-room-cut-floor-is-a-disclosure-not-a-refusal.md) §3: `taper_violated`, the
  per-filter and per-side boost caps and the spatial boost admission no longer refuse; they advise.
  Supersedes (partial)
  [ADR-0369](0369-the-gating-v2-and-room-correction-regime-plans-are-archived.md) §2: the room boost
  caps report against `admit_boost`'s evidence; they no longer enforce it. Supersedes (partial)
  [ADR-0256](0256-the-room-ceiling-follows-the-applied-tunes-trusted-floor-and-room-correction-is-per-cabinet.md)
  §4: "nothing corrects above the ceiling" is no longer enforced; a room filter above the ceiling
  is accepted with a `filter_outside_region` advisory.

## Context

The measurement doctrine gives judgment to the model: code computes and executes, the model
judges, the person handles the room. The seven document doors did not follow it. At `9c290493b`
they held 60 refusal codes: 29 for shape, 3 for a hard limit, 1 for integrity, 18 for a taste rule
(for example "no boost above Q 8", "at most 8 room filters", "a room boost needs 3 positions"),
and 9 that mixed two classes in one code. A safe choice by the model was refused, and the refusal
carried no number. Some taste limits were also checked a second time below the door, in the
emitter and in the candidate re-check.

The owner decided on 2026-12-09 (research report
`docs/audits/2026-12-09-tuning-toolbox-research.md` §5.2; plan
[#6400](https://github.com/jaspercurry/JTS/issues/6400)).

## Decision

1. **Three reasons to refuse.** A tuning door, the composer and the apply path refuse only for:
   - **shape**: the document is malformed, or the DSP cannot realise it (this includes a graph
     that does not fit in the program headroom);
   - **a hard limit**: the non-negotiables in `AGENTS.md` and the protections they name (the
     `volume_limit` and volume clamps, the SPL stop, the declared driver caps, the tweeter
     protection floor, the declared minimum crossover slope, a trim at most 0 dB);
   - **integrity**: a record does not match the evidence it names.
2. **Every other rule is an advisory.** The choice is allowed. The answer carries
   `{code, section, at, value, limit, unit}`. An advisory keeps the code its refusal had.
3. **One home for advisories.** A door puts them in its section receipt under `advisories`, and
   the check verb lists them. A threshold stays one named constant, and the schema verb publishes
   it as an advisory threshold.
4. **One code, one class.** A code that mixes a hard limit or a shape rule with a taste rule is
   split before the taste half becomes an advisory. The hard half keeps its function, its place
   and its strength, and its tests do not change.
5. **A taste limit is checked once, at its door.** A copy below the door is deleted. Shape,
   hard-limit and integrity checks below the door stay.
6. **Execution bounds stay refusals.** The retry cap of a run, a muted measurement output and the
   rig-clear attest are not taste rules.
7. **No migration.** A banked round stores digests of the contracts it was judged under. After a
   bound changes, an old round reads as "contract not current". Old rounds need not load.
8. **Cardioid waits.** The rear door and the rear geometry preflight keep their rules until the
   owner ends the cardioid freeze.

## Consequences

The model can make any safe choice and sees what it costs. The doors get smaller. `schema` shows
two lists: limits that refuse, and thresholds that advise.

Given up: code no longer stops a poor choice that is safe (a very narrow boost, a filter far
outside the measured band, twenty room filters). The 64 KiB document cap is the only bound on
filter count. A reasonable person might keep a hard count cap; the owner's rule is no nanny.

Rejected:

- Advisories with a severity word and no number: a verdict word with no number is one of the
  shapes this decision removes.
- A switch that turns a refusal into an advisory per call (`--force`): two behaviours for one
  rule, and the model would learn to pass the flag.
