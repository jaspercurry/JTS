# ADR-0529: One key arms outputd's active ring

- **Date:** 2026-12-26
- **Status:** Accepted. Amends the endpoint marker of
  [ADR-0178](0178-every-shape-the-ring-cannot-serve-parks-under-its-own-name.md),
  [ADR-0184](0184-a-resolvable-width-with-no-armed-endpoint-signals-rather-than-parks.md) and
  [ADR-0189](0189-an-armed-endpoint-under-no-active-modes-discloses-on-non-composite-sinks.md), and
  supersedes the ring-path doctor line of
  [ADR-0518](0518-one-legal-content-format-is-a-constant.md).
- **Context:** Three `outputd.env` keys said one thing, "this speaker plays a crossover graph":
  `JASPER_OUTPUTD_ACTIVE_LANE`, the marker `JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT` and
  `JASPER_OUTPUTD_SHM_RING_PATH`. One function wrote all three from one decision, and that decision
  accepts one endpoint only, the active ring. The keys could disagree but never inform: outputd and
  the doctor had code only to refuse a crossed set.
- **Decision:** `JASPER_OUTPUTD_ACTIVE_LANE` is the one key.
  - outputd reads the active ring when the lane is on and the stereo ring when it is off. It has both
    paths compiled in, so no env line can put a path under it.
  - The width moves in the same write as the lane. outputd still refuses (exit 78) a width above 2
    without the lane, and the TTS mixer and the return ring beside the lane.
  - The hardware reconcile turns the lane on only for an approved graph whose sink is the active
    ring. A graph with an unknown or empty sink gets no lane, and the speaker parks as
    `roleful_active_endpoint_unconverged`.
  - Where ADR-0178, ADR-0184 and ADR-0189 say "endpoint marker", read "active lane". Their classes
    and signals do not change.
  - The installer drops the two old lines after it has installed the new `jasper-outputd`, and no
    reconcile drops them. That step goes when every speaker has taken one install.
- **Consequences:**
  - The two old keys have no effect, in `outputd.env` or in `jasper.env`.
  - An older outputd exits 78 on a lane without the two lines, so it is silent, never on the wrong
    ring. New Python beside it, after an install that stopped halfway, can bring that state only
    when the lane changes. The next complete install ends it.
  - To roll back, deploy the older commit
    (`JASPER_DEPLOY_ALLOW_DOWNGRADE=1 bash scripts/deploy-to-pi.sh`). Its install runs its own
    hardware reconcile, which writes all three keys and starts outputd again, also from the exit-78
    park. Do not copy an older `jasper-outputd` alone.
  - A stray lane on a speaker without a crossover is silent, and the doctor reports the crossed ends
    until the next hardware reconcile turns it off. Before, outputd refused to start.
