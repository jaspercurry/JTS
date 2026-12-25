# ADR-0512: `/state` carries no volume-policy block

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes (partial)
  [ADR-0151](0151-a-new-source-is-camilla-master-until-it-proves-an-observable-volume-surface.md):
  its sentence that names `/state.audio.volume_policy` as the surface of the degraded push guard.
  The ruling on Camilla-master sources stands.
- **Context:** `/state.audio.volume_policy` worked out the source, the volume mode and the guard
  again from facts that the same answer carries already. `/state.audio.sound` did the same for the
  saved sound settings, and the doctor reads that fact from its owner. No page, tool or doctor row
  read either block. `/state.active_source` was a third answer to "who is playing", after mux and
  the audio-health card, with its own rules for a voice session and for a mux that does not answer.
- **Decision:** `/state` passes a daemon's answer through and does not work it out again.
  1. `audio.volume_policy` and `audio.sound` are deleted.
  2. `active_source` is the `active_source` of mux STATUS, and `null` when mux does not answer. The
     value `voice` no longer appears there; `voice.session_active` says that. During a measurement
     it is the test lane's label, as in mux. The thirteen top-level keys of
     [ADR-0270](0270-state-is-the-daemons-posture-and-a-health-fact-is-a-snapshot.md) stay.
     `schema_version` is 8.
- **Consequences:**
  - The degraded push guard is read in `/state.source_selection.last_handoff` (`target_mode`,
    `push_ok`, `guard_db`), and the live level in `/state.audio.main_volume_db`: a push source with
    a level below 0 dB is guarded. The journal keeps `volume.push_guard_cleared` and
    `volume.push_guard_clear_failed`.
  - `last_handoff` is the last source change. A guard that cleared later still shows there, so read
    it with the live level.
  - The USB level predicate had no other reader and is deleted. Mux decides on frame flow only.
