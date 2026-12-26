# ADR-0525: The assistant level is a fixed curve; nothing is learned

- **Date:** 2026-12-26
- **Status:** Accepted
- **Context:** In a quiet room the target for speech is `tts_envelope(listening_level)`:
  -54 LUFS at 0 % to -28 LUFS at 100 %. The mixer added a learned offset to that target.
  After each reply it compared the achieved level with the curve and saved the difference
  to a file. But no microphone measured the achieved level: the mixer computed it from the
  same source level and gain that it had just chosen. So the difference was the old
  offset, except when the gain was not at its target. The peak cap holds the gain down:
  that moved the offset down, to -8 LU, and the replies after it kept it there. The gain
  needs 100 ms to follow a volume change: a change at the end of a reply moved the offset
  up or down. With the real mixer and a voice of -18.2 LUFS and -2.5 dBFS peak, one reply
  at 20 % volume made each later reply 8 LU too quiet, also after a restart. This voice
  meets the cap at each volume below about 60 %.
- **Decision:** The mixer learns nothing from its own speech. The target is:
  1. the program that plays, plus 1.5 LU;
  2. else the program that played in the last 10 minutes, moved by the volume changes
     since then, plus 1.5 LU;
  3. else the curve.

  The peak cap (-3 dBFS), the gain floor (-60 dB) and the mute rules of
  [ADR-0526](0526-one-assistant-mixer-serves-both-audio-daemons.md) stay. The offset, its
  file for each daemon and its writer thread are deleted. The install removes the files.
- **Consequences:**
  - Speech, cues and chirps in a quiet room become louder or quieter by up to 8 LU on a
    speaker that had learned an offset. They get the level that a new speaker has.
  - Below the volume where the cap works, a voice with high peaks is quieter than the
    curve. That is the cap doing its work, and the next reply does not inherit it.
  - Rejected: keep the offset and learn only from a gain at its target. Then the offset
    is always 0.
  - An offset that corrects a real error needs a microphone. The provider profile, which
    Python measures from the voice itself, is where a wrong source level is corrected.
