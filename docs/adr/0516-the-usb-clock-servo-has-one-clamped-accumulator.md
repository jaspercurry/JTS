# ADR-0516: The USB clock servo has one clamped accumulator

- **Date:** 2026-12-25
- **Status:** Accepted. Amends [ADR-0109](0109-the-combo-host-clock-servo-observes-resampler-correction.md):
  its conditional integration is replaced.
- **Context:** ADR-0109 kept the host-clock servo from winding up by conditional integration: a step
  deeper into the ±1000 ppm limit was refused, but only while the error was at least half the probe
  step (150 ppm). Below that the accumulator had no limit. A host that passed the probe and then
  stopped following by 100 ppm wound it by 5 ppm each second, and after the error reversed the
  command stayed at the limit until the accumulator came back. The `l1_warn` state (demand above
  2500 ppm for 30 s) could only be that wind-up: the lane resampler's authority is ±500 ppm, so no
  measured offset can ask for so much. The cushion decay read `l1_warn` as failed timing and raised
  the buffer.
- **Decision:** The commanded bias is the integrator. Each locked tick sets it to
  `clamp(command − Ki × correction, ±1000 ppm)`; the probe baseline seeds it when the ladder locks,
  and every session and probe boundary sets it to 0. There is no second term, no accumulator behind
  the clamp and no frozen state.
  - "Saturated" is `|command| ≥ 1000 ppm`. A saturated command with the correction still wrong by
    more than the L2 threshold for 10 ticks demotes to `l2_fallback`, as before.
  - The ladder has four states. `l1_warn` is deleted, and with it the `clock_adjusting` phase, the
    "clock tracking under strain" texts and the incident `usbsink.clock_tracking_warn`.
- **Consequences:**
  - The command leaves the limit on the first tick after the error reverses.
  - A host held at the limit with a residual below the L2 threshold stays `l0_locked`; the lane
    resampler carries the residual, `host_clock.correction_ppm` shows it, and the cushion stays
    down. `event=fanin.host_clock_saturated` marks the moment the command reaches the limit.
  - The gain, the probe, the write rate and the demotion rule do not change.
