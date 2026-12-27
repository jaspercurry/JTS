# ADR-0533: The run state has one lock, in one process

- **Date:** 2026-12-27
- **Status:** Accepted. Amends [ADR-0414](0414-the-measurement-stepper-reads-the-live-state.md) §3:
  the lock under which Start Over deletes the v2 state file. Also amends
  [ADR-0008](0008-every-begin-is-gated-no-release-order-coupling.md): the sentence that the ceiling of
  a run is not measured at the hold.
- **Context:** The file held the last run's session id, its failure, and the result of its volume
  restore. Only the measurement process reads that result, seconds after it wrote it. For this the
  file had a lock between processes, two timeouts and a refusal code that nothing read. And the lock
  did not do its work: Start Over during a run deleted the file, then the run ended and wrote its
  own stop back, so the next page opened on the old failure. The time limit of a run had a fault of
  the same kind: a hold heard that the time was over only from a status read, so with no page open a
  run waited past its limit.
- **Decision:**
  1. The file keeps the session id and the failure. The run hands its volume restore result to the
     bank step in memory.
  2. The lock is a thread lock in the measurement process. Start Over deletes the file under it. A
     run that ends writes under it, and only while the file still names that run.
  3. The placement gate holds the end time of the run and checks it before each take, also at a
     placement that was released before. The volume plan keeps its own durable ceiling. That one is
     for a fader that a dead run left, and it starts again with each level, so it does not bound a run.
- **Consequences:**
  - Start Over during a run leaves no record of that run, and its round stays unbanked, as before.
  - The file keeps its name, its place and its schema. A stored file of the last version reads the
    same; its restore result is ignored and goes with the next run.
  - The speaker setup page also deletes the file, from another process and without this lock. If
    that lands between a run's check and its write, one old failure line comes back until the next
    run or Start Over. A lock between processes costs more than that line.
