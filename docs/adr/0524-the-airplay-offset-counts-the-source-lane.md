# ADR-0524: The AirPlay offset counts the source lane

- **Date:** 2026-12-26
- **Status:** Accepted
- **Context:** [ADR-0205](0205-the-airplay-offset-ledger-is-four-terms-not-three.md)
  adds four delays that shairport-sync cannot see: Ring A, CamillaDSP, Ring B and
  outputd. shairport-sync writes to a snd-aloop lane and sees only the playback end
  of it. Fan-in holds frames in the capture end. Until
  [ADR-0521](0521-fan-in-steers-each-loopback-lane-to-the-dac-rate.md) that fill moved
  between 5 and 75 ms, so no constant could describe it. Now fan-in steers it to 1100
  frames. ADR-0521 left the missing term open.
- **Decision:** The sum has a fifth term, `lane_frames` = 1100 (22.9 ms at 48 kHz):

  ```
  -( (lane_frames + ring_a_frames + camilla_frames + ring_b_frames + outputd_frames)
     / samplerate + bonded_extra_sec )
  ```

  It is a constant, `LANE_FILL_FRAMES` in `deploy/bin/jasper-apply-airplay-mode`. It
  must equal `TARGET_FILL_FRAMES` in `rust/jasper-fanin/src/lane_clock.rs`. The other
  terms of ADR-0205 do not change. The worst case that the leader of a speaker pair is
  checked against (`PIPELINE_FIXED_DELAY_SEC`) goes from 0.165 s to 0.19 s.
- **Consequences:**
  - AirPlay plays about 23 ms earlier than before, on each speaker. The offset on the
    shipped config goes from about -0.021 s to about -0.044 s.
  - The term comes from the code. No speaker was measured with a microphone. The check:
    play a click track over AirPlay to this speaker and to another AirPlay speaker, put
    one microphone at equal distance, and compare the gap before and after.
  - The real fill rests some frames from the target: 1157 to 1240 frames on a speaker
    in the lab. So an error of 1 to 3 ms stays.
  - A lane that fan-in cannot steer has a fill that moves, and the constant is wrong for
    it. STATUS shows such a lane as `lane_clock.rate_shift: null`.
  - Rejected: the live fill from STATUS. The offset is rendered once, before
    shairport-sync starts, and the lane needs minutes to settle after a start of fan-in.
