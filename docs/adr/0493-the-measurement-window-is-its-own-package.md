# ADR-0493: The measurement window is its own package

- **Date:** 2026-12-15
- **Status:** Accepted
- **Context:** Three modules make the measurement window: the window coordinator
  (`runtime/measurement_window`), the control daemon's hold
  (`control/measurement_hold`) and the voice daemon's lease
  (`voice/measurement_hold`). The tuning engine, the volume owner, the voice
  daemon, the control daemon and the correction pages import them. They sat
  in three packages, one of them a bucket package that ADR-0489 removes, and
  that made three two-way package pairs. No package on the ADR-0489 map can
  own them: with `volume` as the owner the tuning engine imports `volume`,
  which reaches `sound` and the tuning engine again; `control` is a shell
  and `voice` is the voice daemon's package, and the ADR-0489 target order
  puts both above the tuning engine, which must not import them.
- **Decision:** The three modules are one package,
  `jasper/measurement_window/` (`window.py`, `hold.py`, `voice_lease.py`),
  ranked one line above `platform` in the layers contract. The ADR-0489
  package map gains this one line.
- **Consequences:** Three two-way package pairs go. `jasper/runtime/` is empty
  and is deleted. Every user imports the window from one place below itself.
  The cost is a top-level package for three files. Rejected: `volume` (the
  cycle above); `platform` (the window is a subject, not plumbing: ADR-0489
  rule 5).
