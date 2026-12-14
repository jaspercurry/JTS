# ADR-0489: A package is a subject; `web`, `control` and `cli` are shells

- **Date:** 2026-12-14
- **Status:** Accepted. Takes up rows P-01 and S-14 of the 2026-12-08 review, which
  [ADR-0453](0453-the-2026-12-08-cleanup-review-is-closed.md) left open as planned work.

Tracks A (Python), H and L of the
[2026-12-14 architecture review](../audits/2026-12-14-architecture-review.md), tracked on issue #6485.

## Context

`jasper/` had 38 packages. Twenty-five of them formed one import cycle. Ten were buckets named for a
kind of code (`audio_control`, `audio_routes`, `audio_resources`, `playback_state`, `runtime`,
`runtime_config`, and others), so one subject was spread over many of them: volume code sat in ten
packages and CamillaDSP code in five. The layers contract ranked 21 packages and ignored 17. `cli/`
held about 6,000 lines of daemons. Two web pages were 60% domain logic. Each audit since September
found the same second copies again, because no rule said where a fact lives.

## Decision

1. **A package is named for a subject:** a thing the speaker has or does. A package is not named for
   a kind of code. The bucket names dissolve.
2. **The map.**

   | Group | Packages |
   |---|---|
   | Base | `platform` (process plumbing only), `identity`, `net` |
   | Audio | `local_sources`, `volume`, `camilla`, `route`, `output`, `fanin`, `usbsink`, `bluetooth`, `audio_validation` |
   | Microphone | `mics`, `xvf`, `aec`, `chip_aec` |
   | Voice | `voice` (with the wake loop and its config), `tools`, `cues`, `transit` |
   | Tuning | `active_speaker`, `audio_measurement`, `sound`, `bass_extension` |
   | Rooms | `multiroom`, `peering` |
   | Shells | `control`, `web`, `cli`, and `mux` as the source arbiter |

   `jasper/camilla/` holds the CamillaDSP client, the fader owner, the limit, apply and emit. It is
   the one place to read for non-negotiable 1.
3. **One owner per fact.** A verdict, a threshold, a setting, a vocabulary or a constant is decided in
   one place, inside its subject's package. To find an owner, look in that package first. If there is
   none, make it there, not at the place of use.
4. **A shell holds routes and argument parsing, and calls an owner.** No file under `web/` writes an
   env file, holds a domain rule or defines its own handler class. A control handler holds no domain
   logic. A daemon does not live in `cli/`; its script name does not change when it moves.
5. **`platform` is plumbing** (processes, files, logging, the systemd and ALSA wrappers). It imports
   nothing above it. A module about audio, volume or a ring lives in its audio package.
6. **The layers contract ranks every package.** It has no ignore list. A function-local import of a
   first-party module carries `# lazy` and its reason.
7. **A move is a move.** One domain per change: the files, the contract edits, the tests (which move
   to `tests/<pkg>/` with their package), and the old-path to new-path map in the description. No
   import shim, no alias, no re-export of an old path.
8. **The tuning engine keeps its shape for now.** `active_speaker`, its `crossover_v2` and
   `audio_measurement` do not move before the first real session on hardware (issue #6407). After
   it, `crossover_v2` dissolves into `active_speaker/<cluster>/`, one cluster per change.
9. **Not done:** a rename of `active_speaker`; a table of every env knob (dead knobs are deleted
   instead).

## Why

- A reader who wants to know how volume works should open one folder. So should an agent.
- A bucket has no owner, so the second copy of a fact lands in it unseen.
- A shell that holds a rule makes a second owner the moment a second surface needs that rule.
- A contract that ignores 17 packages cannot stop a new cycle.

## Consequences

- About 25,000 lines move, in changes of one domain each. Session branches that are open across a
  move rebase with the map in that change's description.
- The six bucket packages and their names in the layers contract are deleted when the last file
  leaves them.
- Done when: the package graph is a DAG under the layers contract with no ignore list; `cli/` holds
  argument parsing and the doctor; no file under `web/` writes an env file.
