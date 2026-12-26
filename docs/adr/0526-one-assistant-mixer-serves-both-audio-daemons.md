# ADR-0526: One assistant mixer serves both audio daemons

- **Date:** 2026-12-26
- **Status:** Accepted
- **Context:** Fan-in mixes the assistant voice on a solo speaker. outputd mixes it on
  the leader of a passive pair
  ([ADR-0112](0112-assistant-audio-never-rides-the-synced-stream.md)). Each had its own
  engine for the same work. The copy in outputd had faults that fan-in did not have: its
  list of played chunks grew for as long as nobody interrupted a reply, a reply muted
  halfway still trained the learned level, and a voice restart in the middle of a turn
  left the music ducked. Two reviews dropped the merge
  ([2026-10-02](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-10-02-cleanup-review.md), lines 272 to 274, and
  [2026-12-14](../audits/2026-12-14-architecture-review.md), line 539), because the
  engines looked different. Nobody had compared their samples.
- **Decision:** The crate `rust/jasper-tts-protocol` holds the only assistant mixer
  (`src/mixer.rs`). The crate owns the queue, the gain, the program duck, the loudness
  meter, the playout ledger and the STATUS `tts` block. `MixStage` carries what differs:

  | | `PreDsp` (fan-in) | `PostDsp` (outputd) |
  |---|---|---|
  | Attenuation after the mix | counted in the gain | none |
  | No volume context, or a turn that brings no fresh one | speech plays | silence |
  | "Played" in the flush answer | taken into the mix | less what the DAC still holds |

  Where the mix happens does not change (ADR-0112,
  [ADR-0282](0282-the-pre-mix-lives-in-fan-in.md)). The flush answer keeps its fields
  ([ADR-0115](0115-provider-truncation-is-driven-by-the-playout-ledger.md)).
- **Consequences:**
  - Proof by samples: 400 random runs for each stage, 1.2 million periods each. Before
    the DSP the output is the same as from the old fan-in engine, duck included. After
    the DSP the speech is the same as from the old outputd engine. The worst sample
    difference is 0. For the comparison both old engines got the rule that a muted reply
    never trains.
  - On a pair leader the duck is now fan-in's: 15 ms down, 150 ms up, -6 dB for a chirp
    or cue without an explicit duck, and a release after 30 s without a sound.
  - The pair is proved by samples only. It needs one check on two speakers: a reply, an
    interruption, a volume change and a mute. This adds no multiroom feature
    ([ADR-0453](0453-the-2026-12-08-cleanup-review-is-closed.md), ruling 9).
