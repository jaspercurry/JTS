# ADR-0513: jasper-mux owns the USB volume slider

- **Date:** 2026-12-25
- **Status:** Accepted. Extends
  [ADR-0455](0455-jasper-mux-owns-music-volume-convergence.md) to the last source that did not go
  through its observer.
- **Context:** `jasper-usbsink-volume` was a daemon for one job: it read the USB host's slider from
  the gadget's ALSA mixer and sent each move to `POST /volume/set` of jasper-control. That door does
  not know the measurement hold, so a host move could raise the level in the middle of a sweep. The
  daemon also had to ask again for up to an hour, because only jasper-mux knows when USB becomes
  the active source.
- **Decision:**
  1. jasper-mux runs the reader (`VolumeBridge`) in its own process, and only while USB input is on.
     Each ALSA call runs in a worker thread, because the event loop also picks the audible source.
  2. A move goes to `VolumeObserver.note_host_volume`, which wakes the one observer. The observer
     applies the last move when USB is the active source, one time. A move older than one hour is
     dropped.
  3. The hold rule is that of every other source: while a measurement holds the fader, only a mute
     lands, and the rest waits. For USB there is one addition: while the hold cannot be read, a move
     lands only if it does not raise the level. The fader is the only attenuator of the USB lane.
  4. The value that the mixer has when it is opened is not a move. A gadget that is composed again
     therefore changes no level and ends no mute.
- **Consequences:**
  - One process and one HTTP hop fewer. A move that waits for USB lands within one second of its
    start.
  - The slider's log lines are in the journal of `jasper-mux`.
  - A move in the seconds between the start of the gadget and the open of its mixer is not seen; the
    next one is.
  - JTS still never writes the slider (ADR-0281).
  - Rejected: a check of the hold in jasper-control, which would be a second owner of the rule.
