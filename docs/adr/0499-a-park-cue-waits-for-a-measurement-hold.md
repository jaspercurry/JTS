# ADR-0499: A park cue waits for a measurement hold

- **Date:** 2026-12-16
- **Status:** Accepted. Adds one rule to
  [ADR-0491](0491-the-aec-bridge-parks-with-the-voice-cue.md): when a park's cue plays. The other
  rulings of ADR-0491 stand.

Issue #6131.

## Context

A measurement run holds the speaker's level at the level of the run. The record of that is the
measurement hold: one record in `jasper-control`, renewed by the run, with a 120 s lifetime. A park
cue is assistant sound, so it plays at the level that is set. A park during a run played its cue at
the level of the run, and the cue landed inside a take: one loud sound for the person, and one
spoiled take.

Two paths play a park cue (ADR-0487, ADR-0491):

- **A crash park.** `jasper-recover` plays the cue that its park record says is owed.
- **A self-park.** The voice daemon or the AEC bridge finds a fault that a restart cannot fix, plays
  the cue and exits 78. Exit 78 is a success status of the unit, so the unit ends `inactive` and the
  sweep of `jasper-recover` never sees it.

## Decision

1. **The cue reads the hold first.** `play_park_cue` reads the measurement hold through the one
   reader (`read_measurement_hold`) before it opens a playout. While a hold is live it plays nothing
   and answers `deferred`.
2. **A crash park keeps its cue owed.** `jasper-cues park` exits 75 on `deferred`. `jasper-recover`
   keeps `cue=owed` in the park record and logs `event=recovery.cue_deferred`. A later pass plays the
   cue.
3. **A self-park waits in start-up.** The process that parks owns its cue. While a hold is live it
   stays in start-up, extends its start timeout (`EXTEND_TIMEOUT_USEC`), reads the hold every 5 s,
   plays the cue one time when the hold ends, and then exits 78 as before.
4. **A hold that cannot be read does not defer.** The cue plays.
5. **With no hold, nothing changes:** the same cue, at the same level, one time. A missing microphone
   stays silent (ADR-0340).

## Why

- A cue that never plays is silent deafness (non-negotiable 6). A cue at the level of a run is one
  loud sound and one spoiled take. So an unknown hold state plays the cue, and a known live hold
  delays it.
- One reader of the hold, and one function that plays a park cue, keep the rule in one place.

Not chosen:

- **Skip the cue during a hold.** After the run the person finds a deaf speaker and heard no cue.
- **Exit 78 at once and let the sweep play the cue later.** Only `jasper-recover` (root) writes the
  park record, the sweep lists only `failed` units, and a deliberate park owes no cue. This option
  needs a second writer of the record, a sweep of `inactive` units and a new rule for deliberate
  parks: more machinery than one wait loop.
- **Send `READY=1` before the wait.** Callers do not wait, but a parked unit then shows `active`,
  which is false.
- **Lower the gain of the cue to offset the level of the run.** That is a second level rule beside
  the one volume path.

## Consequences

- A self-parked unit shows `activating` for as long as the hold lasts. The doctor reports the unit as
  not running, which is true.
- A caller that waits for the start job of the unit waits with it and can time out: the bridge
  restart of the echo-cancel reconcile pass, `jasper-usbmic-apply`, and the unpark step of the
  install. The result for voice is the same as before (parked). The caller then fails with a timeout
  and not with a named fault. `jasper-voice` is ordered after the bridge, so its start job waits
  behind a bridge that waits.
- The longest delay after the hold ends: 5 s for a self-park. For a crash park, the cue plays on the
  next sweep pass that finds the unit `failed` again: minutes, bounded by the restart burst of the
  unit.
- A hold whose owner died stops the cue for at most its 120 s lifetime.
- A read of the hold that times out on a busy speaker plays the cue at the level of the run. This is
  accepted: before this ADR every park cue did.

## Removal condition

The wait goes when the assistant level no longer follows the level of a measurement run.
