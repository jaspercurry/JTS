# ADR-0492: The default restart class takes the values the units already use

- **Date:** 2026-12-14
- **Status:** Accepted. Amends (partial) [ADR-0487](0487-one-resiliency-protocol.md) decision 3
  (the default values `Restart=on-failure`, `RestartSec=2`, a burst of 5 in 300 s; the two classes
  and the rest of the decision stay).
- **Context:** ADR-0487 decision 3 names default values that no unit had. An inventory at HEAD (step
  R-5 of the [2026-12-14 architecture review](../audits/2026-12-14-architecture-review.md), issue
  #6485) found `RestartSec=5` with 20 starts in 600 s on most units, the renderers and nginx
  included. Under ADR-0487's numbers a short OOM burst would park AirPlay, Spotify, Bluetooth and
  nginx after about 5 crashes in 20 s. `Restart=always` against `on-failure` says whether a clean
  exit is a fault, which is a fact of each unit, not of a class.
- **Decision:** The default class is `RestartSec=5`, `StartLimitIntervalSec=600`,
  `StartLimitBurst=20`, and no `StartLimitAction=`. A class fixes those four values only;
  `Restart=` stays each unit's own. The roster in [docs/daemons.md](../daemons.md) names each
  unit's class and any value it sets apart; the reason sits beside that value in the unit file.
- **Consequences:** Most units already match. Units that had systemd's default limit (5 in 10 s),
  which a 2 s restart loop never reaches, now end `failed` after 20 starts and the sweep retries
  them. A unit that parks later than ADR-0487's numbers would have it is retried up to about one
  window (10 min) after its park. Rejected: ADR-0487's numbers (26 of 27 non-core units change, and
  the renderers park on a short OOM burst).
