# ADR-0487: One resiliency protocol: systemd restarts, one sweep retries, a park is deliberate

- **Date:** 2026-12-14
- **Status:** Accepted. Supersedes
  [ADR-0267](0267-the-aec-bridge-restart-ladder-matches-controls.md). Supersedes (partial)
  [ADR-0146](0146-userspace-liveness-is-two-software-layers-and-three-deferred-dials.md) (the reboot
  ladder of voice, control and the AEC bridge; `SystemSupervisor` stays),
  [ADR-0175](0175-a-failed-camilla-recovery-parks-the-core-graph-once.md) and
  [ADR-0264](0264-the-camilla-recovery-is-evidence-and-one-bounded-restart.md) (the park that waits
  for a human; the evidence capture stays). Meets the removal condition of
  [ADR-0251](0251-jasper-control-parks-on-a-bind-failure.md).
  [ADR-0409](0409-outputds-stop-hook-only-records-the-park.md),
  [ADR-0340](0340-microphone-absence-is-silent.md) and
  [ADR-0226](0226-constrained-hardware-doctrine-push-dont-pull-no-spawns-one-interpreter.md) stand.

Track R of the [2026-12-14 architecture review](../audits/2026-12-14-architecture-review.md), tracked
on issue #6485.

## Context

The speaker must come back by itself after a fault. The review counted 41 recovery mechanisms in
four forms (unit files, shell, Python, Rust) and no single rule.

- A crash loop in voice, control or the AEC bridge rebooted the box and stopped the music.
- CamillaDSP parked "until a human". mux, the renderers and the web units stayed `failed`.
- Restart settings came in six hand-copied shapes, and eight records each tuned one unit.
- Recovery left no common event, and two park records had two schemas.

A spike on a lab speaker (systemd 257) measured what systemd does:

- A drop-in always beats a unit's own file, and a prefix drop-in also covers every oneshot and
  template of that prefix. A prefix drop-in can therefore not be "the default that a unit overrides".
- `OnFailure=` fires on every failed run, not only when the burst is spent. A hook must read the
  unit's `ActiveState`.
- `Upholds=` restarts a deliberate exit-78 park. A transient retry timer loses its edge when a start
  is refused. A static timer that starts `failed` units has neither fault.

## Decision

1. **Daemons are crash-only and systemd supervises them.** A JTS process restarts another unit in two
   cases only: a change of config or hardware, through one helper per language; and a listed wedge
   detector for a third-party daemon that cannot report its own hang (today: AirPlay after its AP2
   wedge, and librespot from mux).
2. **One ladder.**
   - Rung 1: systemd restarts a crashed unit after a short delay, up to its burst.
   - Rung 2: the burst is spent and the unit is `failed`. One shell path, `jasper-recover`, records the
     park, runs the unit's one class action, and starts the unit again every three minutes, without
     end. It runs from one timer (a level-triggered sweep) and, for a unit that has a class action,
     from `OnFailure=` (so the action is prompt). It never resets a failure count and never reboots.
   - Class actions: CamillaDSP captures its ALSA evidence. Voice plays the park cue
     (non-negotiable 6). Other units have none.
3. **Two unit classes, written in the unit files.**
   - *Core, reboot:* fan-in and outputd keep `StartLimitAction=reboot` in their unit files, because a
     reboot can clear a driver wedge, and because the boot-loop guard reads that line there.
   - *Everything else* does not reboot the box: CamillaDSP, mux, the renderers, voice, control, the
     AEC bridge, the web pages and the rest. A unit of this class that differs from the default
     values (`Restart=on-failure`, `RestartSec=2`, a burst of 5 in 300 s) says why beside the value.
   - The unit file owns its restart values, its OOM score and its memory limit. No table copies
     them. `docs/daemons.md` lists each daemon with its class. There is no prefix drop-in.
4. **A deliberate park is not retried until its cause changes.** There are three: exit 78 (a config
   refusal), exit 66 (no input; silent by ADR-0340; udev brings it back), and the tweeter topology
   gate (non-negotiable 2). Each names what un-parks it. No other state waits for a human.
5. **Hang detection is `WatchdogSec=`** with one progress-gated heartbeat per language. A unit whose
   heartbeat proves nothing has no `WatchdogSec=`.
6. **A reconciler is for state systemd cannot see** (hardware, env files). One shape: observe, plan,
   apply, report. One writer per file. `reset-failed` belongs to a restart for a changed config or
   changed hardware. A failure path never resets fan-in or outputd (ADR-0409).
7. **One park record:** one schema, one directory under `/run`, one reader.
8. **The box floor:** the hardware watchdog, pinned in the repo; the boot-loop guard; and
   `SystemSupervisor` for a starved userspace (ADR-0146). The last two write one reboot record.
9. **Every recovery writes one line:** `event=recovery.parked`, `recovery.retry` or
   `recovery.recovered`, with `unit=`. The `resilience` block of `/state` carries the open parks, the
   counts and the cause of the last boot. The doctor has one recovery section and does not heal
   ([ADR-0488](0488-the-doctors-report-is-a-contract.md)).
10. **No new always-on process.** The sweep and the hook are shell oneshots (ADR-0226).

## Why

- Music comes first. An optional daemon that cannot start must not take the audio path down with it.
- A level-triggered sweep cannot lose an edge, survives a `daemon-reload`, leaves nothing behind and
  costs one `systemctl` call every three minutes.
- A burst followed by `failed` keeps a clear signal: the doctor and the park record show a unit that
  is broken, and systemd's own state says so. A restart loop with no end hides that.
- One writer of restart values per unit ends the drift between a table, a comment and a unit file.

## Consequences

- Voice, control and the AEC bridge lose `StartLimitAction=reboot`. A reboot no longer clears a wedged
  USB microphone; the USB recovery job does.
- `jasper-camilla-recover`, its park and control's exit-78 handler are deleted.
- The `EXPECTED` table of OOM scores is deleted; the doctor compares the unit's configured value with
  the live one.
- The source-intent markers stay under `/run`: a failed pass is now retried by the sweep.
- Proof is the fault drill in the review's Track R, on a lab speaker, with the owner's clearance.
