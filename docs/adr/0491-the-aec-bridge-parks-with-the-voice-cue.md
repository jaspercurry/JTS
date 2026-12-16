# ADR-0491: the AEC bridge parks with the voice cue, and a park's cue is owed until it plays

- **Date:** 2026-12-14
- **Status:** Accepted. Amends (partial)
  [ADR-0487](0487-one-resiliency-protocol.md) decision 2 (the clause "Other units have none"; the
  ladder and the two existing class actions stay).

Step R-2 of the [2026-12-14 architecture review](../audits/2026-12-14-architecture-review.md), tracked
on issue #6485.

## Context

- ADR-0487 gives two units a class action when they park: CamillaDSP captures its ALSA evidence, and
  voice plays the park cue (non-negotiable 6: no silent deafness). Step R-2 takes the box reboot away
  from voice, control and the AEC bridge.
- The adversarial review of R-2 traced a bridge crash loop on the branch. The bridge spends its burst
  and stays `failed`. Voice keeps its capture socket open and gets no frames, so its heartbeat stops
  and `WatchdogSec=` kills it about every 40 s. That is about 7 starts in 300 s, under voice's burst of
  20. So voice never reaches `failed`, its hook never runs, and no cue plays. Music plays, wake does
  nothing, and nothing tells the owner.
- Before R-2 the same loop rebooted the box, and after three boots the boot-loop guard left it in the
  same quiet state. So the quiet state is old. R-2 would have made it the first state.
- The same review found that a park's cue could be lost: the record was written first, and a cue that
  could not play (fan-in restarting at that moment) was logged and never tried again.

## Decision

1. **The AEC bridge has a class action: the voice park cue.** Its unit gets
   `OnFailure=jasper-recover@%n.service`. A parked bridge means a deaf speaker, so it speaks the same
   cue as a parked voice. The bridge's deliberate exits (66, 78) stay silent: `SuccessExitStatus=`
   keeps the unit out of `failed` (ADR-0340).
2. **A park's cue is owed until it plays.** The park record carries whether the cue played. The sweep
   plays an owed cue on its next pass. A cue plays once for one park.
3. **An edge that cannot take the lock leaves the park to the sweep.** It does not go on without the
   lock. The sweep is level-triggered, so it finds the failed unit within one period.
4. Control has no class action. A parked control makes no speaker deaf.

## Consequences

- Three units can speak the park cue: voice, the bridge, and (through its own daemon) a voice that
  parks itself with exit 78. The cue id is the one the bridge's config fault already uses; its words
  fit a crash loop loosely. A cue with better words is a registry change, not a protocol change.
- A cue can now play up to one sweep period after the park, when fan-in was down at the park.
- While the bridge is parked, voice is still killed by its watchdog about every 40 s. That is old
  behavior, it is now bounded by the sweep's retries and not by a reboot, and it is not fixed here.
  The unit classes of ADR-0487 decision 3 (step R-5) are the place to tie voice to its capture source.
