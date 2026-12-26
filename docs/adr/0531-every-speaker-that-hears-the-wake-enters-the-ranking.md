# ADR-0531: Every speaker that hears the wake enters the ranking

- **Date:** 2026-12-26
- **Status:** Accepted. Amends
  [ADR-0127](0127-wake-arbitration-is-hubless-and-costs-a-solo-speaker-nothing.md): a speaker that
  adopts a sibling's round and then hears the wake itself does not concede, and a winner does not
  concede.
- **Context:** Detectors fire 30 to 150 ms apart, and a WAKE message needs a few ms. So the second
  speaker was nearly always in the first one's round when its own detector fired, and it stood down
  without a report. `rank()` saw one report: the first speaker to fire won, also when it was the
  far one or could not serve. When both fired at the same time, the speaker with the smaller epoch
  dropped the other report, and both could answer.
- **Decision:** A local wake in an open round adds the speaker's report to that round and
  broadcasts it. The window that is already open decides. Reports from two epochs that meet in one
  window all count, and the round keeps the smaller epoch.
  - The reports have one fixed order: can serve, score in steps of 0.05, primary, SNR in steps of
    3 dB, level, peer id. Each speaker ranks the exact numbers that the others rank.
  - The epoch that voice gets with a WIN is the epoch of the round that was won.
  - A speaker that told its voice WIN keeps the round until voice ends it. It ignores every CLAIM.
  - A change that can make `rank()` name another winner gets a new wire version.
- **Consequences:**
  - The best report answers, not the first one. The window does not start again, so the answer
    still comes one window after the first report.
  - The speaker with the best report always has its own report, so it names itself, also when other
    reports are lost or late. For this reason the old bands ("within 0.05 of the best score") had
    to go: with another set of reports they gave another order, and three speakers could each name
    another one. Values that were rounded on the wire did the same to two speakers.
  - Two scores that are nearly equal but in two steps are not a tie. Then the higher score wins,
    not the primary or the louder speaker.
  - Speakers with different wire versions do not hear each other, so each of them answers. With one
    version and two rankings, both could stay silent.
  - A report that arrives after the first speaker's window closed gives two answers. ADR-0128
    allows that.
  - The old concession came too late to stop voice, which had its WIN. It only put both speakers
    into the suppressed state, where each declined the next wake for up to 2 s.
