# ADR-0456: Live talk-over flushes held audio once Live goes quiet

- **Date:** 2026-12-09
- **Status:** Accepted. Supersedes
  [ADR-0294](0294-interruptible-seam-is-exclusive-to-host-reconciled-adapters.md) in part: the
  host still sends Live no cancel or truncate, and the Live turn is still not `Interruptible`,
  but the host no longer leaves a Live turn's held audio alone.
- **Context:** OpenAI Live (`openai_live`) decides talk-over on the server. The protocol has no
  client cancel, clear or truncate command, and no "speech started" event: the 100 ms output
  deltas just turn quiet. When the user talks over an answer, the speaker keeps talking for
  about 0.35 to 0.45 s after the server has stopped. Most of that is held audio: the 0.25 s
  playout reserve (`PLAYOUT_RESERVE_SEC`), mostly sitting in the fan-in TTS queue
  (`provider.playout_reserve result=filled waited_ms=198 queued_ms=300` on the owner's speaker).
  The host's own speech detector already runs on every Live playback frame, but its result was
  thrown away, because it also hears the assistant's echo.
- **Decision:**
  1. On a continuous turn with barge-in active (setting on, echo reference present), the host's
     detector "utterance" event only **arms** the turn (`request_local_interrupt(on_settled)`).
     An arm alone changes nothing audible.
  2. The Live turn **confirms** on its own quiet test (`audible` in `_on_output_audio`, RMS
     floor `AUDIBLE_RMS_FLOOR`), in either order: a quiet delta inside
     `TALKOVER_CONFIRM_SEC` (1.5 s) after the arm, or at once when the last delta was already
     quiet. After the window, the next delta disarms the turn (`expired`) and nothing is cut.
  3. A confirm sets the turn's existing interrupt event. `play_responses` and
     `_flush_for_interrupt` drop the adapter's pending audio and flush fan-in; the reserve
     re-arms; the continuous loop plays the next answer. No cancel, no truncate, no cue; the
     microphone and the Live session go on.
  4. Only a confirmed flush counts as a barge-in (`/state` `barge_in_count_session`,
     `barge.detected`).
  5. Each arm logs one line: `event=barge.live_talkover action=flushed|expired
     order=local_first|quiet_first speech_run_ms arm_to_flush_ms held_ms window_ms`.
     `held_ms` is the adapter's dropped audio plus what TTS playout still expected to drain;
     `arm_to_flush_ms` and `held_ms` are `null` for `expired`.
- **Consequences:**
  - Expected win: the held 0.25 to 0.3 s of answer audio no longer plays after Live stops.
  - Risk: a false arm (echo left by the echo canceller) followed by a natural pause between
    sentences inside the window looks like a talk-over. The listener then loses the held 0.25 to
    0.3 s before that pause, and the next clause waits up to `PLAYOUT_RESERVE_SEC` for its
    reserve. Bound: the 1.5 s window, one flush per arm, and arms only on a new local utterance
    (0.8 s of local quiet first, at the barge-in threshold). The silence-bridge rule cannot serve
    as the bound: a quiet delta stops being bridged 0.8 s after the last audible one, after the
    held audio has already played.
  - Judge it with the `barge.live_talkover` lines: a high `flushed` rate with no user speech, or
    `expired` lines, point at echo; `held_ms` is the latency won.
  - Turn-based providers are unchanged.
