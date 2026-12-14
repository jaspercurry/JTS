# Rear calibration document — tuning fields

What the fields of the `jts_rear_calibration` document mean
(`jasper/active_speaker/rear_calibration.py`, `read_rear_calibration`).
Decisions live in [ADR-0316](adr/0316-rear-woofer-outputs-have-a-physical-variant-identity.md),
[ADR-0322](adr/0322-rear-calibration-is-a-candidate-section.md),
[ADR-0425](adr/0425-the-rear-seed-is-computed-from-the-declared-geometry.md)
and [ADR-0480](adr/0480-the-rear-document-holds-only-what-the-stage-plays.md).
Example: [`docs/examples/rear_calibration_electrical_example.json`](examples/rear_calibration_electrical_example.json)
(the seed for woofers 330 mm apart, with the front panel 0.5 m from the wall).

## Authoring path

A document enters as the `rear_calibration` section of a `jts_prescription`
document. `jts-tune save` banks it onto the document's `base` (a fingerprint;
left out, the tuning base); the existing baseline-profile apply
(`jts-tune apply <fingerprint>`) is the only path that carries a banked
candidate onto the box. See [ADR-0322](adr/0322-rear-calibration-is-a-candidate-section.md).

## Fields and bounds

`jts-tune schema rear_calibration --detail` prints every field, type and range.
The schema does not state these meanings:

- `direct_allpass` runs, identical, on the front woofer and the tweeter. It
  changes phase only: the direct path has no gain, delay, polarity or mute.
- A rear branch's `delay_ms` is relative to the direct path, and never negative.
- `rear_muted: true` mutes the summed rear output, whatever the branch gains.
- `basis` says what made the document. The stage never reads it.

A pure delay of τ seconds at frequency f Hz has phase `-360 · f · τ` degrees.

## What's operational, provisional, and unmeasured

**OPERATIONAL** (live code): document validation (`read_rear_calibration`);
stage compile (`compile_rear_stage`), reachable via `jts-tune check <doc>
--preview --round <pair round>` at the declared cabinet's outputs
(`compiled_stage`); the seed in `jts-tune schema rear_calibration --round
<round> --detail` (`seed`). The seed is computed from that round's declared
rear woofer spacing and wall gap, and its trim from the round's pair take at
the mark (ADR-0425).

**PROVISIONAL** (computed, not measured): the seed, a two-point-source design
that the seat trial judges.

**MEASURED:** the front/rear/both pair take reports `rear_polarity` and
`arrival_gap` in `crossover_v2/rear_views.py`. See the Skill's
[cardioid page](../jasper/skills/jts-tuning/reference/cardioid.md) for results
and their limits.
