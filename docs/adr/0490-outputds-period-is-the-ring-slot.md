# ADR-0490: outputd's period is the ring slot, not a setting

- **Date:** 2026-12-14
- **Status:** Accepted. Supersedes (partial)
  [ADR-0261](0261-the-grouping-and-dac-content-rings-are-128-frame-16-slot-s16-and-governed.md)
  (rule 1's clause that a resolved `JASPER_OUTPUTD_PERIOD_FRAMES` must equal the slot; the slot size
  and the other three rules stay).

Step A-2 of the [2026-12-14 architecture review](../audits/2026-12-14-architecture-review.md), tracked
on issue #6485. Closes #2147 ("make the slot derivable") as not planned.

## Context

- Every content path into `jasper-outputd` is a shared-memory ring: the central content ring, the
  active-endpoint ring (the single-DAC active lane and the dual-Apple composite) and the bonded
  member's DAC content ring. A ring's slot is 128 frames, a compile-time constant
  (`jasper_ring::RING_SLOT_FRAMES`, ADR-0261 rule 1).
- outputd still read its period from `JASPER_OUTPUTD_PERIOD_FRAMES`, with a packaged default of 1024.
  It then refused any value other than 128. So the default was a value no box could run, and a DAC
  profile with no declared latency floor got 1024 and outputd did not start.
- Python carried the same number as a setting, as a per-DAC floor axis, as a preflight and as doctor
  rows. Most of that code explained why the two numbers disagreed.

## Decision

1. **outputd's content period is `RING_SLOT_FRAMES`** on every ring path. It is not read from the
   environment and Python does not write it. There is no period setting and no per-DAC period floor.
   The fake backend (the parked arm for an unrecognized DAC: no ring, no DAC) keeps its own tick
   constant.
2. **The DAC buffer stays a setting** (`JASPER_OUTPUTD_DAC_BUFFER_FRAMES`, with its per-DAC floor),
   because hardware varies there. Its rule is: at least two ring slots.
3. **Python reads the slot size from one owner** (`jasper.dsp_control.fanin_coupling.RING_SLOT_FRAMES`,
   pinned against the Rust layout). No second literal.
4. **The writer of `outputd.env` drops the retired key** from a box that still has it. No reader keeps
   the old key.
5. STATUS still reports `period_frames`, so a reader can see the value in use.

## Consequences

- A DAC profile with no declared floor starts. The "packaged default 1024 cannot arm the lane" case of
  ADR-0261 rule 1 is gone.
- The first hardware reconcile pass after the deploy rewrites `outputd.env` once, which restarts
  outputd once.
- A slot that is not 128 frames is not supported and is not planned (#2147). It would be a change to
  the ring layout, for every ring on the box, under a new decision.
- The multiroom period gate (`LANE_REFUSED_PERIOD` and its callers) can no longer refuse. It is
  deleted in a follow-up step.
