# ADR-0504: The parked graph is the only silent boot graph

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes (partial)
  [ADR-0227](0227-owner-rulings-the-prose-pass-surfaced.md): §11, the staged-startup hold. The
  staged-anchor arm that [ADR-0184](0184-a-resolvable-width-with-no-armed-endpoint-signals-rather-than-parks.md)
  describes is gone too; the ruling of ADR-0184 stands.
- **Context:** An active speaker with no applied tune had two silent boot graphs. The staged startup
  anchor (`active_speaker_staged_startup.yml` with a JSON record) was the step before the first sweep
  of the old commissioning flow. That flow is deleted, so no page and no tool made a new anchor. The
  parked graph (#2135) is made from the saved layout, needs no record, plays into a file and mutes
  each output. Each reader had to know both graphs: the boot selector, the ring arm, the doctor and
  the setup reset.
- **Decision:** The boot selector picks the applied tune when its proof is good, the flat graph for a
  passive layout, and the parked graph for all other cases. A commissioning graph, muted or audible,
  is not a legal boot graph. The staged pair, its lock, its writers and its readers are deleted, and
  the install removes the files after the boot graph is picked.
- **Consequences:**
  - A speaker that stands on a staged anchor parks at its next install. It stays silent. If it also
    has an applied tune, it gets that tune, as each parked speaker does.
  - A bad staged record blocked an install. Now the speaker parks and the install completes.
  - The way out of parked is one step: save the driver values and press Save to speaker.
  - `jasper-active-speaker baseline-reemit` refuses a speaker with no applied tune.
  - An applied tune that fails only its headroom proof still blocks the install (it does not go
    silent without a word).
  - Not chosen: keep the anchor as a second fallback. It gave no function that the parked graph does
    not give, and it had its own lock, record and proof.
