# ADR-0498: The registry offers no pose 0.1 m behind the cabinet

- **Date:** 2026-12-15
- **Status:** Accepted. Supersedes in part
  [ADR-0366](0366-one-pose-model-a-level-found-at-the-pose-and-a-band-stated-from-it.md) (the
  `rear_behind` layout in the registry rows of `rear/express` and `rear/pair`) and
  [ADR-0436](0436-the-cardioid-default-one-pair-take-then-one-seat-trial-against-the-rear-off-base.md)
  (the `rear_behind` entry in the layouts of `rear/pair`).

Follow-up of the cardioid plan (issue #6464). It closes row A-02 of
`docs/audits/2026-12-09-tuning-toolbox-research.md`.

## Context

The registry had a layout `rear_behind`: one pose 1 m in front of the cabinet, and one pose 0.1 m
behind the back panel, both held by hand. Its text said "Use to read the cardioid null toward the
wall". `rear/express` and `rear/pair` offered it.

A pose 0.1 m behind the back panel is in the near field of the rear woofer. There the rear woofer is
12.7 dB louder than the front woofer, and a perfect cardioid dips only 2.3 dB (row A-02, derived). So
a take at that pose cannot show if the null toward the wall is there. The cardioid Skill page already
said never to judge at that pose. The registry still offered it.

## Decision

1. **The `rear_behind` layout is deleted.** `rear/express` offers `rear_express` and `rear_wide`.
   `rear/pair` offers `tournament_express`, `rear_express` and `speaker_mark`.
2. **The `behind` pose kind stays.** A run can name a pose behind the cabinet with `--poses`, at a
   distance the operator gives. The cabinet model's check uses it at 0.5 m (ADR-0353). The rear score
   still reads a run that has a front pose and a behind pose.
3. **No registered layout replaces it.** The judge of the cardioid is the seat trial, rear on against
   rear off, with the cabinet at its wall (ADR-0483).

## Why

- A take that cannot answer its question is worse than no take: its number reads like a proof.
- The page and the registry said opposite things. Now the registry says nothing that the page forbids.

Not chosen:

- **A registered layout with the behind pose at 1 m.** It is valid only with the cabinet in open
  space, and `--poses` already lets a run name that pose. The rare case does not need a registry row.
- **Delete the `behind` pose kind and the rear score.** The cabinet model's check uses the pose kind,
  and the score is valid at a far-field distance.

## Consequences

- A plan or a run that names the layout `rear_behind` is refused with
  `measurement_layout_not_offered`, like every other layout a preset does not offer.
- A round banked with the layout `rear_behind` reads as before. No reader looks a banked round's
  layout up in the registry: the manifest and each take carry their own poses, the packet keeps the
  name as text, and the rear score still reads the take behind the cabinet.
- The tests that used the layout as their example of a hand-held pose behind the cabinet now state
  that pose directly.
