# ADR-0456: Live talk-over is measured before it flushes

- **Date:** 2026-12-09
- **Status:** Accepted. Stage 1 (measure) leaves
  [ADR-0294](0294-interruptible-seam-is-exclusive-to-host-reconciled-adapters.md) in force in
  full: the host cuts nothing on a Live turn. Stage 2 (flush), when it lands, supersedes
  ADR-0294 in part: the host still sends Live no cancel or truncate and the Live turn is still
  not `Interruptible`, but the host then drops its own held audio on a confirmed talk-over.
- **Context:** OpenAI Live (`openai_live`) decides talk-over on the server. The protocol has no
  client cancel, clear or truncate command, and no "speech started" event: the 100 ms output
  deltas just turn quiet. When the user talks over an answer, the speaker keeps talking for
  about 0.35 to 0.45 s after the server has stopped. Most of that is held audio: the 0.25 s
  playout reserve (`PLAYOUT_RESERVE_SEC`), mostly in the fan-in TTS queue
  (`provider.playout_reserve result=filled waited_ms=198 queued_ms=300` on the owner's speaker).
  The host's own speech detector runs on every Live playback frame, but it also hears the
  assistant's echo:
  - 2026-09-10, same speaker: the XVF3800 echo canceller gave only 9 to 11 dB of rejection; the
    assistant's voice sat about 22 dB above the room floor on the cleaned leg; the detector
    (0.5 for 200 ms) fired on it on the continuous path, and 15 of 17 flushes in 3 turns were
    false ("choppy" Live audio). Live's server was not fooled: its input transcript held only
    real user words. That incident is why ADR-0294 made the host skip its flush.
  - 2026-12-08, same speaker: during playback the scored leg reads RMS 340 to 930 against about
    50 idle (17 to 25 dB above the floor). The echo residual is still there.
  Nobody has measured the detector under Live playback since September, so the flush is staged.
- **Decision:**
  1. **Arm.** On a continuous turn with barge-in active (setting on, echo reference present),
     the detector's "utterance" event during playback arms the Live turn
     (`request_local_interrupt(on_settled)`).
  2. **Confirm.** The turn confirms on its own quiet test (`audible` in `_on_output_audio`,
     `AUDIBLE_RMS_FLOOR`), in either order: a quiet delta within `TALKOVER_CONFIRM_SEC` (1.5 s)
     after the arm (`local_first`), or at once when the last delta was already quiet
     (`quiet_first`). An audible delta after the window, a new arm after the window, or the
     turn's release expires the arm.
  3. **Log.** Each arm logs one line: `event=barge.live_talkover action=confirmed|expired
     order=local_first|quiet_first speech_run_ms silero arm_to_confirm_ms held_ms
     held_audible_ms output_quiet_ms window_ms`. `held_ms` is what a flush would drop: the
     adapter's pending audio plus what TTS playout still expected to drain, bridged silence
     included. `held_audible_ms` is the audible part of the adapter's pending audio.
     `output_quiet_ms` is how long the output had already been quiet at the arm (0 when
     audible). The confirm-only fields are `null` for `expired`.
  4. **Stage 1 (this change):** a confirm cuts nothing, counts no barge-in, and leaves the
     interrupt event clear. A Live turn plays exactly as before.
  5. **Stage 2 (a later change, no new ADR):** a confirm sets the turn's interrupt event, so
     `play_responses` and `_flush_for_interrupt` drop the held audio, the reserve re-arms and
     the continuous loop plays on; the confirm counts as a barge-in. No cancel, no truncate, no
     cue; the microphone and the session go on. It lands only when the speaker's
     `barge.live_talkover` lines show the arm can be trusted.
- **How to judge stage 1:** over normal Live use, compare each `confirmed` line's time with the
  user-speech intervals in the conversation history (the server's input transcript is the truth
  for "the user spoke"). Stage 2 goes live when confirms with no user speech are rare and real
  talk-overs do produce confirms. A real talk-over can produce no arm at all if echo already
  holds the detector in a speech run, because an arm needs a new utterance (0.8 s of local
  quiet first).
- **Consequences (stage 2 risks):**
  - Phrase-tail cut: a false arm from echo at a phrase start, then a natural pause inside the
    window, drops the 0.25 to 0.3 s held before the pause; the next clause waits up to
    `PLAYOUT_RESERVE_SEC` for its reserve. The silence-bridge rule cannot bound it: a quiet
    delta stops being bridged 0.8 s after the last audible one, after the held audio has played.
  - End-of-answer tail: after the last audible delta the output stays quiet, so an arm from
    echo of the tail confirms at once (`quiet_first`) and cuts the tail.
  - Turn-based providers are unchanged at both stages.
