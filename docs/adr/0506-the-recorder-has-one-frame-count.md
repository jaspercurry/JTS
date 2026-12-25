# ADR-0506: The recorder has one frame count

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes in part
  [ADR-0443](0443-a-take-whose-frame-ledger-names-lost-frames-is-never-levelled.md): the "otherwise
  `drift_baselines_disagree`" arm of its Decision, and the words "the frames at each stage of the
  capture chain" in its Consequences.
- **Context:** The frame ledger compared three counts: the frames the recorder read, the frames its
  encoder wrote and the frames the analyzer decoded. That comparison came from the phone's capture
  page, whose recording crossed a network. Now the recorder, the encoder and the decoder run in one
  process on one byte buffer (`wired_capture.py`), so the three counts are always equal and the
  check cannot fail. The recorder also counted runs of 128 or more zero samples, the sign of a
  dropout in the phone's audio engine. It wrote the count into each take record. Nothing read it.
- **Decision:**
  1. The ledger holds the received frames and the recorder's two loss counters, `capture_gaps` and
     `capture_gap_frames`. `FrameLedger.lost_at` names `capture_overrun` or nothing.
  2. A take that lost frames is still never levelled (ADR-0443). Its one refusal is
     `capture_overrun`, with `retake_same` and no gain.
  3. The zero-run scan goes.
- **Consequences:**
  - An overrun, an empty read and a capture cut at its time limit all still fail a take: each one
    adds to `capture_gap_frames`.
  - A loss that a microphone or its USB link fills with zeros was visible only in the zero-run
    numbers of the stored record. It has no record now. It does not move the timeline, so no check
    refuses it; none did before.
  - New take records do not have `frames`, `encoded_frames`, `declared_frames` or the zero-run keys.
  - One test holds the recorder's own total equal to the frames in the file it makes.
  - Rejected: to keep the scan as a record. No tool reads it.
