# ADR-0523: The closed loop alone decides about a USB host clock

- **Date:** 2026-12-26
- **Status:** Accepted. Amends
  [ADR-0109](0109-the-combo-host-clock-servo-observes-resampler-correction.md) (the probe),
  [ADR-0276](0276-usb-buffer-acquisition-overlaps-the-timing-check.md) (what allows reuse of the
  buffer), [ADR-0314](0314-the-host-clock-has-one-correction-observable.md) (the probe fields) and
  [ADR-0516](0516-the-usb-clock-servo-has-one-clamped-accumulator.md) (the demotion limit).
- **Context:** Each USB session began with a test of the host: 4 s at neutral pitch, 15 s with a
  300 ppm step, and one retry. Saved logs hold 156 results. The step pushed the lane to 400 ppm or
  more of its 500 ppm limit in 91 of them, and three sessions with Macs that pass at other times
  failed for good.
  In a simulation with the real inner loop, a host at +58 ppm locked after 21 s with the test and
  after 2 s without it. The servo finds a host that does not obey by itself: its command goes to the
  limit and the error stays. But the limit for that error was 150 ppm, more than the offset of most
  crystals, so only the test found such a host.
- **Decision:** There is no test signal. In a new session the pitch stays neutral until the lane
  fill has been at rest for 2 s (at most 120 s). Then the ladder goes to `l0_locked`, and the
  command starts at the negated correction.
  - A command at its ±1000 ppm limit with a correction still wrong by more than 20 ppm for 10 ticks
    demotes to `l2_fallback` with the reason `lost_authority`. That is the only verdict about a
    host. It stands until the session ends or the capture device opens again.
  - `l0_locked` allows reuse of a settled buffer. A demotion takes that back and refills the buffer.
  - The ladder state `probing` is now `waiting`. The STATUS object `host_clock.probe` and the
    fallback reason `probe_noncompliant` are gone.
- **Consequences:**
  - A host that obeys gets the steady clock about 20 s earlier, and no 300 ppm step.
  - A host that ignores the control is `l0_locked` until the command has reached its limit: about
    6 minutes at 58 ppm, 1 minute at 250 ppm. The lane resampler carries the error in that time, as
    it does after the demotion. A host with less than 20 ppm of error stays `l0_locked`.
  - Given up: a host at the limit with 20 to 150 ppm left is now demoted.
  - A host more than about 670 ppm off falls back, as before: its fill does not come to rest.
  - No saved log is from a Windows computer. The numbers for hosts that disobey are from the
    simulation.
