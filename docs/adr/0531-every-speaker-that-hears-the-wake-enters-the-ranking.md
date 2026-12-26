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
  - The epoch that voice gets with a WIN is the epoch of the round that was won.
  - A speaker that told its voice WIN keeps the round until voice ends it. It ignores every CLAIM.
- **Consequences:**
  - The best report answers, not the first one. The window does not start again, so the answer
    still comes one window after the first report.
  - A report that arrives after the first speaker's window closed gives two answers. ADR-0128
    allows that.
  - The old concession came too late to stop voice, which had its WIN. It only put both speakers
    into the suppressed state, where each declined the next wake for up to 2 s.
  - Two speakers cannot both stand down: with both reports they name the same winner, and a
    speaker that has only its own report wins.
  - Three or more can, when a report is lost and the scores are nearly equal: the bands in `rank()`
    then let each of them name another one. In a simulation of three speakers this was 1 wake in
    9,000 with 2 % of the messages lost, and 1 in 2,600 with 10 %. The concession had cost 1 in
    6,600 and 1 in 7,000. The cure is a ranking without bands, and every speaker in the house must
    get it at the same time.
