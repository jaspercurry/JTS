# ADR-0500: The owner's rulings of 2026-12-20

- **Date:** 2026-12-21
- **Status:** Accepted. Supersedes in part:
  [ADR-0453](0453-the-2026-12-08-cleanup-review-is-closed.md) ruling 7 (the dual Apple DAC stays);
  [ADR-0178](0178-every-shape-the-ring-cannot-serve-parks-under-its-own-name.md), the park class
  `passive_stereo_composite` (three classes are left);
  [ADR-0189](0189-an-armed-endpoint-under-no-active-modes-discloses-on-non-composite-sinks.md), its
  exclusion of composite sinks (no sink is composite now, so its rule holds for every sink);
  [ADR-0100](0100-one-audio-transport.md), the promise that composite-on-ring lands;
  [ADR-0235](0235-attached-hardware-one-owner-per-fact-and-no-facts-in-shell.md), the sink value
  `dual_apple`; [ADR-0282](0282-the-pre-mix-lives-in-fan-in.md), the dual Apple profile in its
  consequences; [ADR-0205](0205-the-airplay-offset-ledger-is-four-terms-not-three.md), its
  validation path through `scripts/jasper-pipe-probe`.

Issue #6485 (owner calls Q-1, Q-4, Q-5, Q-6, Q-9, Q-10, Q-13).

## Context

The architecture review of 2026-12-14
([`docs/audits/2026-12-14-architecture-review.md`](../audits/2026-12-14-architecture-review.md))
left thirteen calls for the owner on issue #6485. On 2026-12-20 the owner ruled on seven of them.
Each ruling deletes something. Before a delete of a selectable option, the stored choice of each
speaker that could be reached was read (ADR-0453, consequences): each runs one output device, and
each stores the wake model `jarvis_v2`.

## Decision

1. **Two Apple dongles are not one output.** The profile `dual_apple_usb_c_dac_4ch`, the paired
   sink in `jasper-outputd`, and all code that detects, checks or arms the pair are deleted.
   - `jasper-outputd` drives one ALSA sink. `JASPER_OUTPUTD_SINK` has one legal value,
     `single_alsa`, which is also the default. STATUS has no `dual_apple` object.
   - Two Apple dongles classify like any two registered DACs: profile `unknown`, blocker
     `multiple_registered_output_dacs`. `jasper-outputd` parks and the doctor names the blocker.
   - The park class `passive_stereo_composite` is deleted. The closed list of ADR-0178 has three
     classes. Composite-on-ring (#2982) will not be built.
2. **A one-time install step goes when each speaker that gets upgrades has run it.** Deleted: the
   step that moved the Wi-Fi stash to the secrets compartment, the step that removed the old TLS
   files (row `retired_tls`), and the two lines that removed two users from the group `jts-ring`.
   - The retire list (`JASPER_RETIRED_FILES`, `JASPER_RETIRED_UNITS`, `retire_leftovers`) stays
     until the household speaker has taken one install from a tree that has it. Then it goes.
   - The steps that move an API key out of `jasper.env` into its compartment are not one-time
     steps. A first install copies `.env.example` to `jasper.env`, so a key that a person typed
     into that file still arrives there. These steps stay (non-negotiable 3).
3. **The lab probe tools are deleted:** `scripts/jasper-pipe-probe`, the package
   `jasper/route_latency/`, the debug-record mode of the AEC bridge (`JASPER_AEC_DEBUG_RECORD_DIR`),
   and the scripts `capture-reference-condition.sh`, `verify-ref-no-silence-bug.sh` and
   `wake-rate-test.sh`. A new probe starts again from git history.
4. **The registry default is the only wake fallback.** A reader that finds no stored wake model
   gets `wake_models.default()` (`jarvis_v2`). There is no second, stock fallback, and `alexa` is
   not in the registry.
   - An install stops when the default model cannot be fetched and no other model is stated. A
     second run repairs it.
   - An install continues when another model is stated: that model stays active.
5. **The installer is the one ledger of downloads.** `deploy/provenance.toml`,
   `scripts/check-provenance.py` and its CI steps are deleted. Each download keeps the hash check
   at the place that fetches it.
6. **The old voice clips are deleted from the speakers.** The folder
   `/var/lib/jasper/enrollment_positives` held the clips of the wake training tools that ADR-0453
   ruling 4 deleted. No code reads it. It is deleted on each speaker that could be reached. A
   speaker that was off loses the folder when it is next set up.
7. **The git history is not rewritten.** A scan of the history for credentials found none, so
   there is nothing to rotate. No rewrite and no branch prune was done. Each needs its own ruling.

The other open calls on #6485 (Q-2, Q-3, Q-7, Q-8, Q-11, Q-12) got no ruling. Nothing changes for
them.

## Consequences

- A speaker with two Apple dongles plays nothing until one is unplugged.
- No stored two-dongle layout is migrated, and none gets a refusal of its own. With one dongle
  left, a stored layout takes the path of any layout whose saved device is not the attached one.
  An active layout with a graph wider than the dongle stays parked under
  `roleful_active_endpoint_unconverged`. An active layout with a graph that fits is armed on the
  dongle (#6673: the reconciler does not compare the attached device with the saved one). A passive
  layout plays as plain stereo. A new setup repairs each. No speaker stored such a layout.
- `outputd.env` on an upgraded speaker can keep two empty `JASPER_OUTPUTD_DUAL_DAC_*` lines.
  Nothing reads them.
- The frozen tuning paths keep a small number of readers of a paired sink (the list is on #6485,
  Track L). They cannot fire. They go when the freeze ends.
- A fresh install with no network at the wake model step stops with a message, where before it
  ran on a wake word that the household did not choose.
- Three checks of the provenance checker are not rebuilt: that each fetch URL of the installer is
  listed, that each direct Rust dependency is in `Cargo.lock`, and that the pycamilladsp URL holds
  a commit and a hash. `Cargo.lock` with `--locked`, `uv.lock` and the hash at each fetch do the
  work.
- The retire list is a guard with a removal condition (ruling 2).
