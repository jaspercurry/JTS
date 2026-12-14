# ADR-0480: The rear document holds only what the stage plays

- **Date:** 2026-12-14
- **Status:** Accepted. Supersedes (partial)
  [ADR-0318](0318-rear-calibration-separates-acoustic-targets-from-electrical-settings.md): the
  `acoustic_targets` case, the handoff metadata (`phase_convention`, `geometry`, `reference`,
  `conditions`, `valid_band_hz`, `assumptions`, `included_stages`), the FIR rear, the front chain,
  the boundary filter lists and `common_delay_ms`. Supersedes (partial)
  [ADR-0322](0322-rear-calibration-is-a-candidate-section.md) "v1 limits": the refused `fir` mode and
  the wall-gap mismatch warning, whose inputs are gone. Supersedes (partial)
  [ADR-0324](0324-cardioid-headroom-is-the-stages-evaluated-peak.md) and
  [ADR-0326](0326-rear-stage-may-boost-within-the-headroom-charge.md) where they charge the front chain.

Part of the cardioid plan (issue #6464).

## Context

A cardioid cabinet has a front woofer, an identical rear woofer and a tweeter. The rear stage makes
the rear woofer's signal: a bass branch (in phase, low-passed) and a cancellation branch (inverted,
delayed, band-passed). The null needs the direct path to carry the same phase as the branch filters,
on the front woofer and the tweeter alike.

The schema-1 document could do much more. It had a front chain with gain, EQ, invert and mute,
boundary filters on both sides, a common delay, a FIR mode, an acoustic-targets case, and metadata
that no code read. So it was a second owner of level beside linearization and the room program. The
tweeter got only the common delay, so the all-pass twin the null needs could not be written at all.
The measured fit (`rear_fit.py`, the `rear-fit` view, `rear-design.py`) wrote schema 1; a computed
recipe replaces it.

## Decision

1. **The rear stage changes the rear woofer's signal, and only phase on the direct path, the same on
   the front woofer and the tweeter.**
2. **The document is schema 2** and holds only what the stage plays: `kind`, `schema`,
   `sample_rate_hz`, `direct_allpass`, `rear` (`bass` and `cancellation`), `rear_muted` and `basis`.
3. **`direct_allpass`** is 0 to 4 second-order all-pass sections, `{freq, q}` each, with
   `0 < freq < Nyquist` and `0 < q <= MAX_ALLPASS_Q`. Each compiles to one CamillaDSP `Biquad`
   `Allpass`, and the stage applies the same filter names to the front woofer and the tweeter. An
   empty list emits nothing on either channel.
4. **The rear branches** keep their shape, filter vocabulary and limits, with one change:
   `delay_ms >= 0`. The branches are delayed against the direct path. Nothing delays the direct path.
5. **`basis`** is one free JSON object that says what made the document (recipe inputs, a round
   id). The reader checks only that it is an object. The stage and the evaluator never read it.
6. **A schema-1 document is refused by shape**, like any unknown schema. There is no migration. A
   stored schema-1 section refuses as `rear_calibration_invalid` at the candidate door and at the
   emitter. The graph verifier cannot prove the stage, so neither the running graph nor a re-emit
   passes. A speaker whose applied tune still holds a schema-1 rear section plays nothing after the
   update: every output is muted, as for any rear section that does not read, until a tune is
   applied. No speaker held one when this landed.
7. **One evaluator.** `branch_chain.rear_stage_response` gives the rear sum and the direct path (the
   all-pass product, magnitude 1). The program charge reads the emitted graph (ADR-0385), so with no
   front gain and no boundary filters the stage's charge is the rear branches' sum only.

## Consequences

- Level on the direct path has one owner per concern again: linearization and the room program.
- The tweeter takes the same all-pass as the front woofer, so the direct path stays one phase.
- The contract schema reads every limit from `rear_calibration`, and one test feeds the same
  documents to the reader and the schema.
- A rear document can no longer fix the front woofer's response or the wall's boundary loss. That
  work belongs to linearization and the room program.
- No FIR rear. A FIR stage would need its own decision, with its latency on the direct path.
- A branch cannot lead the direct path. The seed clamps a negative relative delay at 0.
- **Rejected: keep a direct-path delay.** It is latency with no use. Timing between the woofer and
  the tweeter belongs to the driver timing program.
