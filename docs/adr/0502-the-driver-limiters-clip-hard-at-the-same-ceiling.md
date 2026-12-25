# ADR-0502: The driver limiters clip hard at the same ceiling

- **Date:** 2026-12-25
- **Status:** Accepted. Amends the wording of
  [ADR-0322](0322-rear-calibration-is-a-candidate-section.md),
  [ADR-0324](0324-cardioid-headroom-is-the-stages-evaluated-peak.md) and
  [ADR-0326](0326-rear-stage-may-boost-within-the-headroom-charge.md): their "soft-clip limiter" is
  the per-driver limiter, and their "−1 dBFS soft-clip margin" is the −1 dBFS clip limit.
- **Context:** Each driver lane of an active graph ends in a CamillaDSP `Limiter`, emitted with
  `soft_clip: true`. In CamillaDSP 4.1.3 (`src/filters/limiter.rs`) that shape subtracts a cube from
  every sample; it has no threshold. From that formula, a sine 5 dB below the −1 dBFS limit gets
  1.2 % distortion, and one at the limit 4.2 %. A measurement sweep peaks at −12 dBFS, which is also
  the measurement graph's limit, so the graph adds a third harmonic to each take (−27.6 dB at session
  fader 0, −48.5 dB at −10) that the harmonic reading takes for the driver's. No ADR gives a reason
  for the shape.
- **Decision:** Every emitter writes `soft_clip: false`. Every `clip_limit` stays (−1 dBFS household,
  −12 dBFS startup and measurement). The graph doors judge a limiter by its type, its place in the
  chain and its `clip_limit` ceiling, not by its shape: a missing or too high `clip_limit` refuses as
  before, and a saved graph with `soft_clip: true` stays approved until its next emission.
- **Consequences:**
  - The peak ceiling does not change: with either shape no sample passes `clip_limit`. Below it the
    limiter changes no sample, so it adds no distortion.
  - The level just below the limit is higher, because the cube also made it quieter: about 1 dB for a
    sine at the limit (the largest RMS increase is 1.03 dB), 0.25 dB at 6 dB below, 0.06 dB at 12 dB
    below. Admission never counted that loss, so no driver cap moves. The SPL stop reads the
    microphone against the same ceiling, so it sees the higher level.
  - A sine more than about 1.25 dB over the limit distorts more than before. The program charge
    (ADR-0385) keeps a steady tone through the static tune at most 1 dB over the limit. A preference
    boost at high volume can pass that (ADR-0121). So can loud deep bass on a tune with a bass
    section, most of all the attack of a note, before the compressor lowers the boost (ADR-0359), and
    a short peak of a full-scale master at 100 % volume.
  - The emitted text moves once, and with it the config sha256 and the played-graph fingerprint. The
    install's sound reconcile emits the saved tune again and loads it as an in-place parameter edit.
  - A take from before this change holds the graph's own third harmonic. Do not read its H3 as the
    driver's when the session fader was near 0.
  - Rejected: a soft limit for the household and a hard one for measurement (the sweep would not
    measure the graph that plays).
