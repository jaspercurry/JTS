# ADR-0455: jasper-mux owns music-volume convergence

- **Date:** 2026-12-09
- **Status:** Accepted. Supersedes in part
  [ADR-0368](0368-the-volume-floor-audition-holds-the-dsp-writer-lock.md) decision 3
  ("a write that makes it quieter never waits on it") for the automatic reconciler while
  jasper-control's measurement hold reads `held`, and its consequence that a deferred floor lands
  on jasper-voice's next tick. Supersedes in part
  [ADR-0376](0376-nothing-locks-camilla-during-a-voice-session.md): "a session still holds off
  source transitions and the reconciler" — nothing holds them off now.
- **Context:** Only jasper-voice ran `VolumeObserver` (phone slider in, drift repair at 1 Hz) and
  the boot restore `VolumeCoordinator.initialize()`. A box with no microphone does not start
  jasper-voice, and a box with no provider parks it. There, a Spotify or Bluetooth slider never
  reached `listening_level`, drift was never repaired, the boot restore never ran, and a push-mode
  source that stopped left Camilla at its 0 dB pin. jasper-mux already holds a long-lived
  coordinator, runs a 1 Hz patrol and performs every source handoff (ADR-0150); the observer kept a
  second transition path that read mux STATUS to skip what mux had done.
- **Decision:**
  1. jasper-mux runs the one `VolumeObserver` and the boot restore, once, before its first
     reconcile. jasper-voice keeps a coordinator for its tools and starts neither.
  2. The observer's transition path goes (`apply_transition`, `RendererClient.last_handoff`, the
     mux-handoff cross-read). When a push-mode winner (Spotify, Bluetooth) stops, mux runs its own
     handoff to idle before the gate closes. Mux STATUS `last_handoff` stays.
  3. The voice-session gate (`note_voice_session`) goes. It came from a May 2026 incident in which
     the Camilla `Ducker` restored additively on top of a mid-session write; that ducker is gone
     and fan-in ducks program audio inside fan-in (ADR-0376).
  4. Mux gets no MEASURE_PAUSE. Its own test-lane lease stands in for it: `TEST_SELECT` raises the
     coordinator's measurement gate and `TEST_RELEASE` (or the lease's expiry) lowers it, so while
     the lane is held the reconciler writes in neither direction and no non-zero slider reading
     lands. Every measurement window must take that lease; jasper-control's measurement hold is
     fail-soft and is the backstop:
     - `held` (a measurement owns the fader, with its SPL stop and its own restore): the
       reconciler writes in neither direction, the boot restore defers, and the observer forwards
       no non-zero slider reading.
     - `unreadable` (jasper-control cannot be asked): a raise waits, a lowering does not. An
       automatic lowering is never blocked because a daemon is down.
  5. The hold rules above are the reconciler's and the observer's. A user's level change does not
     land during a measurement: jasper-control answers 409 to a non-mute level write while the
     hold is `held`, and voice commands are paused by MEASURE_PAUSE. Mute always lands.
  6. The four `JASPER_VOLUME_REGRESS_*` / `JASPER_VOLUME_FIRST_BOOT_DEFAULT_PCT` knobs go; the
     restore uses the `volume_persistence` defaults.
- **Consequences:**
  - A voiceless box now follows the phone slider, repairs drift, restores its level at boot, and
    hands Camilla the listening level when Spotify or Bluetooth stops.
  - The fader is not corrected while a measurement holds the test lane or the hold. The `/sound` volume-floor reconcile
    (`sound_profile_apply`) uses the same reconciler, so it also waits on a held hold in both
    directions; a deferred floor lands on mux's next tick.
  - While jasper-control cannot be read, the fader is lowered but not raised.
  - A Spotify or Bluetooth slider move during a held measurement is recorded once the hold ends.
    The renderer applies it itself at once; only `listening_level` waits.
  - Reconciler writes during a voice session now land; nothing in the session writes Camilla.
  - The boot restore, with its unchanged stale-level rule, now runs at each mux start, not at
    each voice start.
  - Deploy window: old voice with new mux runs two reconcilers for a few seconds. Both write the
    same household level under the shared cross-process volume lease, one after the other. New
    voice with old mux runs none for a few seconds; mux handoffs still run.
