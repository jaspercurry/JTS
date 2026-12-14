# Rear calibration document — tuning fields

What the fields of the `jts_rear_calibration` document mean
(`jasper/active_speaker/rear_calibration.py`, `read_rear_calibration`).
Decisions live in [ADR-0316](adr/0316-rear-woofer-outputs-have-a-physical-variant-identity.md),
[ADR-0322](adr/0322-rear-calibration-is-a-candidate-section.md),
[ADR-0479](adr/0479-the-cardioid-is-computed-from-the-cabinet.md)
and [ADR-0480](adr/0480-the-rear-document-holds-only-what-the-stage-plays.md).
Example: [`docs/examples/rear_calibration_electrical_example.json`](examples/rear_calibration_electrical_example.json)
(the recipe for a cabinet 0.20 m wide, 0.35 m high and 0.22 m deep, with one side).

## Authoring path

`jts-tune fit rear --out <document.json>` writes the `rear_calibration` section
of a `jts_prescription` document from the declared cabinet. `jts-tune save` banks it onto the document's `base` (a fingerprint;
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
(`compiled_stage`); the recipe (`rear_recipe.py`, ADR-0479), which `fit rear`
computes from the declared cabinet size and toe-in, and `jts-tune schema
rear_calibration --round <round> --detail` shows as `recipe` for that round's.

**PROVISIONAL** (computed, not measured): the recipe. Its path constant comes
from models; no real cabinet has confirmed it yet (ADR-0479).

**MEASURED:** the front/rear/both pair take reports `rear_polarity` and
`arrival_gap` in `crossover_v2/rear_views.py`. See the Skill's
[cardioid page](../jasper/skills/jts-tuning/reference/cardioid.md) for results
and their limits.
