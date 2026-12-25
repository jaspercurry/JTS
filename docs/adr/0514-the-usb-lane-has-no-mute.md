# ADR-0514: The USB lane has no mute; SELECT silences it

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes the `MUTE`/`UNMUTE` bullet and the `muted` field of
  [ADR-0107](0107-usb-gadget-audio-has-one-capture-pipeline.md); the rest of it stands.
- **Context:** A USB host has no pause that JTS can ask for. So jasper-mux silenced a losing host
  with a second fan-in command, `MUTE usbsink`, when fan-in could still sum several lanes. Fan-in
  now sums only the lane that `SELECT` names and the measurement lane. The mute came after the
  `SELECT` that had already silenced the host, so it changed no sound. It did add a state that two
  processes had to keep the same: fan-in kept a mute across a restart of mux, and a mute that stayed
  behind made USB silent. Mux had six places that cleared it, and one more that compared the two
  sides at each tick.
- **Decision:** Fan-in has no lane mute: no `MUTE`, no `UNMUTE`, no `muted` in `STATUS`. The gate
  (`SELECT` and `NONE`) is the only thing that silences a lane. Mux does nothing to a USB host that
  loses the speaker.
- **Consequences:**
  - One owner of "who is heard", in one variable. No stale mute can leave USB silent.
  - The gate is after the lane's telemetry, so a silenced host still reads as playing, and gets the
    speaker back when the other source stops.
  - Fan-in and mux must change together. An older fan-in keeps a mute that a newer mux cannot clear,
    until fan-in restarts. A deploy restarts both.
  - If fan-in ever sums more than one music lane again, it needs a new answer for USB.
