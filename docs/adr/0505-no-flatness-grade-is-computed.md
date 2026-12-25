# ADR-0505: No flatness grade is computed

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes in part
  [ADR-0194](0194-the-flat-spec-frame-and-its-ceiling.md) (the grade and its ceiling) and
  [ADR-0202](0202-audibility-weighted-co-metrics-beside-the-band-grade.md) (decisions 1 and 2: the
  co-metrics and the acceptance metric).
- **Context:** `evaluate_flat_spec` graded a curve against the three speaker spec bands and their
  tolerances. No page, answer, gate or tool read the grade: its last readers were deleted in
  September 2026. Its two callers used other parts of the report. One used the reference level, to set
  the 0 dB of a saved curve. One used the band edges, for `jts-tune view directivity`. The co-metrics of
  ADR-0202 (NBD and SM) are not in the code.
- **Decision:**
  1. JTS computes no flatness grade: no pass or fail, no deviation against a tolerance, no room
     entanglement mark on a band. `evaluate_flat_spec`, its report and `EntanglementFloor` are deleted.
  2. The spec bands stay in `band_ladders` as a ladder. The gate sweep and the directivity view cut the
     spectrum with them.
  3. `flat_spec.reference_level_db` stays: the power mean over the low-mid band (250 Hz to 2 kHz), on
     the span where the curve is trusted. No band above 2 kHz goes into that zero (ADR-0194).
- **Consequences:**
  - "How flat is it, and is that real" has these answers: the residual of each driver fit, the repeat
    spread, and the `flatness_rms_db` of each series in the packet. They are numbers, not verdicts.
  - ADR-0202 decision 3 stands: the target of the fitter moves only on measured evidence.
  - A directivity set or a saved curve with no bin in the reference band is refused, as before.
  - Rejected: show the grade on a page. A flat tolerance does not follow what a person hears
    (ADR-0202), and a verdict that nothing acts on is one more number to explain.
