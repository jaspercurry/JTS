# ADR-0495: The leaf grouping facts are their own package

- **Date:** 2026-12-15
- **Status:** Accepted
- **Context:** `jasper/multiroom/` holds two kinds of file. Most of it is the
  grouping feature: the reconciler, the snapcast config writers, the state
  file. Four files are plain facts that other packages read: the grouping
  config reader (`config`), the snapcast FIFO path (`snapfifo`), the member
  config (`member_config`) and the effective role (`effective_role`).
  `route`, `local_sources`, `tools`, the tuning engine and the shells read
  those facts. The feature files import `route` and the tuning engine. So one
  package sat both above and below its users: three two-way package pairs,
  `active_speaker`–`multiroom` and `sound`–`multiroom` (the tuning engine read
  `config`, `snapfifo` and `member_config`) and `multiroom`–`route` (with
  `route` reading `config` and `snapfifo` next to the ring files), and
  the layers contract could not rank `multiroom`. No package on the ADR-0489
  map can own the four files: `route` is ranked above `local_sources`, which
  reads them; `platform` holds plumbing, and these are facts of one subject
  (ADR-0489 rule 5).
- **Decision:** The four files are one package, `jasper/grouping/`
  (`config.py`, `snapfifo.py`, `member_config.py`, `effective_role.py`),
  ranked one line below `local_sources` and above `bluetooth` in the layers
  contract. `jasper/multiroom/` keeps the feature: the reconciler, the config
  writers and the state. The name is the repo's own word for these facts (the
  grouping reconciler, `grouping_env`); the feature package keeps its name.
  The ADR-0489 package map gains this one line. The owner approved the new
  package on 2026-12-15.
- **Consequences:** This step alone takes the two-way pairs from 9 to 7:
  `active_speaker`–`multiroom` and `sound`–`multiroom` go. The pair
  `multiroom`–`route` is left, because `route` (`ring_readiness`,
  `transport_coherence`) still reads ring files in `multiroom`
  (`grouping_ring`, `dac_content_ring`) and the feature imports
  `route.ring_assets` and `route.ring_wire`; the ring files belong in
  `route`. A package below `multiroom` reads a grouping fact without
  importing the reconciler. The cost is a top-level package for four
  files of a feature that is parked. Rejected: leave the files where they are
  (the pairs stay and `multiroom` stays unranked); `route` and `platform`
  (see Context).
