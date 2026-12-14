# ADR-0488: The doctor's report is a contract: evidence, cause first, one owner per verdict

- **Date:** 2026-12-14
- **Status:** Accepted. Extends [ADR-0233](0233-one-reader-per-fact-two-surfaces-one-doctor.md) and
  [ADR-0270](0270-state-is-the-daemons-posture-and-a-health-fact-is-a-snapshot.md) (the `snapshot()`
  owner). Amends [ADR-0242](0242-post-deploy-health-is-the-core-doctor-run-in-a-transient-unit.md)
  (decision 6 below).

Track D of the [2026-12-14 architecture review](../audits/2026-12-14-architecture-review.md), tracked
on issue #6485.

## Context

The doctor is the tool that shows the owner, or an LLM, every subsystem of the speaker. The review
found three things that work against that purpose.

- A row was prose: `name, status, detail, reason, speaker_silent`. Measured values sat inside the
  `detail` text. No row named its subsystem, its systemd unit or the next action.
- A cause and its symptoms looked the same. A missing DAC showed as three peer failures.
- The doctor judged again what other code had judged. One "last progress is stale" verdict had seven
  code sites and three thresholds. About three quarters of the outputd check validated the shape of
  outputd's own STATUS reply.

## Decision

1. **The doctor reads and reports. It does not heal.** It restarts nothing, resets nothing, and
   writes nothing but its report. Recovery belongs to the resiliency protocol.
2. **A row is a record.**

   | Field | Meaning |
   |---|---|
   | `id` | stable and unique in a run; derived from the registered check, not typed per row |
   | `module` | the subsystem the check belongs to |
   | `name` | the label a person reads |
   | `status` | `ok`, `warn`, `fail`, `skipped` |
   | `reason` | the reason code |
   | `detail` | one line of prose |
   | `evidence` | a flat dict of measured values, with the unit in the key name (`age_ms`) |
   | `remedy` | the next command or action; empty when the row is ok |
   | `unit` | the systemd unit the row is about, or null |
   | `speaker_silent` | this failure makes the speaker silent |

   A value a reader may compare goes in `evidence`. An action goes in `remedy`. `detail` says what
   was seen, in at most 200 characters.
3. **Cause first.** A check may name the rows it needs. When a needed row failed, the harness does not
   run the check; it reports it as `skipped` with `evidence.blocked_by` set to that row's id. The
   failing rows of a report are then its root causes. There is no new status and no graph engine.
4. **The report has a header:** the deployed SHA, the boot time, the start time and restart count of
   each rostered unit, the recovery events since boot, and one verdict line.
5. **One owner per verdict.** A threshold lives in one Python `snapshot()` next to its subsystem. The
   doctor, `/system/snapshot`, the web page and the fetch script project that verdict; none of them
   holds a threshold of its own. The Rust daemons publish facts: progress ages, counters, and a short
   list of invariant codes computed when STATUS is read. The Python owner judges them, and it also
   says "the daemon is down, so this was not observed". The doctor does not check the shape of a
   daemon's STATUS reply; the daemon's own tests do.
6. **Modes.** The default run reads what the owners publish and is cheap. `--probe` adds the ALSA,
   journal and import probes. The human view shows the failing rows and a count of the rest; `--all`
   shows every row. `--json` and `--only <module>` serve a program or an LLM. The fetch script may
   run the default live, inside the bounded transient unit of ADR-0242.
7. **The deploy gate does not get cheaper.** `--core` keeps every probe it runs. The live
   `volume_limit` read (non-negotiable 1) is a direct read and never a projection. The renderer
   device proof (non-negotiable 5) stays as it is.
8. **A row earns its place.** A row exists when it can fail and someone can act on it. Facts of the
   kind "the install landed" share one drift table. A module that is switched off reports one
   `skipped` row.
9. **The JSON has a committed schema,** and one test checks a real report against it.

## Why

- An LLM, or a person at 2 a.m., needs values to compare, a cause to start from and a next action.
  Prose gives none of the three without a second read of the code.
- A verdict with two owners drifts. Seven sites and three thresholds for one fact is that drift.
- A doctor that heals hides the fault it was built to show, and it becomes a second supervisor.
- The deploy gate guards a non-negotiable. Speed is not a reason to make it see less.

## Consequences

- Check modules lose their remedies and values from `detail`, one module per change.
- The parity tests that pin a copied threshold go away with the copy.
- The row count falls: rows that cannot fail, rows that repeat an install fact and rows that
  re-validate a STATUS shape are deleted.
- The review's "Done when" list for Track D is the acceptance test: seeded faults on a lab speaker
  show the root cause as the failing row and its symptoms as `skipped`.
