# ADR-0522: The tuning engine is folders that follow the work, and the layers contract ranks each one

- **Date:** 2026-12-26
- **Status:** Accepted. Supersedes (partial) [ADR-0489](0489-a-package-is-a-subject-and-web-control-and-cli-are-shells.md),
  its point 8. Ends the exception of `active_speaker`, `audio_measurement` and `sound` in
  [ADR-0494](0494-a-package-init-file-holds-a-docstring-and-nothing-else.md).

## Context

`jasper/active_speaker` held 120 modules in one flat folder, and its `crossover_v2` held 81 more. The
name told a reader the history, not the subject: the driver fit, the room correction and the cardioid
layer were in a folder named for the crossover. `jasper/audio_measurement` was a flat list of 49.
`active_speaker` and `sound` had no rank in the layers contract, and the modules of `active_speaker`
imported each other in circles.
ADR-0489 held the move back until the first real session on hardware, so that a fault seen there would
not meet a tree in motion. The owner then asked for the whole cleanup before that session.

## Decision

1. **The packages of `jasper/active_speaker` follow the work.** From the lowest to the highest:
   `declaration`, `graph` (`emit` writes a graph, `proof` reads one back), `plan`, `tune` (`apply` loads
   it), `takes`, `capture`, `crossover`, `diagnosis` and `room`, `bass` and `drivers` and `rear`,
   `rounds`, `run`. The docstring of each package says what is in it. `crossover_v2` is gone.
2. **Four modules stay at the root,** because more than one package, or a package and the command line,
   reads them: `refusals`, `state_paths`, `tuning_calls` and `answer_schemas`.
3. **`jasper/audio_measurement` is six packages:** `stimulus`, `mic`, `response`, `geometry`, `charts`
   and `program_analysis`.
4. **The layers contract ranks every package,** in both trees, with no ignore list. A lower package
   does not import a higher one, also not inside a function. `run` is the highest and holds the movers.
   Inside `run` a second contract keeps the analysis of a take from importing a mover. Together they hold
   MS-17 ([ADR-0228](0228-rulings-carried-out-of-refactor-tuning-on-its-retirement.md)) in place of the
   tests that parsed the source for it.
5. **A module is named for what it holds, without the name of its package.** `rounds/bank.py`, not
   `rounds/round_bank.py`.
6. **The graph writer of the household's preference EQ is in this tree,** also for a speaker with one
   amplifier: `graph.emit.flat`, `graph.proof.flat` and three modules of `tune.apply`. It writes the same
   kind of graph through the same door as a tune. `sound` is lower and holds only what the household chose.
7. **A saved name that code reads, or that a digest covers, does not follow a move.** The `# Source:`
   marks in a saved graph and the folder `crossover_v2/` in a round's evidence keep their words. A label
   that only tells a person which code wrote a file (`generated_by`) names the module as it is now.

## Consequences

- One digest changes: the prescription contract names a function and a module by their path. A round that
  was banked before says `contract_current: false` until it is banked again.
- New gate sweeps, feature classifications and preflight reports name their modules by the new paths.
  No code reads those names. No other answer or saved record changes.
- An older record or a comment on an issue names an old path. `git log --follow` finds the file. The
  pull request holds the whole map.
- Rejected: one package for each program (speaker, room, bass, rear) with its own capture and its own
  records. The programs share the door, the graph, the take store and the round, so each of these would
  need an owner outside them again.
- Rejected: a rename of `active_speaker` (ADR-0489, point 9).
