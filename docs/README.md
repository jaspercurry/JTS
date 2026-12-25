# JTS documentation

This index points to current public references. Production code and deployed
state are authoritative when prose conflicts with either.

## Start here

- [Project overview and architecture](../README.md)
- [Quick start](quickstart.md)
- [Full hardware bring-up](bringup.md)
- [Roadmap](../PLAN.md)
- [Contribution guide](../.github/CONTRIBUTING.md)
- [Security policy](../SECURITY.md) and [privacy policy](privacy.md)

## Current engineering references

- [Agent and contributor rules](../AGENTS.md)
- [Architecture decision records](adr/README.md)
- [Audio paths](audio-paths.md)
- [Daemons and units](daemons.md)
- [Extension contracts](extensibility.md)
- [Testing and measurement tools](testing-tooling.md)
- [Design language](design-language.md)
- [Web IA](web-ia.md)
- [Multi-user Spotify](multi-user-spotify.md)
- [Third-party license notices](../LICENSE-third-party.md)

ADRs are append-only. They own durable decisions and their reasons. Current
references describe how the repository works now.

## Tuning and measurement

A tuning agent starts with `jts-tune docs skill` (the tuning Skill,
ADR-0463). Each tool's `--help` owns its calls. Read further only
for the question at hand:

- [Rear document example](examples/rear_calibration_electrical_example.json):
  the recipe for one cabinet; `jts-tune schema rear_calibration` owns the fields.
- [Crossover](active-crossover-information-design.md): its product boundary.
  Room is a layer of the same toolbox
  ([ADR-0259](adr/0259-room-correction-and-bass-extension-are-layers-of-the-one-tuning-toolbox.md)).
- [Layers](active-speaker-tuning-layers-design.md): fitting and composition rationale.

The measurement door holds the fader and the graph for a run
([ADR-0510](adr/0510-one-owner-holds-the-fader-and-the-graph-during-a-measurement.md));
the session has one verb, `measure`. Separate tools analyze and bank evidence
([ADR-0198](adr/0198-the-unwired-engine-verb-half-is-deleted.md)).
Adoption is explicit. Runtime readback checks the applied graph; a new acoustic
capture is a separate experiment.

[ADR-0311](adr/0311-a-run-plays-at-one-session-level.md) records the
level decision.

## Plans and research

[PLAN.md](../PLAN.md) owns current ordering. Other files named `plan`,
`proposal`, `research`, `review`, or `audit` are inputs or records, not current
operating references unless a current document says otherwise.

